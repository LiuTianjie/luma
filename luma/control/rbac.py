"""Role-Based Access Control (RBAC), scoped API tokens, and principal context.

Additive and 100% backward-compatible with Luma's root management token
(``deployToken``) and legacy single-operator Passkey deployments:

- Root ``deployToken`` resolves to the built-in ``usr_owner`` principal
  (``role="owner"``, ``appScopes=["*"]``, ``permissions=["*"]``).
- Scoped API tokens use the ``ltk_<id>_<secret>`` format; only their SHA-256
  digest is stored in SQLite.
- Four built-in roles (``owner``, ``admin``, ``deployer``, ``viewer``) map to
  atomic permissions and optional ``appScopes`` glob restrictions (e.g. ``bidai-*``).
"""
from __future__ import annotations

import contextvars
import fnmatch
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Mapping, Optional, Sequence

from ..errors import LumaError
from ..service import slugify
from . import database

OWNER_USER_ID = "usr_owner"
OWNER_USERNAME = "owner"
OWNER_DISPLAY_NAME = "Owner"

TOKEN_PREFIX = "ltk_"
TOKEN_TOUCH_SECONDS = 60.0
MAX_TOKEN_EXPIRY_DAYS = 3650.0
NAME_LIMIT = 80
USERNAME_RE = re.compile(r"^[a-z][a-z0-9._-]{1,63}$")
SCOPE_RE = re.compile(r"^[A-Za-z0-9._*?-]{1,128}$")
EMAIL_LIMIT = 160

VALID_ROLES: tuple[str, ...] = ("owner", "admin", "deployer", "viewer")
ROLE_RANK: dict[str, int] = {
    "viewer": 1,
    "deployer": 2,
    "admin": 3,
    "owner": 4,
}
VALID_USER_STATUSES = frozenset({"active", "disabled"})
VALID_TOKEN_KINDS = frozenset({"user", "service"})

ALL_PERMISSIONS: frozenset[str] = frozenset({
    "cluster:read",
    "cluster:nodes:write",
    "cluster:settings:write",
    "cluster:security:write",
    "cluster:maintenance:write",
    "cluster:addons:write",
    "app:read",
    "app:deploy",
    "app:operate",
    "app:secrets:read",
    "app:secrets:write",
    "app:logs:read",
    "app:shell",
    "node:shell",
    "observe:read",
    "observe:write",
    "rbac:read",
    "rbac:write",
    "tokens:self",
})

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "owner": frozenset({"*"}),
    "admin": ALL_PERMISSIONS - {"cluster:security:write", "rbac:write"},
    "deployer": frozenset({
        "cluster:read",
        "app:read",
        "app:deploy",
        "app:operate",
        "app:secrets:read",
        "app:secrets:write",
        "app:logs:read",
        "app:shell",
        "observe:read",
        "tokens:self",
    }),
    "viewer": frozenset({
        "cluster:read",
        "app:read",
        "app:logs:read",
        "observe:read",
        "tokens:self",
    }),
}


class ForbiddenError(LumaError):
    """Authorization failure carrying HTTP 403 and error code ``forbidden``."""

    def __init__(self, message: str = "forbidden", *, code: str = "forbidden"):
        super().__init__(message)
        self.status = 403
        self.code = code


def _matches_scopes(scopes: Sequence[str], candidates: Sequence[str]) -> bool:
    if "*" in scopes:
        return True
    if not candidates:
        return False
    for candidate in candidates:
        lower = candidate.lower()
        for pattern in scopes:
            if pattern == "*" or fnmatch.fnmatchcase(lower, pattern.lower()):
                return True
    return False


def _app_candidates(app_name: str) -> list[str]:
    raw = str(app_name or "").strip()
    if not raw:
        return []
    candidates: list[str] = [raw]
    if "/" in raw:
        stack = raw.split("/", 1)[0].strip()
        if stack and stack not in candidates:
            candidates.append(stack)
    for base in list(candidates):
        try:
            slug = slugify(base)
        except Exception:
            slug = ""
        if slug and slug not in candidates:
            candidates.append(slug)
    return candidates


def scopes_within(child_scopes: Sequence[str], parent_scopes: Sequence[str]) -> bool:
    """Return True iff every app matched by ``child_scopes`` is covered by ``parent_scopes``.

    Conservative / fail-closed for arbitrary wildcard combinations so a scoped
    principal cannot escalate by minting a broader glob such as ``b*`` from ``bidai-*``.
    """
    if "*" in parent_scopes:
        return True
    if "*" in child_scopes:
        return False
    for child in child_scopes:
        child_low = child.lower()
        child_has_glob = ("*" in child_low) or ("?" in child_low)
        covered = False
        for parent in parent_scopes:
            parent_low = parent.lower()
            if child_low == parent_low:
                covered = True
                break
            if not child_has_glob and fnmatch.fnmatchcase(child_low, parent_low):
                covered = True
                break
            if parent_low.endswith("*") and "*" not in parent_low[:-1] and "?" not in parent_low:
                if child_low.startswith(parent_low[:-1]):
                    covered = True
                    break
        if not covered:
            return False
    return True


