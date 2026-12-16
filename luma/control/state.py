from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any, Callable, Dict, TypeVar

from ..errors import LumaError


DEFAULT_STATE_DIR = Path("/opt/luma/control")
STATE_FILE = "control.json"
T = TypeVar("T")


def state_dir() -> Path:
    return Path(os.environ.get("LUMA_CONTROL_STATE_DIR") or DEFAULT_STATE_DIR)


def state_path() -> Path:
    return state_dir() / STATE_FILE


def _load_json_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise LumaError(f"control state not initialized: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LumaError(f"cannot read control state {path}: {exc}") from exc
    try:
        from ..secret_storage import context, loads
        data = loads(raw, context("control-json"))
    except ValueError as exc:
        raise LumaError(
            f"control state {path} is corrupt (invalid JSON): {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise LumaError(f"invalid control state: {path}")
    return data


def _save_json_state(data: Dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    from ..secret_storage import context, dumps
    payload = dumps(data, context("control-json")) + "\n"
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            tmp_path.chmod(0o600)
        except PermissionError:
            pass
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _main_path(path: Path | None) -> bool:
    return path is None or Path(path).resolve() == state_path().resolve()


def is_initialized() -> bool:
    """Read-only existence check; does not create a default production path."""
    from .database import database_path
    if any((state_dir() / name).exists() for name in ("control-sqlite-authority.json", "control-sqlite-migration.json")):
        # Existing installation with a missing DB needs recovery, not new tokens.
        return True
    if state_path().is_file():
        return True
    path = database_path()
    if not path.is_file():
        return False
    import sqlite3
    conn = None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        return conn.execute("SELECT 1 FROM database_meta WHERE key='state_initialized'").fetchone() is not None
    except sqlite3.Error:
        # A corrupt DB is present state: load_state must report corruption,
        # never silently replace it with freshly generated credentials.
        return True
    finally:
        if conn is not None:
            conn.close()


# Task receipts and build/deployment history have their own entity and paginated
# readers. Hydrating them (with every event row) on each request made handlers
# that only check a token take seconds once history grew, so a full snapshot
# loads them only when a caller actually touches one of these keys.
DEFERRED_KINDS = frozenset({
    "agentTasks", "builderTasks", "builderTaskIdempotency", "builderSourceSnapshots",
    "buildRuns", "deploymentEvents",
})


class _DeferredState(dict):
    """Detached state snapshot whose history collections load on first access."""

    def __init__(self, data: Dict[str, Any], deferred: set[str]):
        super().__init__(data)
        self._deferred = set(deferred)

    def _resolve(self, key: Any) -> None:
        pending = getattr(self, "_deferred", None)
        if not pending or key not in pending:
            return
        pending.discard(key)
        from .database import read_state, transaction
        with transaction(immediate=False) as conn:
            loaded = read_state(conn, kinds={key}, include_config=False)
        if key in loaded:
            dict.__setitem__(self, key, loaded[key])

    def _resolve_all(self) -> None:
        for key in list(getattr(self, "_deferred", ())):
            self._resolve(key)

    def __getitem__(self, key):
        self._resolve(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self._resolve(key)
        return super().get(key, default)

    def __contains__(self, key):
        return key in getattr(self, "_deferred", ()) or super().__contains__(key)

    def setdefault(self, key, default=None):
        self._resolve(key)
        return super().setdefault(key, default)

    def pop(self, key, *default):
        self._resolve(key)
        return super().pop(key, *default)

    def __setitem__(self, key, value):
        getattr(self, "_deferred", set()).discard(key)
        super().__setitem__(key, value)

    def __delitem__(self, key):
        self._resolve(key)
        super().__delitem__(key)

    def update(self, *args, **kwargs):
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    # Whole-snapshot views (iteration, copies, serialization) see every key.
    def __iter__(self):
        self._resolve_all()
        return super().__iter__()

    def __len__(self):
        self._resolve_all()
        return super().__len__()

    def __bool__(self):
        # Metadata presence is enough for ``state or {}``; resolving history
        # here can turn a current-runtime lookup into a full log scan.
        return dict.__len__(self) > 0 or bool(getattr(self, "_deferred", ()))

    def keys(self):
        self._resolve_all()
        return super().keys()

    def items(self):
        self._resolve_all()
        return super().items()

    def values(self):
        self._resolve_all()
        return super().values()

    def copy(self):
        self._resolve_all()
        return dict(super().items())

    def __eq__(self, other):
        self._resolve_all()
        return dict(super().items()) == other

    __hash__ = None

    def __repr__(self):
        self._resolve_all()
        return repr(dict(super().items()))

    def __copy__(self):
        return self.copy()

    def __deepcopy__(self, memo):
        import copy
        return copy.deepcopy(self.copy(), memo)

    def __reduce__(self):
        return (dict, (self.copy(),))


def load_state(path: Path | None = None) -> Dict[str, Any]:
    if not _main_path(path):
        return _load_json_state(Path(path))
    from .database import database_path, ensure_initialized, read_state, transaction
    if not is_initialized():
        raise LumaError(f"control state not initialized: {database_path()}; run luma bootstrap")
    # Import (only once) under a writer transaction before the read snapshot.
    ensure_initialized()
    with transaction(immediate=False) as conn:
        kinds = {row[0] for row in conn.execute("SELECT kind FROM control_collections")}
        state = read_state(conn, kinds=kinds - DEFERRED_KINDS)
    return _DeferredState(state, kinds & DEFERRED_KINDS)


def load_runtime_state(*, task_id: str = "") -> Dict[str, Any]:
    """Node snapshot and, when needed, one active receipt's cancellation flag."""
    from .database import database_path, ensure_initialized, read_entity_metadata, read_state, transaction
    if not is_initialized():
        raise LumaError(f"control state not initialized: {database_path()}; run luma bootstrap")
    ensure_initialized()
    with transaction(immediate=False) as conn:
        state = read_state(conn, kinds={"nodes"})
        if task_id:
            try:
                state["agentTasks"] = {task_id: read_entity_metadata(conn, "agentTasks", task_id)}
            except KeyError:
                state["agentTasks"] = {}
        return state


def load_dashboard_state() -> Dict[str, Any]:
    """Read overview configuration and current nodes without history rows."""
    from .database import database_path, ensure_initialized, read_state, transaction
    if not is_initialized():
        raise LumaError(f"control state not initialized: {database_path()}; run luma bootstrap")
    ensure_initialized()
    with transaction(immediate=False) as conn:
        # Build runs, deployment events, and task receipts are served by their
        # own paginated endpoints and need not be materialized on every refresh.
        return read_state(conn, kinds={"nodes"})


def load_metrics_state() -> Dict[str, Any]:
    """Metrics need node samples and active task metadata, never event history."""
    from .database import decode_payload, ensure_initialized, read_state, transaction
    ensure_initialized()
    with transaction(immediate=False) as conn:
        state = read_state(conn, kinds={"nodes"})
        for kind in ("agentTasks", "builderTasks", "buildRuns"):
            state[kind] = {
                row[0]: decode_payload(conn, row[1], "control_entities", kind, row[0]) for row in conn.execute(
                    "SELECT id,payload FROM control_entities WHERE kind=? AND status IN ('queued','running')",
                    (kind,),
                )
            }
        return state


def load_entity(kind: str, identifier: str) -> Dict[str, Any] | None:
    """Read one task/receipt without loading unrelated history or event streams."""
    from .database import ensure_initialized, read_entity, transaction
    ensure_initialized()
    with transaction(immediate=False) as conn:
        try:
            return read_entity(conn, kind, identifier)
        except KeyError:
            return None


def load_auth_state() -> Dict[str, Any]:
    """Read authentication/config keys without hydrating task/build history."""
    from .database import database_path, ensure_initialized, read_state, transaction
    if not is_initialized():
        raise LumaError(f"control state not initialized: {database_path()}; run luma bootstrap")
    ensure_initialized()
    with transaction(immediate=False) as conn:
        return read_state(conn, kinds=set())


def save_state(data: Dict[str, Any], path: Path | None = None) -> None:
    if not _main_path(path):
        _save_json_state(data, Path(path))
        return
    from .database import ensure_initialized, initialized, transaction, write_state
    with transaction() as conn:
        if not initialized(conn):
            ensure_initialized(conn, initial_state=data)
        write_state(conn, data)


def _detach(value: Any) -> Any:
    # A callback may return a collection, or a structure containing one. Never
    # let lazy database handles escape after their transaction has closed.
    if isinstance(value, dict):
        return {key: _detach(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_detach(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_detach(item) for item in value)
    return value


def mutate_state(mutator: Callable[[Dict[str, Any]], Any], *, metadata_kinds: set[str] | None = None) -> Any:
    from .database import ensure_initialized, read_state, transaction, write_state
    with transaction(owner=getattr(mutator, "__qualname__", type(mutator).__name__)) as conn:
        ensure_initialized(conn)
        state = read_state(conn, lazy=True, metadata_kinds=metadata_kinds)
        result = mutator(state)
        write_state(conn, state)
        return _detach(result)


def mutate_state_if_changed(mutator: Callable[[Dict[str, Any]], tuple[T, bool]], *, metadata_kinds: set[str] | None = None) -> T:
    """Claim/read/update atomically; idle polls perform no state-row writes."""
    from .database import ensure_initialized, read_state, transaction, write_state
    with transaction(owner=getattr(mutator, "__qualname__", type(mutator).__name__)) as conn:
        ensure_initialized(conn)
        state = read_state(conn, lazy=True, metadata_kinds=metadata_kinds)
        result, changed = mutator(state)
        if changed:
            write_state(conn, state)
        return _detach(result)


def new_state(*, domain: str, cluster_id: str | None = None) -> Dict[str, Any]:
    return {
        "clusterId": cluster_id or f"luma-{secrets.token_hex(4)}",
        "domain": domain,
        "deployToken": secrets.token_urlsafe(32),
        "joinToken": secrets.token_urlsafe(32),
        "nomadAddr": "http://127.0.0.1:4646",
        "nomadRpcAddr": "",
        "createdBy": "luma",
    }


def init_state(*, domain: str, cluster_id: str | None = None, overwrite: bool = False) -> Dict[str, Any]:
    from .database import ensure_initialized, initialized, read_state, transaction, write_state
    with transaction() as conn:
        if initialized(conn) or state_path().exists():
            ensure_initialized(conn)
            if not overwrite:
                return read_state(conn)
        data = new_state(domain=domain, cluster_id=cluster_id)
        ensure_initialized(conn, initial_state=data)
        if overwrite:
            write_state(conn, data)
        return data


def require_token(state: Dict[str, Any], token: str, *, token_type: str) -> None:
    key = {
        "deploy": "deployToken",
        "join": "joinToken",
    }.get(token_type)
    if not key:
        raise LumaError(f"unknown token type: {token_type}")
    from ..security_audit import authenticated, credential_id
    if token_type == "deploy":
        from . import rbac

        if isinstance(token, rbac.SessionCredential):
            rbac.bind_principal(token.principal)
            authenticated(
                "session",
                token.session_public_id,
                user_id=token.principal.id,
                username=token.principal.username,
                role=token.principal.role,
            )
            return
        expected = str(state.get(key) or "")
        if expected and isinstance(token, str) and secrets.compare_digest(expected, token):
            owner = rbac.owner_principal(auth_kind="root-token")
            rbac.bind_principal(owner)
            authenticated(
                token_type,
                credential_id(token),
                user_id=owner.id,
                username=owner.username,
                role=owner.role,
            )
            return
        if isinstance(token, str) and token.startswith(rbac.TOKEN_PREFIX):
            principal = rbac.resolve_api_token(token, touch=True)
            rbac.bind_principal(principal)
            authenticated(
                "api-token",
                f"{principal.id}:{principal.token_id}",
                user_id=principal.id,
                username=principal.username,
                role=principal.role,
                token_id=principal.token_id,
            )
            return
        raise LumaError("unauthorized")
    expected = str(state.get(key) or "")
    if not expected or not isinstance(token, str) or not secrets.compare_digest(expected, token):
        raise LumaError("unauthorized")
    authenticated(token_type, credential_id(token))
