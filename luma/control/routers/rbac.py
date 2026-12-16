"""RBAC user, passkey invite, and scoped API token FastAPI routes."""

from __future__ import annotations

import urllib.parse
from typing import Any, Dict

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from .. import rbac
from .deps import AuthenticatedAPIRoute, allow_empty_body, require_authenticated_token

router = APIRouter(route_class=AuthenticatedAPIRoute, tags=["rbac"])


def _json_no_store(payload: Dict[str, Any], *, status: int = 200) -> Response:
    from .. import server

    response = server._json_response(status, payload)
    response.headers["Cache-Control"] = "no-store"
    return response


def _caller(token: str) -> rbac.Principal:
    from ..state import load_auth_state, require_token

    require_token(load_auth_state(), token, token_type="deploy")
    return rbac.require_current_principal()


def _body(request: Request) -> Dict[str, Any]:
    raw = getattr(request.state, "luma_body", None)
    return raw if isinstance(raw, dict) else {}


@router.get("/v1/rbac/me", summary="Return the current authenticated RBAC principal")
async def get_me(token: str = Depends(require_authenticated_token)) -> Response:
    def _run() -> Dict[str, Any]:
        return {"principal": _caller(token).to_dict()}

    return _json_no_store(await run_in_threadpool(_run))


@router.get("/v1/rbac/users", summary="List RBAC users with passkey, session, and token counts")
async def list_users(token: str = Depends(require_authenticated_token)) -> Response:
    def _run() -> Dict[str, Any]:
        return rbac.list_users(_caller(token))

    return _json_no_store(await run_in_threadpool(_run))


@router.post("/v1/rbac/users", summary="Create a new RBAC user")
async def create_user(
    request: Request,
    token: str = Depends(require_authenticated_token),
) -> Response:
    body = _body(request)

    def _run() -> Dict[str, Any]:
        return rbac.create_user(_caller(token), body)

    return _json_no_store(await run_in_threadpool(_run))


@router.post("/v1/rbac/users/{user_id}/invite", summary="Create a one-time passkey enrollment link for a user")
@allow_empty_body
async def invite_user(
    user_id: str,
    request: Request,
    token: str = Depends(require_authenticated_token),
) -> Response:
    uid = urllib.parse.unquote(user_id)
    body = _body(request)

    def _run() -> Dict[str, Any]:
        return rbac.invite_user(_caller(token), uid, body)

    return _json_no_store(await run_in_threadpool(_run))


@router.post("/v1/rbac/users/{user_id}/disable", summary="Disable a user and revoke all active sessions and tokens")
@allow_empty_body
async def disable_user(
    user_id: str,
    token: str = Depends(require_authenticated_token),
) -> Response:
    uid = urllib.parse.unquote(user_id)

    def _run() -> Dict[str, Any]:
        return rbac.set_user_status(_caller(token), uid, enabled=False)

    return _json_no_store(await run_in_threadpool(_run))


@router.post("/v1/rbac/users/{user_id}/enable", summary="Re-enable a disabled RBAC user")
@allow_empty_body
async def enable_user(
    user_id: str,
    token: str = Depends(require_authenticated_token),
) -> Response:
    uid = urllib.parse.unquote(user_id)

    def _run() -> Dict[str, Any]:
        return rbac.set_user_status(_caller(token), uid, enabled=True)

    return _json_no_store(await run_in_threadpool(_run))


@router.post("/v1/rbac/users/{user_id}", summary="Update an RBAC user's display name, email, role, scopes, or status")
async def update_user(
    user_id: str,
    request: Request,
    token: str = Depends(require_authenticated_token),
) -> Response:
    uid = urllib.parse.unquote(user_id)
    body = _body(request)

    def _run() -> Dict[str, Any]:
        return rbac.update_user(_caller(token), uid, body)

    return _json_no_store(await run_in_threadpool(_run))


@router.get("/v1/rbac/tokens", summary="List scoped API tokens visible to the caller")
async def list_tokens(token: str = Depends(require_authenticated_token)) -> Response:
    def _run() -> Dict[str, Any]:
        return rbac.list_api_tokens(_caller(token))

    return _json_no_store(await run_in_threadpool(_run))


@router.post("/v1/rbac/tokens", summary="Create a new scoped API token (plaintext returned once)")
async def create_token(
    request: Request,
    token: str = Depends(require_authenticated_token),
) -> Response:
    body = _body(request)

    def _run() -> Dict[str, Any]:
        return rbac.create_api_token(_caller(token), body)

    return _json_no_store(await run_in_threadpool(_run))


@router.post("/v1/rbac/tokens/{token_id}/revoke", summary="Revoke an API token immediately")
@allow_empty_body
async def revoke_token(
    token_id: str,
    token: str = Depends(require_authenticated_token),
) -> Response:
    tid = urllib.parse.unquote(token_id)

    def _run() -> Dict[str, Any]:
        return rbac.revoke_api_token(_caller(token), tid)

    return _json_no_store(await run_in_threadpool(_run))