@dataclass(frozen=True)
class Principal:
    id: str
    username: str
    display_name: str
    role: str
    app_scopes: tuple[str, ...] = ("*",)
    permissions: tuple[str, ...] = ("*",)
    auth_kind: str = "root-token"
    token_id: str = ""
    user_app_scopes: tuple[str, ...] = ("*",)

    @property
    def is_owner(self) -> bool:
        return self.role == "owner" and "*" in self.permissions

    def has_permission(self, permission: str) -> bool:
        if "*" in self.permissions:
            return True
        if permission in {"*", "owner"}:
            return self.is_owner
        return permission in self.permissions

    def has_all_apps(self) -> bool:
        return "*" in self.app_scopes and "*" in self.user_app_scopes

    def effective_app_scopes(self) -> tuple[str, ...]:
        if "*" in self.user_app_scopes:
            return self.app_scopes
        if "*" in self.app_scopes:
            return self.user_app_scopes
        return self.app_scopes

    def allows_app(self, app_name: str) -> bool:
        if self.has_all_apps():
            return True
        candidates = _app_candidates(app_name)
        if not candidates:
            return False
        return _matches_scopes(self.app_scopes, candidates) and _matches_scopes(
            self.user_app_scopes, candidates
        )

    def require_permission(self, permission: str, *, detail: str = "") -> None:
        if not self.has_permission(permission):
            message = detail or f"forbidden: missing permission '{permission}'"
            raise ForbiddenError(message)

    def require_app(self, *app_names: str, detail: str = "") -> None:
        if self.has_all_apps():
            return
        names = [str(name or "").strip() for name in app_names if str(name or "").strip()]
        if not names or not any(self.allows_app(name) for name in names):
            label = names[0] if names else "application"
            message = detail or f"forbidden: access denied for application '{label}'"
            raise ForbiddenError(message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "displayName": self.display_name,
            "role": self.role,
            "appScopes": list(self.effective_app_scopes()),
            "permissions": ["*"] if "*" in self.permissions else sorted(self.permissions),
            "authKind": self.auth_kind,
            "tokenId": self.token_id,
        }


class SessionCredential(str):
    """Non-forgeable in-process session handle carrying its resolved Principal.

    Subclasses ``str`` so existing ``token: str`` handler signatures remain
    unchanged while preventing non-owner browser sessions from ever holding the
    root ``deployToken`` string or losing their RBAC identity across threads.
    """

    principal: Principal
    session_public_id: str

    def __new__(cls, principal: Principal, session_public_id: str = "") -> "SessionCredential":
        marker = f"__luma_session__:{principal.id}:{session_public_id}"
        obj = super().__new__(cls, marker)
        obj.principal = principal
        obj.session_public_id = session_public_id
        return obj


_PRINCIPAL_CTX: contextvars.ContextVar[Optional[Principal]] = contextvars.ContextVar(
    "luma_rbac_principal", default=None
)


def current_principal() -> Optional[Principal]:
    return _PRINCIPAL_CTX.get()


def bind_principal(principal: Optional[Principal]) -> contextvars.Token[Optional[Principal]]:
    return _PRINCIPAL_CTX.set(principal)


def reset_principal(token: contextvars.Token[Optional[Principal]]) -> None:
    _PRINCIPAL_CTX.reset(token)


@contextmanager
def principal_scope(principal: Optional[Principal]) -> Iterator[Optional[Principal]]:
    marker = bind_principal(principal)
    try:
        yield principal
    finally:
        reset_principal(marker)


def owner_principal(*, auth_kind: str = "root-token", token_id: str = "") -> Principal:
    return Principal(
        id=OWNER_USER_ID,
        username=OWNER_USERNAME,
        display_name=OWNER_DISPLAY_NAME,
        role="owner",
        app_scopes=("*",),
        permissions=("*",),
        auth_kind=auth_kind,
        token_id=token_id,
        user_app_scopes=("*",),
    )


def require_current_principal() -> Principal:
    principal = current_principal()
    if principal is None:
        raise LumaError("unauthorized")
    return principal


def require_app_access(*app_names: str, detail: str = "") -> None:
    """Enforce ``app_scopes`` for the active principal when one is bound."""
    principal = current_principal()
    if principal is None or principal.has_all_apps():
        return
    principal.require_app(*app_names, detail=detail)


def allows_current_app(*app_names: str) -> bool:
    principal = current_principal()
    if principal is None or principal.has_all_apps():
        return True
    return any(principal.allows_app(name) for name in app_names if str(name or "").strip())


def current_has_permission(permission: str) -> bool:
    principal = current_principal()
    if principal is None:
        return True
    return principal.has_permission(permission)


# Clock & hashing helpers ---------------------------------------------------

def _clock() -> float:
    return time.time()


def _now(now: float | None = None) -> float:
    return _clock() if now is None else float(now)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _writer_held_by_current_thread() -> bool:
    return database._writer_gate.owner_thread == threading.get_ident()


def role_permissions(role: str) -> frozenset[str]:
    if role not in ROLE_PERMISSIONS:
        raise LumaError(f"unknown role: {role!r}; expected one of {', '.join(VALID_ROLES)}")
    return ROLE_PERMISSIONS[role]


def normalize_role(value: Any, *, default: str = "") -> str:
    text = str(value or default).strip().lower()
    if text not in ROLE_PERMISSIONS:
        raise LumaError(f"role must be one of: {', '.join(VALID_ROLES)}")
    return text


