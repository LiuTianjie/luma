"""Unified Control Browser SSO (PKCE tickets + audience-bound sessions) for all Luma addons.

Every external-origin Luma addon (``builder``, ``eye``, and future plugins) shares
this single IdP protocol:

1. Addon redirects browser to ``{control}/dashboard/addon-login?addon=<id>&challenge=<S256>``.
2. Signed-in Control browser session posts ``POST /v1/auth/addon/<id>/authorize`` (same-origin
   CSRF protected) and receives a 60-second one-use ticket redirect to the addon's trusted
   registered HTTPS origin (never a client-supplied redirect URL).
3. Addon exchanges ``{code, verifier}`` server-to-server at ``POST /v1/auth/addon/<id>/exchange``
   for an opaque, audience-bound session token (``las_...``).
4. Addon verifies every request uncached at ``POST /v1/auth/addon/<id>/verify`` against the
   live Control parent browser session, so Control logout or Passkey revocation immediately
   invalidates every addon session across the entire fleet.
"""
from __future__ import annotations

import copy
import hashlib
import re
import secrets
import threading
from typing import Any

from . import addons, dashboard_auth as auth, database, rbac
from .state import load_auth_state

PROOF = re.compile(r"[A-Za-z0-9_-]{43}")
SESSION_GENERIC = re.compile(r"las_[A-Za-z0-9_-]{43}")
SESSION_BUILDER_LEGACY = re.compile(r"lbs_[A-Za-z0-9_-]{43}")
TICKET_SECONDS = 60
MAX_SESSIONS_PER_PARENT = 8
VERIFY_CACHE_TTL_SECONDS = 15.0
_VERIFY_CACHE_MAX_ENTRIES = 512

# Keyed by (db_path, addon_id, audience, token_hash) ->
#   (cached_at, deadline, user_id, session_hash, public_id, passkey_id, payload)
_verify_cache_lock = threading.Lock()
_verify_cache: dict[
    tuple[str, str, str, str],
    tuple[float, float, str, str, str, str, dict[str, Any]],
] = {}


def invalidate_verify_cache(
    *,
    user_id: str = "",
    session_hash: str = "",
    addon_id: str = "",
    token_hash: str = "",
) -> None:
    """Drop cached addon verify entries matching the given filter (or all entries)."""
    with _verify_cache_lock:
        if not any((user_id, session_hash, addon_id, token_hash)):
            _verify_cache.clear()
            return
        to_delete = [
            key
            for key, entry in _verify_cache.items()
            if (user_id and entry[2] == user_id)
            or (session_hash and entry[3] == session_hash)
            or (addon_id and key[1] == addon_id)
            or (token_hash and key[3] == token_hash)
        ]
        for key in to_delete:
            _verify_cache.pop(key, None)


def _valid_session_token(addon_id: str, token: str) -> bool:
    if SESSION_GENERIC.fullmatch(token):
        return True
    if addon_id == "builder" and SESSION_BUILDER_LEGACY.fullmatch(token):
        return True
    return False


def _target(addon_id: str) -> dict[str, str]:
    try:
        return addons.resolve_addon_sso_target(load_auth_state(), addon_id)
    except Exception as exc:
        raise auth.AuthError(str(exc), status=400, code="addon_sso_unavailable") from exc


def _schema(conn) -> None:
    auth._schema(conn)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dashboard_addon_tickets("
        "id_hash TEXT PRIMARY KEY,"
        "addon_id TEXT NOT NULL,"
        "session_hash TEXT NOT NULL,"
        "challenge TEXT NOT NULL,"
        "audience TEXT NOT NULL,"
        "expires_at REAL NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dashboard_addon_sessions("
        "id_hash TEXT PRIMARY KEY,"
        "addon_id TEXT NOT NULL,"
        "session_hash TEXT NOT NULL,"
        "audience TEXT NOT NULL,"
        "created_at REAL NOT NULL,"
        "expires_at REAL NOT NULL)"
    )


