"""Luma CLI: secret, registry, git-provider, cdn and passkey commands."""
from __future__ import annotations

import argparse
import getpass
import sys
import time
from typing import Any
from ..envfile import parse_env_file
from ..errors import LumaError
from . import common
from .common import _configured_label, _control_context, _output_format, _print_success, _print_table


def cmd_secret(args: argparse.Namespace) -> int:
    if args.secret_command in {"list", "set", "import", "remove"}:
        endpoint, token, insecure, resolve_ip = _control_context(args, require_token=True)
        client = common.ControlClient(endpoint, token, insecure=insecure, resolve_ip=resolve_ip)
    if args.secret_command == "list":
        result = client.list_secrets()
        keys = result.get("secrets") if isinstance(result.get("secrets"), list) else []
        if _output_format(args) != "text":
            _print_success(args, {"secrets": keys})
            return 0
        if not keys:
            print("No deployment secrets configured")
            return 0
        for key in keys:
            print(str(key))
        return 0
    if args.secret_command == "set":
        if args.value is not None and args.value_stdin:
            raise LumaError("--value and --value-stdin cannot be used together")
        if args.value_stdin:
            value = sys.stdin.read()
            if value.endswith("\n"):
                value = value[:-1]
        else:
            value = args.value
        if value is None:
            value = getpass.getpass(f"{args.name}: ")
        if args.scope:
            result = client.set_secret(name=args.name, value=value, scope=str(args.scope))
        else:
            result = client.set_secret(name=args.name, value=value)
        scope = result.get("scope")
        label = f"{scope}/{result.get('name', args.name)}" if scope else result.get("name", args.name)
        print(f"Secret saved: {label}")
        return 0
    if args.secret_command == "import":
        values = parse_env_file(args.secrets_file)
        if not values:
            print(f"No secrets found in {args.secrets_file}")
            return 0
        for key, value in sorted(values.items()):
            client.set_secret(name=key, value=value, scope=str(args.scope))
        print(f"Secrets imported: {len(values)} into scope {args.scope}")
        return 0
    if args.secret_command == "remove":
        result = client.remove_secret(name=args.name, scope=str(args.scope or ""))
        scope = result.get("scope") or args.scope
        print(f"Secret removed: {scope + '/' if scope else ''}{result.get('name', args.name)}")
        return 0
    raise LumaError(f"unknown secret command: {args.secret_command}")


def cmd_registry(args: argparse.Namespace) -> int:
    if args.registry_command in {"list", "login", "remove"}:
        endpoint, token, insecure, resolve_ip = _control_context(args, require_token=True)
        client = common.ControlClient(endpoint, token, insecure=insecure, resolve_ip=resolve_ip)
    if args.registry_command == "list":
        result = client.list_registries()
        items = result.get("registries") if isinstance(result.get("registries"), list) else []
        if _output_format(args) != "text":
            _print_success(args, {"registries": items})
            return 0
        if not items:
            print("No registry credentials configured")
            return 0
        for item in items:
            host = str(item.get("host") or item.get("serverAddress") or "")
            username = str(item.get("username") or "")
            print(f"{host}\t{username}")
        return 0
    if args.registry_command == "login":
        if args.password_stdin:
            password = sys.stdin.read().strip()
        else:
            password = getpass.getpass(f"{args.host} password/token: ")
        result = client.set_registry(host=args.host, username=args.username, password=password)
        print(f"Registry credential saved: {result.get('host', args.host)}")
        return 0
    if args.registry_command == "remove":
        result = client.remove_registry(host=args.host)
        status = "removed" if result.get("removed") else "not configured"
        print(f"Registry credential {status}: {result.get('host', args.host)}")
        return 0
    raise LumaError(f"unknown registry command: {args.registry_command}")


def _format_epoch(value: Any) -> str:
    try:
        stamp = int(value or 0)
    except (TypeError, ValueError):
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp)) if stamp else ""


