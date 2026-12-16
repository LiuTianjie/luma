"""Luma CLI: RBAC user management and scoped API token commands."""
from __future__ import annotations

import argparse
import time
from typing import Any, Dict, List

from ..errors import LumaError
from . import common
from .common import _control_context, _output_format, _print_success, _print_table


def _local_time(value: Any) -> str:
    if not value:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(value)))


def _parse_csv(raw: str | None) -> List[str]:
    if not raw:
        return []
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def _resolve_user_id(client: common.ControlClient, identifier: str) -> str:
    wanted = str(identifier or "").strip()
    if not wanted:
        raise LumaError("user id or username is required")
    if wanted.startswith("usr_"):
        return wanted
    result = client.list_rbac_users()
    users = [item for item in result.get("users") or [] if isinstance(item, dict)]
    lower = wanted.lower()
    for user in users:
        if str(user.get("username") or "").lower() == lower or str(user.get("id") or "") == wanted:
            return str(user["id"])
    raise LumaError(f"user not found: {wanted}")


def cmd_user(args: argparse.Namespace) -> int:
    endpoint, token, insecure, resolve_ip = _control_context(args, require_token=True)
    client = common.ControlClient(endpoint, token, insecure=insecure, resolve_ip=resolve_ip)
    output_format = _output_format(args)
    sub = args.user_command

    if sub == "list":
        result = client.list_rbac_users()
        users = [item for item in result.get("users") or [] if isinstance(item, dict)]
        if output_format != "text":
            _print_success(args, {"users": users})
            return 0
        if not users:
            print("No users found")
            return 0
        rows = [
            [
                str(item.get("id") or ""),
                str(item.get("username") or ""),
                str(item.get("role") or ""),
                ",".join(str(s) for s in (item.get("appScopes") or ["*"])),
                str(item.get("status") or ""),
                str(item.get("passkeyCount") or 0),
                str(item.get("tokenCount") or 0),
            ]
            for item in users
        ]
        _print_table(["id", "username", "role", "app scopes", "status", "passkeys", "tokens"], rows)
        return 0

    if sub == "create":
        scopes = _parse_csv(args.scopes) or ["*"]
        result = client.create_rbac_user(
            username=args.username,
            role=args.role,
            display_name=str(args.display_name or ""),
            email=str(args.email or ""),
            app_scopes=scopes,
        )
        if output_format != "text":
            _print_success(args, result)
            return 0
        user = result.get("user") if isinstance(result.get("user"), dict) else {}
        print(
            f"User created: {user.get('username', args.username)} "
            f"(id={user.get('id', '')}, role={user.get('role', args.role)}, "
            f"scopes={','.join(user.get('appScopes') or scopes)})"
        )
        return 0

    if sub == "invite":
        user_id = _resolve_user_id(client, args.user)
        result = client.invite_rbac_user(user_id, name=str(args.name or ""))
        if output_format != "text":
            _print_success(args, result)
            return 0
        enrollment = result.get("enrollment") if isinstance(result.get("enrollment"), dict) else {}
        print(f"Passkey invite link for {enrollment.get('username', user_id)}:")
        print(f"  {enrollment.get('url', '')}")
        print(f"Works once and expires at {_local_time(enrollment.get('expiresAt'))}. Treat it like a password.")
        return 0

    if sub == "set-role":
        user_id = _resolve_user_id(client, args.user)
        result = client.update_rbac_user(user_id, role=args.role)
        if output_format != "text":
            _print_success(args, result)
            return 0
        user = result.get("user") if isinstance(result.get("user"), dict) else {}
        print(f"Updated role for {user.get('username', user_id)}: {user.get('role', args.role)}")
        return 0

    if sub == "set-scopes":
        user_id = _resolve_user_id(client, args.user)
        scopes = _parse_csv(args.scopes)
        if not scopes:
            raise LumaError("at least one app scope pattern is required (use '*' for all apps)")
        result = client.update_rbac_user(user_id, app_scopes=scopes)
        if output_format != "text":
            _print_success(args, result)
            return 0
        user = result.get("user") if isinstance(result.get("user"), dict) else {}
        print(
            f"Updated app scopes for {user.get('username', user_id)}: "
            f"{','.join(user.get('appScopes') or scopes)}"
        )
        return 0

    if sub == "disable":
        user_id = _resolve_user_id(client, args.user)
        result = client.disable_rbac_user(user_id)
        if output_format != "text":
            _print_success(args, result)
            return 0
        user = result.get("user") if isinstance(result.get("user"), dict) else {}
        print(f"User disabled: {user.get('username', user_id)} (active sessions and tokens revoked)")
        return 0

    if sub == "enable":
        user_id = _resolve_user_id(client, args.user)
        result = client.enable_rbac_user(user_id)
        if output_format != "text":
            _print_success(args, result)
            return 0
        user = result.get("user") if isinstance(result.get("user"), dict) else {}
        print(f"User enabled: {user.get('username', user_id)}")
        return 0

    raise LumaError(f"unknown user command: {sub}")


def cmd_token(args: argparse.Namespace) -> int:
    endpoint, token, insecure, resolve_ip = _control_context(args, require_token=True)
    client = common.ControlClient(endpoint, token, insecure=insecure, resolve_ip=resolve_ip)
    output_format = _output_format(args)
    sub = args.token_command

    if sub == "list":
        result = client.list_rbac_tokens()
        tokens = [item for item in result.get("tokens") or [] if isinstance(item, dict)]
        if output_format != "text":
            _print_success(args, {"tokens": tokens})
            return 0
        if not tokens:
            print("No API tokens found")
            return 0
        rows = [
            [
                str(item.get("id") or ""),
                str(item.get("name") or ""),
                str(item.get("tokenPrefix") or ""),
                str(item.get("username") or item.get("userId") or ""),
                str(item.get("kind") or "user"),
                str(item.get("role") or ""),
                ",".join(str(s) for s in (item.get("appScopes") or ["*"])),
                str(item.get("status") or ""),
                _local_time(item.get("expiresAt")),
                _local_time(item.get("lastUsedAt")),
            ]
            for item in tokens
        ]
        _print_table(
            ["id", "name", "prefix", "user", "kind", "role", "app scopes", "status", "expires", "last used"],
            rows,
        )
        return 0

    if sub == "create":
        user_id = _resolve_user_id(client, args.user) if args.user else ""
        scopes = _parse_csv(args.scopes) if args.scopes else None
        permissions = _parse_csv(args.permissions) if args.permissions else None
        result = client.create_rbac_token(
            name=args.name,
            user_id=user_id,
            kind=str(args.kind or "user"),
            role=str(args.role or ""),
            app_scopes=scopes,
            permissions=permissions,
            expires_in_days=args.expires_days,
        )
        if output_format != "text":
            _print_success(args, result)
            return 0
        record: Dict[str, Any] = result.get("record") if isinstance(result.get("record"), dict) else {}
        print(f"API token created: {record.get('id', '')} ({record.get('name', args.name)})")
        print(f"  Role:       {record.get('role', '')}")
        print(f"  App scopes: {','.join(record.get('appScopes') or ['*'])}")
        print(f"  Expires:    {_local_time(record.get('expiresAt'))}")
        print()
        print("Token (shown once — save it now):")
        print(f"  {result.get('token', '')}")
        return 0

    if sub == "revoke":
        result = client.revoke_rbac_token(args.id)
        if output_format != "text":
            _print_success(args, result)
            return 0
        print(f"API token revoked: {result.get('id', args.id)}")
        return 0

    raise LumaError(f"unknown token command: {sub}")