def normalize_username(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not USERNAME_RE.fullmatch(text):
        raise LumaError("username must be 2-64 lowercase letters, digits, '.', '_' or '-' starting with a letter")
    return text


def normalize_display_name(value: Any, fallback: str = "") -> str:
    text = " ".join(str(value or "").split())[:NAME_LIMIT]
    return text or fallback


def normalize_email(value: Any) -> str:
    text = str(value or "").strip()[:EMAIL_LIMIT]
    if text and ("@" not in text or any(ch.isspace() for ch in text)):
        raise LumaError("email must be a valid email address or empty")
    return text


def normalize_app_scopes(value: Any, *, default: Sequence[str] | None = ("*",)) -> list[str]:
    if value is None:
        if default is None:
            raise LumaError("appScopes is required")
        return list(default)
    if isinstance(value, str):
        raw_items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        raw_items = [str(item or "").strip() for item in value]
    else:
        raise LumaError("appScopes must be a list of glob patterns")
    cleaned: list[str] = []
    for item in raw_items:
        if not item:
            continue
        if not SCOPE_RE.fullmatch(item):
            raise LumaError(f"invalid app scope pattern: {item!r}")
        if item not in cleaned:
            cleaned.append(item)
    if not cleaned:
        raise LumaError("appScopes must contain at least one pattern (use '*' for all apps)")
    if "*" in cleaned:
        return ["*"]
    return cleaned


def normalize_permissions(value: Any, *, role: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        raw_items = [str(item or "").strip() for item in value if str(item or "").strip()]
    else:
        raise LumaError("permissions must be a list of permission strings")
    if not raw_items:
        return []
    base = role_permissions(role)
    cleaned: list[str] = []
    for perm in raw_items:
        if perm == "*":
            if "*" not in base:
                raise ForbiddenError("only owner role may grant wildcard '*' permission")
            return ["*"]
        if perm not in ALL_PERMISSIONS:
            raise LumaError(f"unknown permission: {perm!r}")
        if "*" not in base and perm not in base:
            raise ForbiddenError(f"permission '{perm}' is not allowed for role '{role}'")
        if perm not in cleaned:
            cleaned.append(perm)
    return sorted(cleaned)


def _parse_json_list(raw: Any, default: Sequence[str]) -> list[str]:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return list(default)
    if not isinstance(parsed, list):
        return list(default)
    items = [str(item).strip() for item in parsed if str(item or "").strip()]
    return items or list(default)


# SQLite schema -------------------------------------------------------------

def _schema(conn: sqlite3.Connection, *, now: float | None = None) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS rbac_users("
        "id TEXT PRIMARY KEY,"
        "username TEXT UNIQUE NOT NULL,"
        "display_name TEXT NOT NULL,"
        "email TEXT NOT NULL DEFAULT '',"
        "role TEXT NOT NULL,"
        "app_scopes_json TEXT NOT NULL DEFAULT '[\"*\"]',"
        "status TEXT NOT NULL DEFAULT 'active',"
        "created_at REAL NOT NULL,"
        "updated_at REAL NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS rbac_api_tokens("
        "id TEXT PRIMARY KEY,"
        "name TEXT NOT NULL,"
        "token_prefix TEXT NOT NULL,"
        "token_hash TEXT NOT NULL UNIQUE,"
        "user_id TEXT NOT NULL,"
        "kind TEXT NOT NULL DEFAULT 'user',"
        "role TEXT NOT NULL,"
        "app_scopes_json TEXT NOT NULL DEFAULT '[\"*\"]',"
        "permissions_json TEXT NOT NULL DEFAULT '[]',"
        "expires_at REAL,"
        "last_used_at REAL,"
        "revoked_at REAL,"
        "created_by TEXT NOT NULL DEFAULT '',"
        "created_at REAL NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rbac_api_tokens_user_id ON rbac_api_tokens(user_id)"
    )
    at = _now(now)
    conn.execute(
        "INSERT OR IGNORE INTO rbac_users("
        "id,username,display_name,email,role,app_scopes_json,status,created_at,updated_at"
        ") VALUES(?,?,?,?,?,?,?,?,?)",
        (OWNER_USER_ID, OWNER_USERNAME, OWNER_DISPLAY_NAME, "", "owner", '["*"]', "active", at, at),
    )


def ensure_schema(conn: sqlite3.Connection, *, now: float | None = None) -> None:
    _schema(conn, now=now)


def _has_tables(conn: sqlite3.Connection) -> bool:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('rbac_users','rbac_api_tokens')"
    ).fetchall()
    return len(rows) == 2


@contextmanager
def _read() -> Iterator[sqlite3.Connection]:
    with database.transaction(immediate=False) as conn:
        if _has_tables(conn):
            yield conn
            return
    if not _writer_held_by_current_thread():
        with database.transaction(owner="rbac.schema") as conn:
            _schema(conn)
    with database.transaction(immediate=False) as conn:
        yield conn


def get_user_row(conn: sqlite3.Connection, user_id: str) -> Optional[sqlite3.Row]:
    if not user_id:
        return None
    return conn.execute("SELECT * FROM rbac_users WHERE id=?", (user_id,)).fetchone()


def principal_from_user_row(
    row: Mapping[str, Any],
    *,
    auth_kind: str = "session",
    token_id: str = "",
) -> Principal:
    role = str(row["role"] or "viewer")
    scopes = tuple(_parse_json_list(row["app_scopes_json"], ["*"]))
    perms = role_permissions(role)
    return Principal(
        id=str(row["id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"] or row["username"]),
        role=role,
        app_scopes=scopes,
        permissions=("*",) if "*" in perms else tuple(sorted(perms)),
        auth_kind=auth_kind,
        token_id=token_id,
        user_app_scopes=scopes,
    )


def _effective_token_permissions(
    *,
    token_role: str,
    explicit_perms: Sequence[str],
    kind: str,
    user_role: str,
) -> tuple[str, ...]:
    base = role_permissions(token_role)
    if explicit_perms:
        if "*" in explicit_perms:
            effective = base
        else:
            effective = frozenset(p for p in explicit_perms if "*" in base or p in base)
    else:
        effective = base
    if kind == "user":
        user_perms = role_permissions(user_role)
        if "*" not in user_perms:
            if "*" in effective:
                effective = user_perms
            else:
                effective = effective & user_perms
    if "*" in effective:
        return ("*",)
    return tuple(sorted(effective))


def resolve_api_token(token: str, *, touch: bool = True, now: float | None = None) -> Principal:
    """Validate an ``ltk_<id>_<secret>`` API token and return its bound Principal."""
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        raise LumaError("unauthorized")
    parts = token.split("_", 2)
    if len(parts) != 3 or parts[0] != "ltk" or not parts[1] or not parts[2]:
        raise LumaError("unauthorized")
    expected_prefix = f"ltk_{parts[1]}"
    token_hash = _hash(token)
    at = _now(now)
    stale = False
    token_row = None
    user_row = None
    with _read() as conn:
        if not _has_tables(conn):
            raise LumaError("unauthorized")
        token_row = conn.execute(
            "SELECT * FROM rbac_api_tokens WHERE token_hash=?",
            (token_hash,),
        ).fetchone()
        if token_row is None:
            raise LumaError("unauthorized")
        if not secrets.compare_digest(str(token_row["token_hash"]), token_hash):
            raise LumaError("unauthorized")
        if not secrets.compare_digest(str(token_row["token_prefix"]), expected_prefix):
            raise LumaError("unauthorized")
        if token_row["revoked_at"] is not None:
            raise LumaError("unauthorized")
        if token_row["expires_at"] is not None and float(token_row["expires_at"]) <= at:
            raise LumaError("unauthorized")
        user_row = conn.execute(
            "SELECT * FROM rbac_users WHERE id=?",
            (token_row["user_id"],),
        ).fetchone()
        if user_row is None or str(user_row["status"]) != "active":
            raise LumaError("unauthorized")
        last_used = token_row["last_used_at"]
        stale = last_used is None or (at - float(last_used)) >= TOKEN_TOUCH_SECONDS
    if touch and stale and not _writer_held_by_current_thread():
        with database.transaction(owner="rbac.touch_token") as conn:
            conn.execute(
                "UPDATE rbac_api_tokens SET last_used_at=? WHERE id=?",
                (at, str(token_row["id"])),
            )
    token_role = str(token_row["role"])
    kind = str(token_row["kind"] or "user")
    user_role = str(user_row["role"])
    explicit_perms = _parse_json_list(token_row["permissions_json"], [])
    permissions = _effective_token_permissions(
        token_role=token_role,
        explicit_perms=explicit_perms,
        kind=kind,
        user_role=user_role,
    )
    token_scopes = tuple(_parse_json_list(token_row["app_scopes_json"], ["*"]))
    user_scopes = tuple(_parse_json_list(user_row["app_scopes_json"], ["*"])) if kind == "user" else ("*",)
    effective_role = token_role
    if kind == "user" and ROLE_RANK.get(user_role, 0) < ROLE_RANK.get(token_role, 0):
        effective_role = user_role
    return Principal(
        id=str(user_row["id"]),
        username=str(user_row["username"]),
        display_name=str(user_row["display_name"] or user_row["username"]),
        role=effective_role,
        app_scopes=token_scopes,
        permissions=permissions,
        auth_kind="api-token",
        token_id=str(token_row["id"]),
        user_app_scopes=user_scopes,
    )


# Route-level permission mapping --------------------------------------------

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def required_permissions(method: str, path: str) -> tuple[str, ...]:
    """Return acceptable atomic permissions for ``(method, path)``.

    An empty tuple means any authenticated principal is allowed.
    Any unknown write endpoint fails closed to ``cluster:security:write``.
    """
    m = method.upper()
    p = str(path or "").split("?", 1)[0]

    # Identity / verification endpoints accessible to any authenticated principal.
    if p in {"/v1/auth/login/verify", "/v1/rbac/me"}:
        return ()

    # RBAC API endpoints.
    if p == "/v1/rbac/users" and m in _SAFE_METHODS:
        return ("rbac:read",)
    if p == "/v1/rbac/users" or p.startswith("/v1/rbac/users/"):
        return ("rbac:write",)
    if p == "/v1/rbac/tokens" and m in _SAFE_METHODS:
        return ("rbac:read", "tokens:self")
    if p == "/v1/rbac/tokens" or p.startswith("/v1/rbac/tokens/"):
        return ("rbac:write", "tokens:self")

    # Auth & forwardAuth endpoints.
    if p == "/v1/auth/forward":
        return ("observe:read",)
    if p == "/v1/auth/settings":
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:security:write",)
    if p in {"/v1/auth/passkeys", "/v1/auth/sessions"} and m in _SAFE_METHODS:
        return ()
    if p in {"/v1/auth/passkeys/remove", "/v1/auth/sessions/revoke", "/v1/auth/enrollments"}:
        return ()

    # Secrets.
    if p == "/v1/secrets":
        return ("app:secrets:read",) if m in _SAFE_METHODS else ("app:secrets:write",)
    if p == "/v1/secrets/remove":
        return ("app:secrets:write",)

    # Cluster metadata / settings / regions / nodes / addons.
    if p in {"/v1/status", "/v1/openapi.json", "/v1/control-resources", "/v1/dashboard"}:
        return ("cluster:read",)
    if p == "/v1/regions" or p.startswith("/v1/regions/"):
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:nodes:write",)
    if p.startswith("/v1/nodes/"):
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:nodes:write",)
    if p.startswith("/v1/security/"):
        return ("cluster:security:write",)
    if p == "/v1/dns/zones" or p.startswith("/v1/dns/zones/"):
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:settings:write",)
    if p == "/v1/registries" or p.startswith("/v1/registries/"):
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:settings:write",)
    if p == "/v1/git-providers" or p.startswith("/v1/git-providers/"):
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:settings:write",)
    if p == "/v1/cdn" or p.startswith("/v1/cdn/"):
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:settings:write",)
    p_clean = p.rstrip("/") or "/"
    if p_clean == "/v1/addons/register" or re.fullmatch(r"/v1/addons/[^/]+/unregister", p_clean):
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:security:write",)
    if p == "/v1/addons" or p.startswith("/v1/addons/"):
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:addons:write",)
    if p.startswith("/v1/dashboard/addons/eye/"):
        return ("observe:read",)
    if p == "/v1/builds/config":
        return ("cluster:settings:write",)
    if p.startswith("/v1/dashboard/setup/"):
        return ("cluster:settings:write",)
    if p in {"/v1/certificates/retry", "/v1/fleet/update", "/v1/dashboard/route-sentinel"}:
        return ("cluster:maintenance:write",)
    if p.startswith("/v1/dashboard/updates/"):
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:maintenance:write",)
    if p.startswith("/v1/governance/"):
        return ("cluster:read",) if m in _SAFE_METHODS else ("cluster:maintenance:write",)

    # Logs & observability.
    if p in {"/v1/dashboard/logs", "/v1/dashboard/logs/stream", "/v1/logs/query"}:
        return ("app:logs:read",)
    if p == "/v1/logs/filters" or p.startswith("/v1/logs/filters/"):
        return ("observe:read",) if m in _SAFE_METHODS else ("observe:write",)
    if p.startswith("/v1/alerting/"):
        return ("observe:read",) if m in _SAFE_METHODS else ("observe:write",)
    if p == "/v1/metrics":
        return ("observe:read",)
    if p == "/v1/dashboard/metrics/history" or p == "/v1/dashboard/metrics/history/batch":
        return ("observe:read",)
    if p == "/v1/dashboard/observe/settings":
        return ("observe:read",) if m in _SAFE_METHODS else ("observe:write",)
    if p.startswith("/v1/dashboard/observe/"):
        return ("observe:read",)

    # Application read / deploy / operate / builder / workflows / history.
    if p == "/v1/dashboard/runtime-events":
        return ("app:read",)
    if p == "/v1/services/history":
        return ("app:read",)
    if p in {"/v1/services/remove", "/v1/services/rollback", "/v1/applications/restart"}:
        return ("app:operate",)
    if p in {"/v1/dashboard/pull-diagnostics", "/v1/dashboard/pull-diagnostics/stream"}:
        return ("app:operate",)
    if p in {"/v1/applications/update", "/v1/applications/update/stream"}:
        return ("app:deploy",)
    if p == "/v1/workflows/check":
        return ("app:read",)
    if p == "/v1/workflows" or p.startswith("/v1/workflows/"):
        return ("app:read",) if m in _SAFE_METHODS else ("app:deploy",)
    if p == "/v1/history" or p.startswith("/v1/history/"):
        return ("app:read",)
    if p == "/v1/deployments/history" or p.startswith("/v1/deployments/history/"):
        return ("app:read",)
    if re.fullmatch(r"/v1/deployments/[^/]+/config", p):
        return ("app:read",)
    if p in {"/v1/deployments", "/v1/deployments/stream", "/v1/deployments/preview"}:
        return ("app:deploy",)
    if p in {"/v1/compose-deployments", "/v1/compose-deployments/stream", "/v1/compose-deployments/preview"}:
        return ("app:deploy",)
    if p == "/v1/builds" or p.startswith("/v1/builds/"):
        return ("app:read",) if m in _SAFE_METHODS else ("app:deploy",)
    if p.startswith("/v1/builder/"):
        return ("app:read",) if m in _SAFE_METHODS else ("app:deploy",)

    # Fail-closed default.
    if m in _SAFE_METHODS:
        return ("cluster:read",)
    return ("cluster:security:write",)


def required_permission(method: str, path: str) -> Optional[str]:
    """Return the primary required permission for ``(method, path)`` (or None)."""
    perms = required_permissions(method, path)
    return perms[0] if perms else None


def require_route_permission(method: str, path: str, principal: Principal) -> None:
    perms = required_permissions(method, path)
    if not perms:
        return
    if any(principal.has_permission(perm) for perm in perms):
        return
    expected = " or ".join(perms)
    raise ForbiddenError(f"forbidden: requires permission '{expected}' for {method.upper()} {path}")


# CRUD operations -----------------------------------------------------------

def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    if not _table_exists(conn, table):
        return False
    return any(str(row[1]) == column for row in conn.execute(f"PRAGMA table_info({table})"))


def _user_counts(conn: sqlite3.Connection, user_id: str, now: float) -> tuple[int, int, int]:
    passkey_count = 0
    if _column_exists(conn, "dashboard_passkeys", "user_id"):
        passkey_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM dashboard_passkeys WHERE user_id=?",
                (user_id,),
            ).fetchone()[0]
        )
    elif user_id == OWNER_USER_ID and _table_exists(conn, "dashboard_passkeys"):
        passkey_count = int(conn.execute("SELECT COUNT(*) FROM dashboard_passkeys").fetchone()[0])

    session_count = 0
    from . import dashboard_auth as _auth
    idle_cutoff = now - _auth.SESSION_IDLE_SECONDS
    if _column_exists(conn, "dashboard_sessions", "user_id"):
        session_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM dashboard_sessions WHERE user_id=? AND expires_at>? AND last_seen_at>?",
                (user_id, now, idle_cutoff),
            ).fetchone()[0]
        )
    elif user_id == OWNER_USER_ID and _table_exists(conn, "dashboard_sessions"):
        session_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM dashboard_sessions WHERE expires_at>? AND last_seen_at>?",
                (now, idle_cutoff),
            ).fetchone()[0]
        )

    token_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM rbac_api_tokens WHERE user_id=? AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?)",
            (user_id, now),
        ).fetchone()[0]
    )
    return passkey_count, session_count, token_count