def _prune(conn, now: float) -> None:
    for table in ("dashboard_addon_tickets", "dashboard_addon_sessions"):
        conn.execute(
            f"DELETE FROM {table} WHERE expires_at<=? OR session_hash NOT IN "
            "(SELECT id_hash FROM dashboard_sessions WHERE expires_at>? AND last_seen_at>?)",
            (now, now, now - auth.SESSION_IDLE_SECONDS),
        )


def _parent(conn, session_hash: str, now: float):
    row = conn.execute(
        "SELECT * FROM dashboard_sessions WHERE id_hash=? AND expires_at>? AND last_seen_at>?",
        (session_hash, now, now - auth.SESSION_IDLE_SECONDS),
    ).fetchone()
    if row is None:
        raise auth.AuthError("Control browser session has expired")
    return row


def _has_table(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone() is not None


def authorize(addon_id: str, session_id: str, headers, body: dict[str, Any]) -> dict[str, Any]:
    """Mint a one-use PKCE sign-in ticket for a registered addon from a real Control session."""
    auth.session_credential("POST", headers, session_id)
    challenge = body.get("challenge")
    if not isinstance(challenge, str) or not PROOF.fullmatch(challenge):
        raise auth.AuthError("invalid addon sign-in challenge", status=400)
    target = _target(addon_id)
    clean_id = target["addonId"]
    audience = target["audience"]
    callback_path = target["callbackPath"]
    now = auth._clock()
    code = secrets.token_urlsafe(32)
    with database.transaction(owner=f"addon_auth.authorize.{clean_id}") as conn:
        _schema(conn)
        _prune(conn, now)
        parent = _parent(conn, auth._hash(session_id), now)
        conn.execute(
            "DELETE FROM dashboard_addon_tickets WHERE session_hash=? AND addon_id=?",
            (parent["id_hash"], clean_id),
        )
        conn.execute(
            "INSERT INTO dashboard_addon_tickets VALUES(?,?,?,?,?,?)",
            (auth._hash(code), clean_id, parent["id_hash"], challenge, audience, now + TICKET_SECONDS),
        )
    return {
        "redirectUrl": f"{audience}{callback_path}?code={code}",
        "addonId": clean_id,
        "name": target["name"],
    }


def exchange(addon_id: str, body: dict[str, Any], *, token_prefix: str = "las_") -> dict[str, Any]:
    """Exchange a one-use PKCE ticket + verifier for an opaque audience-bound addon session."""
    code, verifier = body.get("code"), body.get("verifier")
    if not all(isinstance(value, str) and PROOF.fullmatch(value) for value in (code, verifier)):
        raise auth.AuthError("invalid addon sign-in proof")
    target = _target(addon_id)
    clean_id = target["addonId"]
    audience = target["audience"]
    challenge = auth._b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    now = auth._clock()
    prefix = "lbs_" if (token_prefix == "lbs_" and clean_id == "builder") else "las_"
    token = prefix + secrets.token_urlsafe(32)
    with database.transaction(owner=f"addon_auth.exchange.{clean_id}") as conn:
        _schema(conn)
        _prune(conn, now)
        ticket = conn.execute(
            "SELECT * FROM dashboard_addon_tickets WHERE id_hash=?",
            (auth._hash(code),),
        ).fetchone()
        if (
            ticket is None
            or ticket["addon_id"] != clean_id
            or ticket["audience"] != audience
            or not secrets.compare_digest(ticket["challenge"], challenge)
        ):
            raise auth.AuthError("addon sign-in ticket is invalid or expired")
        parent = _parent(conn, ticket["session_hash"], now)
        conn.execute("DELETE FROM dashboard_addon_tickets WHERE id_hash=?", (auth._hash(code),))
        conn.execute(
            "INSERT INTO dashboard_addon_sessions VALUES(?,?,?,?,?,?)",
            (auth._hash(token), clean_id, parent["id_hash"], audience, now, parent["expires_at"]),
        )
        conn.execute(
            "DELETE FROM dashboard_addon_sessions WHERE id_hash IN ("
            "SELECT id_hash FROM dashboard_addon_sessions WHERE session_hash=? AND addon_id=? "
            "ORDER BY created_at DESC LIMIT -1 OFFSET ?)",
            (parent["id_hash"], clean_id, MAX_SESSIONS_PER_PARENT),
        )
    return {
        "authenticated": True,
        "token": token,
        "expiresAt": int(parent["expires_at"]),
        "audience": audience,
        "addonId": clean_id,
    }


def verify(addon_id: str, token: str) -> dict[str, Any]:
    """Verify an addon session against its live Control parent session with a short TTL cache.

    The in-process 15s cache avoids hammering SQLite on bursts of addon API calls and is
    explicitly invalidated on logout, session/passkey revocation, role/scope updates, and
    user disable.
    """
    target = _target(addon_id)
    clean_id = target["addonId"]
    audience = target["audience"]
    if not isinstance(token, str) or not _valid_session_token(clean_id, token):
        raise auth.AuthError("invalid addon browser session")
    now = auth._clock()
    token_hash = auth._hash(token)
    cache_key = (str(database.database_path()), clean_id, audience, token_hash)
    with _verify_cache_lock:
        cached = _verify_cache.get(cache_key)
        if cached is not None:
            cached_at, deadline, _uid, _shash, public_id, passkey_id, payload = cached
            if cached_at <= now < deadline:
                user_info = payload.get("user") or {}
                from ..security_audit import session_actor
                session_actor(
                    public_id,
                    passkey_id,
                    user_id=str(user_info.get("id") or ""),
                    username=str(user_info.get("username") or ""),
                    role=str(user_info.get("role") or ""),
                )
                return copy.deepcopy(payload)
            _verify_cache.pop(cache_key, None)

    with auth._read() as conn:
        session = None
        if _has_table(conn, "dashboard_addon_sessions"):
            row = conn.execute(
                "SELECT * FROM dashboard_addon_sessions WHERE id_hash=?",
                (token_hash,),
            ).fetchone()
            if row is not None and row["addon_id"] == clean_id:
                session = row
        # Rolling-upgrade compatibility: accept pre-existing Builder sessions stored
        # in the legacy dashboard_builder_sessions table until they expire or log out.
        if session is None and clean_id == "builder" and _has_table(conn, "dashboard_builder_sessions"):
            session = conn.execute(
                "SELECT * FROM dashboard_builder_sessions WHERE id_hash=?",
                (token_hash,),
            ).fetchone()
        if session is None or session["audience"] != audience or session["expires_at"] <= now:
            raise auth.AuthError("invalid addon browser session")
        parent = _parent(conn, session["session_hash"], now)
        user_id = str(parent["user_id"] or rbac.OWNER_USER_ID)
        user_row = rbac.get_user_row(conn, user_id)
        if user_row is None or str(user_row["status"]) != "active":
            raise auth.AuthError("Control browser session has expired")
        principal = rbac.principal_from_user_row(user_row, auth_kind="session")
    touched_last_seen = float(parent["last_seen_at"])
    if now - touched_last_seen >= auth.SESSION_TOUCH_SECONDS:
        with database.transaction(owner=f"addon_auth.touch.{clean_id}") as conn:
            conn.execute("UPDATE dashboard_sessions SET last_seen_at=? WHERE id_hash=?", (now, parent["id_hash"]))
        touched_last_seen = now
    from ..security_audit import session_actor

    session_actor(
        str(parent["public_id"]),
        str(parent["passkey_id"]),
        user_id=principal.id,
        username=principal.username,
        role=principal.role,
    )
    payload: dict[str, Any] = {
        "authenticated": True,
        "audience": audience,
        "expiresAt": int(parent["expires_at"]),
        "addonId": clean_id,
        "actor": str(parent["public_id"]),
        "user": {
            "id": principal.id,
            "username": principal.username,
            "role": principal.role,
            "appScopes": list(principal.effective_app_scopes()),
            "permissions": ["*"] if "*" in principal.permissions else sorted(principal.permissions),
        },
    }
    deadline = min(
        now + VERIFY_CACHE_TTL_SECONDS,
        float(session["expires_at"]),
        float(parent["expires_at"]),
        touched_last_seen + auth.SESSION_IDLE_SECONDS,
    )
    if deadline > now:
        with _verify_cache_lock:
            if len(_verify_cache) >= _VERIFY_CACHE_MAX_ENTRIES:
                _verify_cache.clear()
            _verify_cache[cache_key] = (
                now,
                deadline,
                principal.id,
                str(parent["id_hash"]),
                str(parent["public_id"]),
                str(parent["passkey_id"]),
                copy.deepcopy(payload),
            )
    return payload


def logout(addon_id: str, token: str) -> dict[str, Any]:
    """Sign out a single addon session without terminating the Control parent session."""
    info = verify(addon_id, token)
    clean_id = info["addonId"]
    token_hash = auth._hash(token)
    with database.transaction(owner=f"addon_auth.logout.{clean_id}") as conn:
        if _has_table(conn, "dashboard_addon_sessions"):
            conn.execute("DELETE FROM dashboard_addon_sessions WHERE id_hash=?", (token_hash,))
        if clean_id == "builder" and _has_table(conn, "dashboard_builder_sessions"):
            conn.execute("DELETE FROM dashboard_builder_sessions WHERE id_hash=?", (token_hash,))
    invalidate_verify_cache(token_hash=token_hash)
    return {"signedOut": True}


def revoke_addon(addon_id: str) -> None:
    """Invalidate all pending tickets and active SSO sessions for an addon."""
    clean_id = addons.validate_addon_id(addon_id)
    with database.transaction(owner=f"addon_auth.revoke.{clean_id}") as conn:
        if _has_table(conn, "dashboard_addon_tickets"):
            conn.execute("DELETE FROM dashboard_addon_tickets WHERE addon_id=?", (clean_id,))
        if _has_table(conn, "dashboard_addon_sessions"):
            conn.execute("DELETE FROM dashboard_addon_sessions WHERE addon_id=?", (clean_id,))
        if clean_id == "builder":
            if _has_table(conn, "dashboard_builder_tickets"):
                conn.execute("DELETE FROM dashboard_builder_tickets")
            if _has_table(conn, "dashboard_builder_sessions"):
                conn.execute("DELETE FROM dashboard_builder_sessions")
    invalidate_verify_cache(addon_id=clean_id)


def revoke_user_addon_sessions(user_id: str) -> int:
    """Immediately revoke all addon SSO tickets and sessions owned by ``user_id``."""
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    now = auth._clock()
    revoked = 0
    with database.transaction(owner="addon_auth.revoke_user") as conn:
        auth._schema(conn)
        for table in ("dashboard_addon_tickets", "dashboard_addon_sessions"):
            if _has_table(conn, table):
                count = conn.execute(
                    f"DELETE FROM {table} WHERE session_hash IN "
                    "(SELECT id_hash FROM dashboard_sessions WHERE user_id=?) "
                    "OR session_hash NOT IN "
                    "(SELECT id_hash FROM dashboard_sessions WHERE expires_at>? AND last_seen_at>?)",
                    (uid, now, now - auth.SESSION_IDLE_SECONDS),
                ).rowcount
                if table == "dashboard_addon_sessions":
                    revoked += int(count)
        for legacy_table in ("dashboard_builder_tickets", "dashboard_builder_sessions"):
            if _has_table(conn, legacy_table):
                count = conn.execute(
                    f"DELETE FROM {legacy_table} WHERE session_hash IN "
                    "(SELECT id_hash FROM dashboard_sessions WHERE user_id=?) "
                    "OR session_hash NOT IN "
                    "(SELECT id_hash FROM dashboard_sessions WHERE expires_at>? AND last_seen_at>?)",
                    (uid, now, now - auth.SESSION_IDLE_SECONDS),
                ).rowcount
                if legacy_table == "dashboard_builder_sessions":
                    revoked += int(count)
    invalidate_verify_cache(user_id=uid)
    return revoked
