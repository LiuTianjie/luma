"""Dashboard adapter for the independent Builder's public API."""
from __future__ import annotations

import re
import urllib.parse
from typing import Any

from ..errors import LumaError
from .state import load_auth_state, require_token


def service_url(state: dict[str, Any]) -> str:
    from . import addons
    url = addons.resolve_addon_url(state, "builder")
    parsed = urllib.parse.urlsplit(url)
    if not url:
        raise LumaError("独立 Builder 尚未配置：请运行 `luma addon install builder` 部署 luma-build，或在 Control 设置 LUMA_BUILD_URL")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise LumaError("invalid configured Builder URL")
    return url


def _client(token: str):
    from ..cli.builder import BuilderClient

    state = load_auth_state()
    require_token(state, token, token_type="deploy")
    # The endpoint is operator configuration, never a browser-supplied URL.
    # Reuse Control's server-to-server credential after Control RBAC succeeds.
    bearer = str(state.get("deployToken") or "").strip() or str(token)
    return BuilderClient(service_url(state), bearer), state


def status(token: str) -> dict[str, Any]:
    client, _ = _client(token)
    return client.request("GET", "/v1/status")


def _repo_app_name(repo_url: str) -> str:
    raw = str(repo_url or "").strip()
    if not raw:
        return ""
    path = urllib.parse.urlsplit(raw).path if "://" in raw else raw.split(":", 1)[-1]
    tail = path.rstrip("/").rsplit("/", 1)[-1]
    if tail.endswith(".git"):
        tail = tail[:-4]
    return tail.strip()


def _manifest_app_name(raw_manifest: Any) -> str:
    if not isinstance(raw_manifest, str) or not raw_manifest.strip():
        return ""
    try:
        import yaml

        parsed = yaml.safe_load(raw_manifest)
    except Exception:
        return ""
    if not isinstance(parsed, dict):
        return ""
    name = parsed.get("name")
    return str(name).strip() if isinstance(name, str) and name.strip() else ""


def _build_detail_app_target(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    build = payload.get("build") if isinstance(payload.get("build"), dict) else payload
    if not isinstance(build, dict):
        return ""
    for key in ("app", "service", "deployment", "name", "slug"):
        val = build.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    manifest_name = _manifest_app_name(build.get("manifest"))
    if manifest_name:
        return manifest_name
    for key in ("repoUrl", "repo_url", "repository", "source"):
        val = build.get(key)
        if isinstance(val, str) and val.strip():
            tail = _repo_app_name(val)
            if tail:
                return tail
    return ""


def submit(token: str, body: dict[str, Any]) -> dict[str, Any]:
    from . import server

    client, state = _client(token)
    server._reject_control_maintenance(state)
    # Runner selection and the ACR destination belong to Builder configuration.
    # Ignore old form fields rather than pinning a cluster node or localhost registry.
    allowed = {"ref", "region", "exposure", "domain", "port", "manifest", "platform", "context", "dockerfile", "envSecrets"}
    request = {key: value for key, value in body.items() if key in allowed}
    provider_id = str(body.get("providerId") or "").strip()
    repository = str(body.get("repository") or "").strip()
    if provider_id and repository:
        provider = server._require_git_provider(state, provider_id)
        request["repoUrl"] = server._git_provider_clone_url(provider, repository)
    else:
        request["repoUrl"] = server.normalize_import_repo_url(str(body.get("repoUrl") or "").strip())
    if not request["repoUrl"]:
        raise LumaError("repoUrl or providerId + repository is required")
    from . import rbac

    principal = rbac.current_principal()
    if principal is not None and not principal.has_all_apps():
        if "manifest" in request and request["manifest"] is not None and str(request["manifest"]).strip():
            manifest_name = _manifest_app_name(request["manifest"])
            if not manifest_name:
                raise rbac.ForbiddenError(
                    "forbidden: manifest must declare an application name within your appScopes"
                )
            principal.require_app(manifest_name)
        else:
            repo_tail = _repo_app_name(request["repoUrl"])
            principal.require_app(repo_tail)
    # Control's saved accounts browse repositories. Builder resolves its own
    # scoped clone credential by the resulting URL, not a Control credential ID.
    request["deploy"] = True
    return client.request("POST", "/v1/builds", request)


def detail(token: str, build_id: str, after_seq: str = "0") -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", build_id):
        raise LumaError("invalid Builder build ID")
    try:
        after = max(0, int(after_seq))
    except ValueError as exc:
        raise LumaError("afterSeq must be an integer") from exc
    client, _ = _client(token)
    result = client.request("GET", f"/v1/builds/{build_id}?afterSeq={after}")
    from . import rbac

    principal = rbac.current_principal()
    if principal is not None and not principal.has_all_apps():
        principal.require_app(_build_detail_app_target(result))
    return result