def _user_payload(conn: sqlite3.Connection, row: sqlite3.Row, now: float) -> dict[str, Any]:
    uid = str(row["id"])
    passkeys, sessions, tokens = _user_counts(conn, uid, now)
    return {
        "id": uid,
        "username": str(row["username"]),
        "displayName": str(row["display_name"]),
        "email": str(row["email"] or ""),
        "role": str(row["role"]),
        "appScopes": _parse_json_list(row["app_scopes_json"], ["*"]),
        "status": str(row["status"]),
        "builtin": uid == OWNER_USER_ID,
        "passkeyCount": passkeys,
        "sessionCount": sessions,
        "tokenCount": tokens,
        "createdAt": int(row["created_at"]),
        "updatedAt": int(row["updated_at"]),
    }


def _token_status(row: sqlite3.Row, now: float) -> str:
    if row["revoked_at"] is not None:
        return "revoked"
    if row["expires_at"] is not None and float(row["expires_at"]) <= now:
        return "expired"
    return "active"


def _token_payload(
    row: sqlite3.Row,
    *,
    username: str,
    now: float,
) -> dict[str, Any]:
    role = str(row["role"])
    explicit = _parse_json_list(row["permissions_json"], [])
    base = role_permissions(role)
    if explicit:
        perms = ["*"] if "*" in explicit else sorted(explicit)
    else:
        perms = ["*"] if "*" in base else sorted(base)
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "tokenPrefix": str(row["token_prefix"]),
        "userId": str(row["user_id"]),
        "username": username,
        "kind": str(row["kind"] or "user"),
        "role": role,
        "appScopes": _parse_json_list(row["app_scopes_json"], ["*"]),
        "permissions": perms,
        "status": _token_status(row, now),
        "expiresAt": int(row["expires_at"]) if row["expires_at"] is not None else None,
        "lastUsedAt": int(row["last_used_at"]) if row["last_used_at"] is not None else None,
        "revokedAt": int(row["revoked_at"]) if row["revoked_at"] is not None else None,
        "createdBy": str(row["created_by"] or ""),
        "createdAt": int(row["created_at"]),
    }