def _cdn_audit(args: argparse.Namespace, client: Any, text: bool) -> int:
    from ..cdn_check import audit_domain

    domain = str(args.domain).strip().rstrip(".").lower()
    domains = client.cdn_status().get("domains") or []
    record = next((item for item in domains if isinstance(item, dict) and item.get("domain") == domain), None)
    rows = audit_domain(
        domain,
        purge=(record or {}).get("purge"),
        cache=(record or {}).get("cache") or [],
        extra=list(args.extra_paths or []),
    )
    dangerous = any(row["verdict"] == "danger" for row in rows)
    if not text:
        _print_success(args, {"domain": domain, "managed": record is not None, "results": rows})
        return 1 if dangerous else 0
    if record is None:
        print(f"{domain} is not a Luma ESA domain yet; auditing it as served today")
    _print_table(
        ["verdict", "path", "status", "cache-control", "cookie", "edge cache", "note"],
        [
            [
                str(row["verdict"]).upper(),
                str(row["path"]),
                str(row.get("status") or ""),
                str(row.get("cacheControl") or "-"),
                "yes" if row.get("setCookie") else "",
                str(row.get("cache") or ""),
                str(row.get("reason") or ""),
            ]
            for row in rows
        ],
    )
    if dangerous:
        print("DANGER rows can show one visitor's data to another: fix them before enabling the CDN")
    return 1 if dangerous else 0


def cmd_cdn(args: argparse.Namespace) -> int:
    endpoint, token, insecure, resolve_ip = _control_context(args, require_token=True)
    client = common.ControlClient(endpoint, token, insecure=insecure, resolve_ip=resolve_ip)
    text = _output_format(args) == "text"
    if args.cdn_command == "check" and args.domain:
        return _cdn_audit(args, client, text)
    if args.cdn_command == "check":
        result = client.cdn_check()
        if not text:
            _print_success(args, result)
            return 0 if result.get("ready") else 1
        for item in result.get("checks") or []:
            print(f"{'ok  ' if item.get('ok') else 'FAIL'} {item.get('name')}: {item.get('detail')}")
        print("ESA ready" if result.get("ready") else "ESA not ready: fix the FAIL items above")
        return 0 if result.get("ready") else 1
    if args.cdn_command == "status":
        result = client.cdn_status()
        domains = result.get("domains") if isinstance(result.get("domains"), list) else []
        if not text:
            _print_success(args, {"domains": domains})
            return 0
        if not domains:
            print("No ESA records. Add `cdn: esa` to a service manifest and deploy it.")
            return 0
        rows = []
        for item in domains:
            purge = item.get("lastPurge") if isinstance(item.get("lastPurge"), dict) else {}
            rows.append([
                str(item.get("domain") or ""),
                str(item.get("service") or ""),
                str(item.get("scope") or ""),
                str(item.get("cname") or ""),
                _format_epoch(purge.get("at")),
                str(item.get("lastError") or ""),
            ])
        _print_table(["domain", "service", "scope", "cname", "last refresh", "error"], rows)
        return 0
    if args.cdn_command == "purge":
        result = client.cdn_purge(args.domain, list(args.paths or []))
        if not text:
            _print_success(args, result)
            return 0
        print(f"Refresh submitted for {args.domain}: {result.get('paths')} (task {', '.join(result.get('taskIds') or []) or 'n/a'})")
        return 0
    if args.cdn_command == "remove":
        result = client.cdn_remove(args.domain)
        if not text:
            _print_success(args, result)
            return 0
        print(str(result.get("message") or f"ESA record {args.domain} removed"))
        return 0
    raise LumaError(f"unknown cdn command: {args.cdn_command}")


