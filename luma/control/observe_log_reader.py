"""Adapter for the versioned, loopback-only Observe historical reader."""
from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request

from ..errors import LumaError
from ..log_query_contract import MAX_RESPONSE
from .logs import LogUnavailable
from .observe_endpoints import DEFAULT_LOG_ALERTS_URL, log_alerts_url

_DEFAULT_READER_URL = DEFAULT_LOG_ALERTS_URL + '/v1/logs/'
READER_URL = _DEFAULT_READER_URL
SLOTS = threading.BoundedSemaphore(4)


def _reader_base_url() -> str:
    if READER_URL != _DEFAULT_READER_URL:
        return READER_URL
    return log_alerts_url() + '/v1/logs/'


def _read(path, body, maximum, content_type):
    req = urllib.request.Request(_reader_base_url() + path, data=json.dumps(body).encode(),
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=9) as response:
            if response.headers.get_content_type() != content_type:
                raise LogUnavailable('Incompatible Observe log reader response; check the log-alerts addon image')
            data = response.read(maximum + 1)
        if len(data) > maximum:
            raise LumaError('Observe log response too large; reduce the limit or narrow filters')
        return data
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 405, 501):
            raise LogUnavailable('Upgrade the Observe log-alerts image: log search v1 is not installed') from exc
        if exc.code == 400:
            raise LumaError('Observe rejected the log conditions; check the available modes and query bounds') from exc
        if exc.code == 413:
            raise LumaError('Log response exceeds 8 MiB; reduce the limit or narrow filters') from exc
        if exc.code == 429:
            raise LogUnavailable('Historical log searches are busy; retry shortly') from exc
        raise LogUnavailable('Observe log reader or VictoriaLogs unavailable; check Observe and the query window') from exc
    except (OSError, TimeoutError) as exc:
        raise LogUnavailable('Historical log query unavailable or timed out; check or upgrade the Observe log-alerts image') from exc


def modes():
    try:
        result = json.loads(_read('modes', {}, 32768, 'application/json'))
        items = result['modes']
        if (result['version'] != 1 or not isinstance(items, list) or not items or len(items) > 128 or
                not all(isinstance(r, dict) and all(isinstance(r.get(k), str) for k in ('id', 'label', 'zh')) for r in items)):
            raise ValueError()
        return result
    except (ValueError, TypeError, KeyError) as exc:
        raise LogUnavailable('Invalid Observe log mode catalog') from exc


def rows(scope, definition, limit, offset):
    if not SLOTS.acquire(blocking=False):
        raise LogUnavailable('Historical log queries are busy; retry shortly')
    try:
        data = _read('query', {'scope': scope, 'definition': definition, 'limit': limit, 'offset': offset},
                     MAX_RESPONSE, 'application/x-ndjson')
        result = []
        for line in io.BytesIO(data):
            if not line.strip():
                continue
            row = json.loads(line)
            if len(result) > limit or not isinstance(row, dict) or row.get('app') != scope['app']:
                raise ValueError()
            result.append(row)
        return result
    except (ValueError, TypeError) as exc:
        raise LogUnavailable('Invalid historical log response from Observe') from exc
    finally:
        SLOTS.release()
