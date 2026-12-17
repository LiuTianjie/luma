"""Feishu application-bot transport with process-local tenant token cache.

Official protocol and SDK schemas:
https://open.feishu.cn/document/server-docs/authentication-management/access-token/tenant_access_token_internal
https://open.feishu.cn/document/server-docs/im-v1/message/create
https://github.com/larksuite/oapi-sdk-python/tree/v2_main/lark_oapi/api/im/v1/model
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from typing import Any, Sequence
import urllib.error
import urllib.parse
import urllib.request

from ..errors import LumaError
from .build_alert_details import detail_rows
from .log_alert_details import detail_rows as log_detail_rows

AUTH_URL = 'https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal'
MESSAGE_URL = 'https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id'
_TOKEN_CACHE: dict[str, tuple[str, float]] = {}
_TOKEN_CACHE_MAX_ENTRIES = 128
_TOKEN_LOCK = threading.Lock()
_CGNAT_NET = ipaddress.ip_network('100.64.0.0/10')
_NAT64_WELL_KNOWN = ipaddress.ip_network('64:ff9b::/96')
_NAT64_LOCAL = ipaddress.ip_network('64:ff9b:1::/48')
_DISALLOWED_HOST_SUFFIXES = ('.localhost', '.local', '.internal')
_NUMERIC_LABEL_RE = re.compile(r'^(?:0[xX][0-9a-fA-F]+|[0-9]+)$')


class WebhookError(LumaError):
    """Only fixed, credential-free diagnostic messages are accepted here."""
    def __init__(self, category: str, *, retryable: bool = True):
        messages = {
            'invalid_url': 'Webhook URL is invalid or targets a disallowed address',
            'rate_limited': 'Webhook endpoint rate limit reached; delivery will retry with backoff',
            'unavailable': 'Webhook transport unavailable or timed out',
            'rejected': 'Webhook endpoint rejected the notification; verify endpoint URL and signature handling',
        }
        self.category, self.retryable = category, retryable
        super().__init__(messages[category])


def _allow_private_webhooks() -> bool:
    return os.environ.get('LUMA_ALLOW_PRIVATE_WEBHOOKS') == '1'


def _is_disallowed_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None and _is_disallowed_ip(addr.ipv4_mapped):
            return True
        if addr.sixtofour is not None and _is_disallowed_ip(addr.sixtofour):
            return True
        if addr.teredo is not None:
            server, client = addr.teredo
            if _is_disallowed_ip(server) or _is_disallowed_ip(client):
                return True
        if addr in _NAT64_WELL_KNOWN or addr in _NAT64_LOCAL:
            return True
    if not addr.is_global:
        return True
    if (addr.is_loopback or addr.is_private or addr.is_link_local
            or addr.is_multicast or addr.is_reserved or addr.is_unspecified):
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return True
    return False


def _is_noncanonical_ip_host(host_lower: str) -> bool:
    """Return True for integer, octal, hex, or shorthand IPv4 hostnames."""
    if not host_lower or ':' in host_lower:
        return False
    try:
        ipaddress.IPv4Address(host_lower)
        return False
    except ValueError:
        pass
    try:
        socket.inet_aton(host_lower)
        return True
    except OSError:
        pass
    labels = [lbl for lbl in host_lower.split('.') if lbl]
    if labels and all(_NUMERIC_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return True
    return False


def validate_webhook_url(url: str) -> str:
    if not isinstance(url, str):
        raise LumaError('Webhook URL must be a valid https:// URL')
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 2048 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise LumaError('Webhook URL must be a valid https:// URL without whitespace')
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme != 'https' or not parsed.netloc or not parsed.hostname:
        raise LumaError('Webhook URL must use https:// with a valid host')
    if parsed.username is not None or parsed.password is not None:
        raise LumaError('Webhook URL must not include embedded credentials')
    if parsed.fragment:
        raise LumaError('Webhook URL must not include a fragment')
    try:
        port = parsed.port
    except ValueError as exc:
        raise LumaError('Webhook URL has an invalid port') from exc
    if port is not None and not 1 <= port <= 65535:
        raise LumaError('Webhook URL port must be between 1 and 65535')
    host_lower = parsed.hostname.lower().rstrip('.')
    if not host_lower or '%' in host_lower:
        raise LumaError('Webhook URL must use https:// with a valid host')
    if _is_noncanonical_ip_host(host_lower):
        raise LumaError('Webhook URL cannot use non-canonical numeric or shorthand IP hostnames')
    if not _allow_private_webhooks():
        if host_lower in {'localhost', 'localhost.localdomain'} or any(host_lower.endswith(s) for s in _DISALLOWED_HOST_SUFFIXES):
            raise LumaError('Webhook URL cannot target loopback or internal hostnames')
        try:
            addr = ipaddress.ip_address(host_lower)
        except ValueError:
            addr = None
        if addr is not None and _is_disallowed_ip(addr):
            raise LumaError('Webhook URL cannot target loopback, private, link-local, or CGNAT addresses')
    return cleaned


def validate_webhook_secret(secret: str | None) -> str:
    if secret is None or secret == '':
        return ''
    if not isinstance(secret, str) or len(secret) > 512 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in secret):
        raise LumaError('Webhook Secret must be at most 512 characters and contain no whitespace')
    return secret


def _resolve_and_check_webhook_ips(hostname: str, port: int) -> list[str]:
    clean_host = hostname.strip().rstrip('.')
    if not clean_host or '%' in clean_host or _is_noncanonical_ip_host(clean_host.lower()):
        raise WebhookError('invalid_url', retryable=False)
    allow_private = _allow_private_webhooks()
    try:
        literal = ipaddress.ip_address(clean_host)
    except ValueError:
        literal = None
    if literal is not None:
        if not allow_private and _is_disallowed_ip(literal):
            raise WebhookError('invalid_url', retryable=False)
        return [str(literal)]
    try:
        infos = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except OSError:
        # Fail closed on DNS failure so we never fall through to an unvalidated connection.
        raise WebhookError('unavailable') from None
    resolved_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        raw_ip = str(info[4][0]).split('%', 1)[0]
        try:
            resolved = ipaddress.ip_address(raw_ip)
        except ValueError:
            raise WebhookError('invalid_url', retryable=False) from None
        if not allow_private and _is_disallowed_ip(resolved):
            raise WebhookError('invalid_url', retryable=False)
        ip_text = str(resolved)
        if ip_text not in seen:
            seen.add(ip_text)
            resolved_ips.append(ip_text)
    if not resolved_ips:
        raise WebhookError('unavailable')
    return resolved_ips


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Open TCP directly to pre-validated IP(s) while verifying TLS against ``server_hostname``."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        pinned_ips: Sequence[str],
        server_hostname: str,
        **kwargs: Any,
    ) -> None:
        super().__init__(host, port=port, **kwargs)
        self._pinned_ips = tuple(pinned_ips)
        self._server_hostname = server_hostname

    def connect(self) -> None:
        last_error: OSError | None = None
        for ip in self._pinned_ips:
            parsed_ip = ipaddress.ip_address(ip)
            family = socket.AF_INET6 if parsed_ip.version == 6 else socket.AF_INET
            target = (ip, self.port, 0, 0) if family == socket.AF_INET6 else (ip, self.port)
            sock: socket.socket | None = None
            try:
                sock = socket.socket(family, socket.SOCK_STREAM)
                if self.timeout is not None:
                    sock.settimeout(self.timeout)
                if self.source_address:
                    sock.bind(self.source_address)
                sock.connect(target)
                self.sock = self._context.wrap_socket(sock, server_hostname=self._server_hostname)
                return
            except OSError as exc:
                last_error = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        if last_error is not None:
            raise last_error
        raise OSError('no validated webhook IP addresses available')


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(
        self,
        *,
        pinned_ips: Sequence[str],
        server_hostname: str,
        context: ssl.SSLContext | None = None,
    ) -> None:
        super().__init__(context=context or ssl.create_default_context())
        self._pinned_ips = tuple(pinned_ips)
        self._server_hostname = server_hostname

    def https_open(self, req: urllib.request.Request):
        parsed_req = urllib.parse.urlsplit(req.full_url)
        req_host = (parsed_req.hostname or '').lower().rstrip('.')
        if parsed_req.scheme != 'https' or req_host != self._server_hostname.lower().rstrip('.'):
            raise WebhookError('invalid_url', retryable=False)

        def factory(host: str, **kwargs: Any) -> _PinnedHTTPSConnection:
            return _PinnedHTTPSConnection(
                host,
                pinned_ips=self._pinned_ips,
                server_hostname=self._server_hostname,
                **kwargs,
            )

        return self.do_open(factory, req, context=self._context)


class FeishuError(LumaError):
    """Only fixed, credential-free diagnostic messages are accepted here."""
    def __init__(self, category: str, *, retryable: bool = True):
        messages = {
            'invalid_credentials': 'Feishu App ID or App Secret was rejected; verify application credentials',
            'no_permission': 'Feishu application lacks message permission; enable and publish im:message:send_as_bot',
            'bot_not_in_chat': 'Feishu bot cannot access this chat; add the application bot to the target group and verify Chat ID',
            'invalid_token': 'Feishu tenant access token was rejected; a fresh token will be requested',
            'rate_limited': 'Feishu rate limit reached; delivery will retry with backoff',
            'unavailable': 'Feishu transport unavailable or timed out',
            'invalid_response': 'Feishu returned an invalid response',
            'rejected': 'Feishu rejected the message; verify bot capability, application release and group permissions',
        }
        self.category, self.retryable = category, retryable
        super().__init__(messages[category])


def validate_credentials(app_id: str, app_secret: str, chat_id: str) -> None:
    if not isinstance(app_id,str) or not re.fullmatch(r'cli_[A-Za-z0-9_-]{4,128}',app_id):
        raise LumaError('App ID must be a Feishu application ID starting with cli_')
    if not isinstance(chat_id,str) or not re.fullmatch(r'oc_[A-Za-z0-9_-]{4,128}',chat_id):
        raise LumaError('Chat ID must be a Feishu group ID starting with oc_')
    if not isinstance(app_secret,str) or not 1<=len(app_secret)<=512 or any(c.isspace() for c in app_secret):
        raise LumaError('App Secret is required and must not contain whitespace')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _classify(data: dict, *, auth: bool) -> FeishuError:
    code = data.get('code')
    # Inspect provider messages only for classification; never persist or echo their content.
    message = str(data.get('msg') or '').lower()
    if code in (99991400,99991403,99991429) or 'rate limit' in message or 'too many' in message:
        return FeishuError('rate_limited')
    if code in (99991663,99991664,99991668) or ('token' in message and any(x in message for x in ('invalid','expired'))):
        return FeishuError('invalid_token')
    if 'permission' in message or 'scope' in message or code == 99991672:
        return FeishuError('no_permission',retryable=False)
    if ('bot' in message and ('not in' in message or 'outside' in message)) or 'chat not found' in message or 'chat_id is invalid' in message:
        return FeishuError('bot_not_in_chat',retryable=False)
    if auth:
        return FeishuError('invalid_credentials',retryable=False)
    return FeishuError('rejected',retryable=False)


def _post(url: str, data: dict, *, token: str = '', deadline: float) -> dict:
    if url not in (AUTH_URL,MESSAGE_URL):
        raise FeishuError('rejected',retryable=False)
    remaining = deadline-time.monotonic()
    if remaining<=0:
        raise FeishuError('unavailable')
    headers = {'Content-Type':'application/json; charset=utf-8'}
    if token: headers['Authorization'] = 'Bearer '+token
    request = urllib.request.Request(url,data=json.dumps(data,ensure_ascii=False).encode(),headers=headers,method='POST')
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}),_NoRedirect()).open(request,timeout=min(8,remaining)) as response:
            raw=response.read(65537)
        if len(raw)>65536: raise FeishuError('invalid_response')
        result=json.loads(raw)
        if not isinstance(result,dict): raise FeishuError('invalid_response')
        if result.get('code') != 0: raise _classify(result,auth=url==AUTH_URL)
        return result
    except urllib.error.HTTPError as exc:
        # Feishu returns API business codes on non-2xx responses too. Preserve
        # classification (especially expired tokens) without retaining raw text.
        business = None
        try:
            raw = exc.read(65537)
            if len(raw) <= 65536:
                candidate = json.loads(raw)
                if isinstance(candidate, dict) and isinstance(candidate.get('code'), int) and not isinstance(candidate['code'], bool) and candidate['code'] != 0:
                    business = candidate
        except (OSError, ValueError, TypeError):
            pass
        finally:
            exc.close()
        if business is not None:
            raise _classify(business, auth=url==AUTH_URL) from None
        if exc.code==429: raise FeishuError('rate_limited') from None
        if exc.code==401: raise FeishuError('invalid_credentials' if url==AUTH_URL else 'invalid_token',retryable=url!=AUTH_URL) from None
        if exc.code==403: raise FeishuError('no_permission',retryable=False) from None
        if exc.code>=500: raise FeishuError('unavailable') from None
        raise FeishuError('rejected',retryable=False) from None
    except (urllib.error.URLError,TimeoutError,OSError):
        raise FeishuError('unavailable') from None
    except (ValueError,TypeError):
        raise FeishuError('invalid_response') from None


def _cache_key(app_id: str,app_secret: str) -> str:
    return hashlib.sha256((app_id+'\0'+app_secret).encode()).hexdigest()


def _prune_token_cache(now: float) -> None:
    expired = [cache_key for cache_key, (_, expires_at) in _TOKEN_CACHE.items() if expires_at <= now]
    for cache_key in expired:
        _TOKEN_CACHE.pop(cache_key, None)
    while len(_TOKEN_CACHE) >= _TOKEN_CACHE_MAX_ENTRIES:
        _TOKEN_CACHE.pop(min(_TOKEN_CACHE, key=lambda k: _TOKEN_CACHE[k][1]))


def _tenant_token(app_id: str,app_secret: str,*,deadline: float) -> str:
    key=_cache_key(app_id,app_secret)
    with _TOKEN_LOCK:
        now=time.monotonic()
        cached=_TOKEN_CACHE.get(key)
        if cached and cached[1]>now: return cached[0]
        if cached:
            _TOKEN_CACHE.pop(key, None)
        result=_post(AUTH_URL,{'app_id':app_id,'app_secret':app_secret},deadline=deadline)
        token,expire=result.get('tenant_access_token'),result.get('expire')
        if not isinstance(token,str) or not token or len(token)>4096 or any(c.isspace() for c in token) or not isinstance(expire,(int,float)) or isinstance(expire,bool) or not 0<expire<=86400:
            raise FeishuError('invalid_response')
        # Refresh early; use monotonic time so wall-clock adjustments cannot extend credentials.
        ttl=max(0,expire-min(600,expire*0.1))
        now=time.monotonic()
        _prune_token_cache(now)
        _TOKEN_CACHE[key]=(token,now+ttl)
        return token


CARD_FORMAT = 'feishu-card/v1'
_KIND_HEADER = {
    'firing': ('告警触发', 'red'),
    'resolved': ('告警恢复', 'green'),
    'reminder': ('告警持续', 'orange'),
    'test': ('通知测试', 'blue'),
}
# Red is reserved for critical rules; warning rules stay visibly lower priority.
_WARNING_HEADER = {'firing': 'orange', 'reminder': 'yellow'}
SEVERITY_LABELS = {'critical': '严重', 'warning': '警告'}


def severity_label(severity: str) -> str:
    return SEVERITY_LABELS.get(severity, severity)


def _plain(value: object, limit: int = 200) -> str:
    text = ' '.join(str(value or '').split())
    return text[:limit] if text else '—'


def feishu_alert_card(
    *,
    kind: str,
    title: str,
    cluster: str = '',
    target: str = '',
    severity: str = '',
    value: str = '',
    threshold: str = '',
    incident_id: object = '',
    build_details: dict | None = None,
    log_details: dict | None = None,
    task_details: dict | None = None,
) -> dict[str, object]:
    """Interactive card so firing and recovery are visually distinct in Feishu."""
    label, template = _KIND_HEADER.get(kind, ('告警通知', 'grey'))
    if severity == 'warning':
        template = _WARNING_HEADER.get(kind, template)
    severity = severity_label(severity)
    heading = f"{label} · {title}".strip(' ·') if title else label
    if kind == 'test':
        elements: list[dict[str, object]] = [{
            'tag': 'div',
            'text': {'tag': 'lark_md', 'content': _plain(title or '飞书告警渠道连接验证')},
        }]
    else:
        fields = [{
            'is_short': True,
            'text': {'tag': 'lark_md', 'content': f"**{name}**\n{_plain(item, 80)}"},
        } for name, item in (('对象', target), ('级别', severity), ('当前值', value), ('阈值', threshold))]
        elements = [{'tag': 'div', 'fields': fields}]
        if build_details:
            elements = [{'tag': 'div', 'fields': [{
                'is_short': True,
                'text': {'tag': 'plain_text', 'content': f'{name}\n{_plain(item, 200)}'},
            } for name,item in (('告警对象',target),('级别',severity),('状态',value))]}]
            if kind == 'reminder':
                elements.append({'tag':'div','text':{'tag':'plain_text','content':'同一告警的持续提醒；下方时间为构建失败时间，不代表刚发生了一次新失败。'}})
            elif kind == 'resolved':
                elements.append({'tag':'div','text':{'tag':'plain_text','content':'后续构建已成功。以下为本次告警关联的失败构建，供追溯。'}})
            elements.extend({'tag':'div','text':{'tag':'plain_text','content':f'{name}\n{item}'}} for name,item in detail_rows(build_details))
            if build_details.get('url'):
                elements.append({'tag':'action','actions':[{'tag':'button','text':{'tag':'plain_text','content':'查看构建详情与日志'},'type':'primary','url':build_details['url']}]})
            else:
                elements.append({'tag':'div','text':{'tag':'plain_text','content':f"查看日志：luma build logs {build_details['buildId']}"}})
        if log_details:
            note = '统计窗口内错误已降至阈值以内；以下保留最近异常窗口，业务任务是否补偿需另行确认。' if kind == 'resolved' else '同一事件的持续提醒；样例来自下方统计窗口。' if kind == 'reminder' else '按匹配日志行计数；样例可能截断，不等于独立业务失败次数。'
            if log_details.get('countUnit') == 'attempts' and kind == 'firing':
                note = '业务失败或执行失败均计为失败；同一次执行仅计一次，后续成功重试不抹去历史失败。'
            elements.append({'tag':'div','text':{'tag':'plain_text','content':note}})
            elements.extend({'tag':'div','text':{'tag':'plain_text','content':f'{name}\n{item}'}} for name,item in log_detail_rows(log_details))
            if log_details.get('incidentUrl'):
                elements.append({'tag':'action','actions':[{'tag':'button','text':{'tag':'plain_text','content':'查看异常详情与日志'},'type':'primary','url':log_details['incidentUrl']}]})
        if task_details:
            if task_details.get('service'):
                elements.append({'tag':'div','text':{'tag':'plain_text','content':'OTel 服务：' + _plain(task_details['service'], 160)}})
            if task_details.get('taskName'):
                elements.append({'tag':'div','text':{'tag':'plain_text','content':f'周期任务：{_plain(task_details["taskName"], 256)}\n统计窗口：{_plain(task_details.get("windowSeconds"))} 秒'}})
            note = ('指标条件已恢复到阈值以内；不代表历史失败任务已补偿成功。' if kind == 'resolved' else _plain(task_details.get('description'), 300))
            elements.append({'tag':'div','text':{'tag':'plain_text','content':note}})
        subtitle_parts = [p for p in (f"集群 `{_plain(cluster, 80)}`" if cluster else '', f"事件 #{incident_id}" if incident_id not in ('', None) else '') if p]
        if subtitle_parts:
            elements.append({'tag': 'div', 'text': {'tag': 'lark_md', 'content': ' · '.join(subtitle_parts)}})
    elements.append({'tag': 'note', 'elements': [{'tag': 'plain_text', 'content': 'Dashboard → 可观测 → 告警中心'}]})
    return {
        'config': {'wide_screen_mode': True},
        'header': {
            'template': template,
            'title': {'tag': 'plain_text', 'content': _plain(heading, 80)},
        },
        'elements': elements,
    }


def alert_outbox_text(
    *,
    kind: str,
    fallback: str,
    card: dict[str, object],
    event: dict[str, object] | None = None,
) -> str:
    body: dict[str, object] = {'format': CARD_FORMAT, 'kind': kind, 'fallback': fallback[:4000], 'card': card}
    if event is not None:
        body['event'] = event
    return json.dumps(body, ensure_ascii=False)


def webhook_body_bytes(text: str, delivery_uuid: str) -> tuple[bytes, str]:
    raw = str(text or '')
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        kind = str(parsed.get('kind') or 'alert')
        message = str(parsed.get('fallback') or raw[:4000])[:4000]
        alert = parsed.get('event') if isinstance(parsed.get('event'), dict) else {}
    else:
        kind = 'alert'
        message = raw[:4000]
        alert = {}
    envelope = {
        'schema': 'luma.alert.webhook.v1',
        'deliveryId': delivery_uuid,
        'kind': kind,
        'message': message,
        'alert': alert,
    }
    return json.dumps(envelope, ensure_ascii=False, separators=(',', ':')).encode('utf-8'), kind


def webhook_signature(secret: str, body: bytes) -> str:
    return 'sha256=' + hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()


def send_webhook(webhook_url: str, webhook_secret: str, text: str, delivery_uuid: str) -> None:
    """Deliver an alert event to an HTTPS webhook endpoint with optional HMAC-SHA256 signature."""
    try:
        url = validate_webhook_url(webhook_url)
        secret = validate_webhook_secret(webhook_secret)
    except LumaError:
        raise WebhookError('invalid_url', retryable=False) from None
    parsed = urllib.parse.urlsplit(url)
    hostname = parsed.hostname or ''
    pinned_ips = _resolve_and_check_webhook_ips(hostname, parsed.port or 443)
    body_bytes, kind = webhook_body_bytes(text, delivery_uuid)
    headers = {
        'Content-Type': 'application/json; charset=utf-8',
        'User-Agent': 'Luma-Alerting/1.0',
        'X-Luma-Delivery': delivery_uuid,
        'X-Luma-Event': f'alert.{kind}',
    }
    if secret:
        headers['X-Luma-Signature-256'] = webhook_signature(secret, body_bytes)
    request = urllib.request.Request(url, data=body_bytes, headers=headers, method='POST')
    handler = _PinnedHTTPSHandler(pinned_ips=pinned_ips, server_hostname=hostname)
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(), handler).open(request, timeout=8) as response:
            response.read(65536)
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        if exc.code == 429:
            raise WebhookError('rate_limited') from None
        if exc.code >= 500:
            raise WebhookError('unavailable') from None
        raise WebhookError('rejected', retryable=False) from None
    except WebhookError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        raise WebhookError('unavailable') from None


def _message_body(chat_id: str, text: str, delivery_uuid: str) -> dict[str, str]:
    raw = str(text or '')
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = None
    if isinstance(payload, dict) and payload.get('format') == CARD_FORMAT and isinstance(payload.get('card'), dict):
        content = json.dumps(payload['card'], ensure_ascii=False)[:30000]
        return {'receive_id': chat_id, 'msg_type': 'interactive', 'content': content, 'uuid': delivery_uuid}
    return {'receive_id': chat_id, 'msg_type': 'text', 'content': json.dumps({'text': raw[:16000]}, ensure_ascii=False), 'uuid': delivery_uuid}


def send_feishu(app_id: str, app_secret: str, chat_id: str, text: str, delivery_uuid: str) -> None:
    """Send to one configured group. Stable uuid is retained across outbox retries."""
    validate_credentials(app_id,app_secret,chat_id)
    deadline=time.monotonic()+16
    body=_message_body(chat_id,text,delivery_uuid)
    token=_tenant_token(app_id,app_secret,deadline=deadline)
    try:
        _post(MESSAGE_URL,body,token=token,deadline=deadline)
    except FeishuError as exc:
        if exc.category!='invalid_token': raise
        key=_cache_key(app_id,app_secret)
        with _TOKEN_LOCK:
            cached=_TOKEN_CACHE.get(key)
            if cached and cached[0]==token: _TOKEN_CACHE.pop(key,None)
        # Reacquire once immediately if the existing cache was revoked/expired.
        token=_tenant_token(app_id,app_secret,deadline=deadline)
        _post(MESSAGE_URL,body,token=token,deadline=deadline)