def list_users(caller: Principal, *, now: float | None = None) -> dict[str, Any]:
    caller.require_permission("rbac:read")
    at = _now(now)
    with _read() as conn:
        rows = conn.execute(
            "SELECT * FROM rbac_users ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END, created_at ASC",
            (OWNER_USER_ID,),
        ).fetchall()
        return {"users": [_user_payload(conn, row, at) for row in rows]}


def create_user(
    caller: Principal,
    body: Mapping[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    caller.require_permission("rbac:write")
    username = normalize_username(body.get("username"))
    role = normalize_role(body.get("role"))
    if role == "owner" and not caller.is_owner:
        raise ForbiddenError("only an owner can create an owner user")
    display_name = normalize_display_name(body.get("displayName"), fallback=username)
    email = normalize_email(body.get("email"))
    app_scopes = normalize_app_scopes(body.get("appScopes"), default=("*",))
    if not caller.has_all_apps() and not scopes_within(app_scopes, caller.effective_app_scopes()):
        raise ForbiddenError("cannot assign appScopes broader than your own scope")
    at = _now(now)
    user_id = f"usr_{secrets.token_hex(6)}"
    with database.transaction(owner="rbac.create_user") as conn:
        _schema(conn, now=at)
        if conn.execute("SELECT 1 FROM rbac_users WHERE username=?", (username,)).fetchone():
            raise LumaError(f"user already exists: {username}")
        conn.execute(
            "INSERT INTO rbac_users("
            "id,username,display_name,email,role,app_scopes_json,status,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, username, display_name, email, role, json.dumps(app_scopes), "active", at, at),
        )
        row = conn.execute("SELECT * FROM rbac_users WHERE id=?", (user_id,)).fetchone()
        return {"user": _user_payload(conn, row, at)}


def update_user(
    caller: Principal,
    user_id: str,
    body: Mapping[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    caller.require_permission("rbac:write")
    uid = str(user_id or "").strip()
    if not uid:
        raise LumaError("user id is required")
    at = _now(now)
    should_disable = False
    with database.transaction(owner="rbac.update_user") as conn:
        _schema(conn, now=at)
        existing = conn.execute("SELECT * FROM rbac_users WHERE id=?", (uid,)).fetchone()
        if existing is None:
            raise LumaError(f"user not found: {uid}")
        existing_role = str(existing["role"])
        if existing_role == "owner" and not caller.is_owner:
            raise ForbiddenError("only an owner can modify an owner account")

        display_name = (
            normalize_display_name(body.get("displayName"), fallback=str(existing["username"]))
            if "displayName" in body and body.get("displayName") is not None
            else str(existing["display_name"])
        )
        email = (
            normalize_email(body.get("email"))
            if "email" in body and body.get("email") is not None
            else str(existing["email"] or "")
        )
        role = (
            normalize_role(body.get("role"))
            if "role" in body and body.get("role") is not None
            else existing_role
        )
        if role == "owner" and not caller.is_owner:
            raise ForbiddenError("only an owner can assign the owner role")

        if "appScopes" in body and body.get("appScopes") is not None:
            app_scopes = normalize_app_scopes(body.get("appScopes"), default=None)
            if not caller.has_all_apps() and not scopes_within(app_scopes, caller.effective_app_scopes()):
                raise ForbiddenError("cannot assign appScopes broader than your own scope")
        else:
            app_scopes = _parse_json_list(existing["app_scopes_json"], ["*"])

        status = (
            str(body.get("status") or "").strip().lower()
            if "status" in body and body.get("status") is not None
            else str(existing["status"])
        )
        if status not in VALID_USER_STATUSES:
            raise LumaError("status must be 'active' or 'disabled'")

        if uid == OWNER_USER_ID:
            if role != "owner":
                raise LumaError("built-in owner account role cannot be changed")
            if status != "active":
                raise LumaError("built-in owner account cannot be disabled")
            if app_scopes != ["*"]:
                raise LumaError("built-in owner account must retain '*' appScopes")
        if status == "disabled" and uid == caller.id:
            raise LumaError("cannot disable your own account")

        should_disable = status == "disabled"
        conn.execute(
            "UPDATE rbac_users SET display_name=?,email=?,role=?,app_scopes_json=?,status=?,updated_at=? WHERE id=?",
            (display_name, email, role, json.dumps(app_scopes), status, at, uid),
        )
        row = conn.execute("SELECT * FROM rbac_users WHERE id=?", (uid,)).fetchone()
        user_dict = _user_payload(conn, row, at)

    from . import addon_auth, dashboard_auth

    if should_disable:
        dashboard_auth.revoke_user_sessions(uid)
        addon_auth.revoke_user_addon_sessions(uid)
    else:
        addon_auth.invalidate_verify_cache(user_id=uid)
    return {"user": user_dict}


def set_user_status(
    caller: Principal,
    user_id: str,
    *,
    enabled: bool,
    now: float | None = None,
) -> dict[str, Any]:
    return update_user(
        caller,
        user_id,
        {"status": "active" if enabled else "disabled"},
        now=now,
    )


def invite_user(
    caller: Principal,
    user_id: str,
    body: Mapping[str, Any] | None = None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    caller.require_permission("rbac:write")
    uid = str(user_id or "").strip()
    if not uid:
        raise LumaError("user id is required")
    with _read() as conn:
        user = conn.execute("SELECT * FROM rbac_users WHERE id=?", (uid,)).fetchone()
    if user is None:
        raise LumaError(f"user not found: {uid}")
    if str(user["role"]) == "owner" and not caller.is_owner:
        raise ForbiddenError("only an owner can invite passkeys for an owner account")
    if str(user["status"]) != "active":
        raise LumaError("cannot invite a disabled user; enable the user first")
    from . import dashboard_auth

    enrollment = dashboard_auth.create_enrollment(
        body or {},
        user_id=uid,
        include_token=True,
        now=now,
    )
    return {
        "enrollment": {
            "url": enrollment["url"],
            "token": enrollment["token"],
            "expiresAt": enrollment["expiresAt"],
            "userId": uid,
            "username": str(user["username"]),
        }
    }


def list_api_tokens(caller: Principal, *, now: float | None = None) -> dict[str, Any]:
    can_read_all = caller.has_permission("rbac:read")
    if not can_read_all and not caller.has_permission("tokens:self"):
        raise ForbiddenError("forbidden: missing permission 'rbac:read' or 'tokens:self'")
    at = _now(now)
    with _read() as conn:
        users = {
            str(row["id"]): str(row["username"])
            for row in conn.execute("SELECT id,username FROM rbac_users")
        }
        if can_read_all:
            rows = conn.execute(
                "SELECT * FROM rbac_api_tokens ORDER BY created_at DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM rbac_api_tokens WHERE user_id=? ORDER BY created_at DESC",
                (caller.id,),
            ).fetchall()
        return {
            "tokens": [
                _token_payload(row, username=users.get(str(row["user_id"]), ""), now=at)
                for row in rows
            ]
        }


def _parse_expires_in_days(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise LumaError("expiresInDays must be a positive number")
    try:
        days = float(raw)
    except (TypeError, ValueError) as exc:
        raise LumaError("expiresInDays must be a positive number") from exc
    if not (0 < days <= MAX_TOKEN_EXPIRY_DAYS):
        raise LumaError(f"expiresInDays must be between 1 and {int(MAX_TOKEN_EXPIRY_DAYS)}")
    return days


def create_api_token(
    caller: Principal,
    body: Mapping[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    can_write_all = caller.has_permission("rbac:write")
    if not can_write_all and not caller.has_permission("tokens:self"):
        raise ForbiddenError("forbidden: missing permission 'rbac:write' or 'tokens:self'")

    name = normalize_display_name(body.get("name"))
    if not name:
        raise LumaError("token name is required")

    target_user_id = str(body.get("userId") or caller.id).strip()
    if target_user_id != caller.id and not can_write_all:
        raise ForbiddenError("cannot create API tokens for another user")

    kind = str(body.get("kind") or "user").strip().lower()
    if kind not in VALID_TOKEN_KINDS:
        raise LumaError("token kind must be 'user' or 'service'")
    if kind == "service" and not can_write_all:
        raise ForbiddenError("creating service tokens requires rbac:write")

    expires_days = _parse_expires_in_days(body.get("expiresInDays"))
    at = _now(now)
    expires_at = (at + expires_days * 86400.0) if expires_days is not None else None

    with database.transaction(owner="rbac.create_api_token") as conn:
        _schema(conn, now=at)
        target_user = conn.execute(
            "SELECT * FROM rbac_users WHERE id=?", (target_user_id,)
        ).fetchone()
        if target_user is None:
            raise LumaError(f"user not found: {target_user_id}")
        if str(target_user["role"]) == "owner" and not caller.is_owner:
            raise ForbiddenError("only an owner can create tokens for an owner account")
        if str(target_user["status"]) != "active":
            raise LumaError("cannot create tokens for a disabled user")

        default_role = caller.role if target_user_id == caller.id else str(target_user["role"])
        role = normalize_role(body.get("role"), default=default_role)
        if role == "owner" and not caller.is_owner:
            raise ForbiddenError("only an owner can create an owner token")
        if kind == "user" and ROLE_RANK[role] > ROLE_RANK.get(str(target_user["role"]), 0):
            raise ForbiddenError(
                f"user token role '{role}' cannot exceed user's role '{target_user['role']}'"
            )

        if "appScopes" in body and body.get("appScopes") is not None:
            app_scopes = normalize_app_scopes(body.get("appScopes"), default=None)
        elif target_user_id == caller.id:
            app_scopes = list(caller.effective_app_scopes())
        else:
            app_scopes = _parse_json_list(target_user["app_scopes_json"], ["*"])

        explicit_perms = normalize_permissions(body.get("permissions"), role=role)
        effective_perms = _effective_token_permissions(
            token_role=role,
            explicit_perms=explicit_perms,
            kind=kind,
            user_role=str(target_user["role"]),
        )

        # Anti-escalation guards:
        # 1. Non-owners can never mint permissions they do not hold themselves.
        if not caller.is_owner:
            if "*" in effective_perms:
                raise ForbiddenError("cannot create a wildcard token")
            for perm in effective_perms:
                if not caller.has_permission(perm):
                    raise ForbiddenError(f"cannot mint token with permission '{perm}' that you do not hold")
        # 2. Self-only callers cannot exceed their own role rank.
        if not can_write_all and ROLE_RANK[role] > ROLE_RANK.get(caller.role, 0):
            raise ForbiddenError(f"cannot mint token with role '{role}' above your role '{caller.role}'")
        # 3. Scoped callers can never mint tokens outside their own appScopes.
        if not caller.has_all_apps() and not scopes_within(app_scopes, caller.effective_app_scopes()):
            raise ForbiddenError("cannot mint token with appScopes broader than your own scope")
        # 4. User tokens cannot exceed the target user's appScopes when caller isn't owner/admin narrowing.
        target_scopes = _parse_json_list(target_user["app_scopes_json"], ["*"])
        if kind == "user" and not scopes_within(app_scopes, target_scopes):
            raise ForbiddenError("user token appScopes must stay within the user's appScopes")

        raw_id = secrets.token_hex(6)
        token_id = f"tok_{raw_id}"
        secret_part = secrets.token_urlsafe(24)
        plaintext = f"{TOKEN_PREFIX}{raw_id}_{secret_part}"
        token_prefix = f"{TOKEN_PREFIX}{raw_id}"
        token_hash = _hash(plaintext)

        conn.execute(
            "INSERT INTO rbac_api_tokens("
            "id,name,token_prefix,token_hash,user_id,kind,role,app_scopes_json,"
            "permissions_json,expires_at,last_used_at,revoked_at,created_by,created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,?)",
            (
                token_id,
                name,
                token_prefix,
                token_hash,
                target_user_id,
                kind,
                role,
                json.dumps(app_scopes),
                json.dumps(explicit_perms),
                expires_at,
                caller.id,
                at,
            ),
        )
        row = conn.execute("SELECT * FROM rbac_api_tokens WHERE id=?", (token_id,)).fetchone()
        record = _token_payload(row, username=str(target_user["username"]), now=at)
        return {"token": plaintext, "record": record}


def revoke_api_token(
    caller: Principal,
    token_id: str,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    can_write_all = caller.has_permission("rbac:write")
    if not can_write_all and not caller.has_permission("tokens:self"):
        raise ForbiddenError("forbidden: missing permission 'rbac:write' or 'tokens:self'")
    tid = str(token_id or "").strip()
    if not tid:
        raise LumaError("token id is required")
    at = _now(now)
    with database.transaction(owner="rbac.revoke_api_token") as conn:
        _schema(conn, now=at)
        row = conn.execute("SELECT * FROM rbac_api_tokens WHERE id=?", (tid,)).fetchone()
        if row is None:
            raise LumaError(f"API token not found: {tid}")
        if str(row["user_id"]) != caller.id and not can_write_all:
            raise ForbiddenError("cannot revoke another user's API token")
        if str(row["role"]) == "owner" and not caller.is_owner:
            raise ForbiddenError("only an owner can revoke an owner token")
        if row["revoked_at"] is None:
            conn.execute(
                "UPDATE rbac_api_tokens SET revoked_at=? WHERE id=?",
                (at, tid),
            )
    return {"revoked": True, "id": tid}


def create_service_token(
    *,
    name: str,
    role: str = "deployer",
    app_scopes: Sequence[str] | None = None,
    permissions: Sequence[str] | None = None,
    expires_in_days: float | None = None,
    created_by: str = OWNER_USER_ID,
    now: float | None = None,
) -> dict[str, Any]:
    """Mint a least-privilege service token (e.g., for ``luma-build``) backed by SQLite."""
    system_owner = owner_principal(auth_kind="root-token")
    body: dict[str, Any] = {
        "name": name,
        "userId": OWNER_USER_ID,
        "kind": "service",
        "role": role,
        "appScopes": list(app_scopes) if app_scopes is not None else ["*"],
    }
    if permissions is not None:
        body["permissions"] = list(permissions)
    if expires_in_days is not None:
        body["expiresInDays"] = expires_in_days
    result = create_api_token(system_owner, body, now=now)
    if created_by and created_by != OWNER_USER_ID:
        with database.transaction(owner="rbac.service_token_creator") as conn:
            conn.execute(
                "UPDATE rbac_api_tokens SET created_by=? WHERE id=?",
                (str(created_by), str(result["record"]["id"])),
            )
        result["record"]["createdBy"] = str(created_by)
    return result