def cmd_git_provider(args: argparse.Namespace) -> int:
    endpoint, token, insecure, resolve_ip = _control_context(args, require_token=True)
    client = common.ControlClient(endpoint, token, insecure=insecure, resolve_ip=resolve_ip)
    output_format = _output_format(args)
    if args.git_provider_command == "list":
        result = client.list_git_providers()
        items = result.get("providers") if isinstance(result.get("providers"), list) else []
        if output_format != "text":
            _print_success(args, {"providers": items})
            return 0
        if not items:
            print("No Git provider credentials configured")
            return 0
        rows = [
            [
                str(item.get("id") or ""),
                str(item.get("type") or ""),
                str(item.get("account") or ""),
                str(item.get("username") or ""),
                _configured_label(bool(item.get("configured"))),
            ]
            for item in items
            if isinstance(item, dict)
        ]
        _print_table(["id", "type", "account", "username", "configured"], rows)
        return 0
    if args.git_provider_command == "set":
        if args.provider_token and args.token_stdin:
            raise LumaError("--git-token and --token-stdin cannot be used together")
        provider_token = sys.stdin.read().strip() if args.token_stdin else args.provider_token
        if not provider_token:
            provider_token = getpass.getpass(f"{args.type}:{args.account} token: ")
        result = client.set_git_provider(
            provider_type=args.type,
            account=args.account,
            token=provider_token,
            base_url=args.base_url,
            clone_base_url=args.clone_base_url,
            username=args.username,
        )
        print(f"Git provider saved: {result.get('id')}")
        return 0
    if args.git_provider_command == "remove":
        result = client.remove_git_provider(provider_id=args.id)
        status = "removed" if result.get("removed") else "not configured"
        print(f"Git provider {status}: {result.get('id', args.id)}")
        return 0
    if args.git_provider_command == "repos":
        result = client.list_git_provider_repositories(provider_id=args.id)
        items = result.get("repositories") if isinstance(result.get("repositories"), list) else []
        if output_format != "text":
            _print_success(args, {"repositories": items})
            return 0
        for item in items:
            if not isinstance(item, dict):
                continue
            private = "private" if item.get("private") else "public"
            print(f"{item.get('fullName')}\t{item.get('defaultBranch') or ''}\t{private}")
        return 0
    if args.git_provider_command == "refs":
        result = client.list_git_provider_refs(provider_id=args.id, repository=args.repository)
        items = result.get("refs") if isinstance(result.get("refs"), list) else []
        if output_format != "text":
            _print_success(args, {"refs": items})
            return 0
        for item in items:
            if isinstance(item, dict):
                print(f"{item.get('name')}\t{item.get('type')}")
        return 0
    raise LumaError(f"unknown git-provider command: {args.git_provider_command}")


def _local_time(value: Any) -> str:
    if not value:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(value)))


def cmd_passkey(args: argparse.Namespace) -> int:
    endpoint, token, insecure, resolve_ip = _control_context(args, require_token=True)
    client = common.ControlClient(endpoint, token, insecure=insecure, resolve_ip=resolve_ip)
    output_format = _output_format(args)
    if args.passkey_command == "enroll":
        result = client.create_passkey_enrollment(name=str(args.name or ""))
        if output_format != "text":
            _print_success(args, result)
            return 0
        print("Open this link in the browser that should hold the passkey:")
        print(f"  {result.get('url')}")
        print(f"The link works once and expires at {_local_time(result.get('expiresAt'))}. Treat it like a password.")
        return 0
    if args.passkey_command == "list":
        result = client.list_passkeys()
        items = [item for item in result.get("passkeys") or [] if isinstance(item, dict)]
        if output_format != "text":
            _print_success(args, {"passkeys": items})
            return 0
        if not items:
            print("No passkeys registered. Add one with: luma passkey enroll")
            return 0
        rows = [
            [str(item.get("id") or ""), str(item.get("name") or ""), _local_time(item.get("createdAt")), _local_time(item.get("lastUsedAt"))]
            for item in items
        ]
        _print_table(["id", "name", "created", "last used"], rows)
        return 0
    if args.passkey_command == "remove":
        result = client.remove_passkey(args.id)
        print(f"Passkey removed: {result.get('removed', args.id)} (ended {result.get('signedOutSessions', 0)} browser sessions)")
        return 0
    if args.passkey_command == "require":
        result = client.set_require_passkey(args.mode == "on")
        if result.get("requirePasskey"):
            print(f"Dashboard sign-in now requires a passkey; ended {result.get('signedOutSessions', 0)} token sessions.")
            print("The management token still works for the CLI and CI. Undo with: luma passkey require off")
        else:
            print("Dashboard sign-in accepts a passkey or the management token.")
        return 0
    if args.passkey_command == "sessions":
        result = client.list_browser_sessions()
        items = [item for item in result.get("sessions") or [] if isinstance(item, dict)]
        if output_format != "text":
            _print_success(args, {"sessions": items})
            return 0
        if not items:
            print("No active browser sessions")
            return 0
        rows = [
            [
                str(item.get("id") or ""),
                str(item.get("passkeyName") or item.get("method") or ""),
                _local_time(item.get("createdAt")),
                _local_time(item.get("lastSeenAt")),
                _local_time(item.get("expiresAt")),
            ]
            for item in items
        ]
        _print_table(["id", "signed in with", "created", "last seen", "expires"], rows)
        return 0
    if args.passkey_command == "sign-out":
        result = client.revoke_browser_sessions(session_id=str(args.session or ""))
        print(f"Ended {result.get('revoked', 0)} browser sessions")
        return 0
    raise LumaError(f"unknown passkey command: {args.passkey_command}")
