"""Bounded, authenticated historical log reads; storage remains in luma-observe."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import math
import re
import time

from ..errors import LumaError
from ..log_alert_rules import clean_sample_text
from .. import log_query_contract as wire
from . import log_filters, observe_log_reader
from .state import load_auth_state, require_token

FILTERS = (*wire.QUALIFIERS, "allocation", "errors", "filter", "mode", "field", "equals")


def _stamp(value: str, default: float, now: float) -> float:
    if not value:
        return default
    if len(value) > 64:
        raise LumaError("Invalid log query timestamp")
    relative = re.fullmatch(r"([1-9][0-9]*)([smhd])", value)
    if relative:
        return now - int(relative[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[relative[2]]
    try:
        result = float(value)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("timezone required")
            result = parsed.timestamp()
        except (ValueError, OverflowError) as exc:
            raise LumaError("Use a Unix timestamp, RFC3339 with timezone, or duration such as 1h") from exc
    if not math.isfinite(result) or not 0 <= result <= 253402300799:
        raise LumaError("Invalid log query timestamp")
    return result


def _integer(value, name: str, low: int, high: int) -> int:
    try:
        number = int(str(value))
    except (ValueError, TypeError) as exc:
        raise LumaError(f"{name} must be an integer") from exc
    if not low <= number <= high:
        raise LumaError(f"{name} must be between {low} and {high}")
    return number


def normalize(params: dict, now: float) -> tuple[dict, int, int]:
    """Freeze the time range in cursors and revalidate every client-supplied value."""
    if set(params) - {"app", "since", "until", "limit", "cursor", *FILTERS}:
        raise LumaError("Unknown log query parameter")
    limit = _integer(params.get("limit", 100), "limit", 1, 500)
    offset = 0
    values = dict(params)
    cursor = params.get("cursor", "")
    if cursor:
        if any(params.get(key) for key in (*FILTERS, "since", "until")):
            raise LumaError("A cursor already contains filters and time range; pass only app, cursor and limit")
        try:
            if not isinstance(cursor, str) or len(cursor) > 16000:
                raise ValueError("oversized cursor")
            packed = json.loads(base64.urlsafe_b64decode(cursor))
            values = packed["query"]
            if (packed['v'] not in (1, 2) or not isinstance(values, dict) or values.get('app') != params.get('app')
                    or values.keys() - {'app', 'since', 'until', 'filterRevision', *FILTERS}
                    or not {'since', 'until'} <= values.keys()):
                raise ValueError("cursor scope mismatch")
            if packed['v'] == 1 and values.get('errors'):
                raise LumaError("Error matching has changed; start a new search with the same time range")
            offset = _integer(packed["offset"], "cursor offset", 0, wire.MAX_OFFSET)
        except (ValueError, TypeError, KeyError, UnicodeError) as exc:
            raise LumaError("Invalid log query cursor for this application") from exc
    try:
        result = {'app': wire.application(values.get('app')),
                  'allocation': wire.text(values.get('allocation', ''), 'allocation')}
        spec = wire.definition({k: values[k] for k in wire.DEFINITION_KEYS if k in values})
    except ValueError as exc:
        raise LumaError(str(exc)) from exc
    result.update({k: spec.get(k, '') for k in wire.QUALIFIERS})
    errors = str(values.get("errors", "")).lower()
    if errors not in ("", "false", "true", "0", "1"):
        raise LumaError("errors must be true or false")
    result["errors"] = errors in ("true", "1")
    if values.get('mode') and result['errors']:
        raise LumaError('Choose either errors or mode')
    for k in ('mode', 'field', 'equals'):
        if values.get(k):
            result[k] = spec[k]
    if values.get('filter'):
        if result['errors'] or any(k in result for k in ('mode', 'field', 'equals')):
            raise LumaError('Choose a saved filter or an inline definition, not both')
        result['filter'] = log_filters.name(values['filter'])
        if cursor:
            result['filterRevision'] = _integer(values.get('filterRevision'), 'pinned revision', 1, 2**63-1)
    end = _stamp(str(values.get("until", "")), now, now)
    start = _stamp(str(values.get("since", "")), end - 3600, now)
    if not 0 < end - start <= wire.MAX_WINDOW:
        raise LumaError("Log query range must be positive and at most 24 hours; split larger investigations")
    if start < 0 or end > now + 60:
        raise LumaError("Log query range must not be in the future or before Unix epoch")
    result.update(since=start, until=end)
    return result, limit, offset


def handle_log_query(token: str, params: dict) -> dict:
    require_token(load_auth_state(), token, token_type="deploy")
    now = time.time()
    query, limit, offset = normalize(params, now)
    from . import rbac
    rbac.require_app_access(query["app"])
    if query.get('filter'):
        saved = log_filters.lookup(query['app'], query['filter'], query.get('filterRevision'))
        query['filterRevision'] = saved['revision']
        spec = saved['definition']
    else:
        spec = {'mode': 'errors' if query['errors'] else query.get('mode', 'all')}
        if 'field' in query:
            spec.update(field=query['field'], equals=query['equals'])
    scope = {k: query[k] for k in ('app', 'since', 'until', 'allocation', *wire.QUALIFIERS)}
    rows = observe_log_reader.rows(scope, spec, limit, offset)
    has_more = len(rows) > limit
    entries = []
    for row in rows[:limit]:
        raw = str(row.get("_msg", ""))
        entries.append({
            "observedAt": row.get("_time", ""), "app": row.get("app", ""),
            "task": row.get("task", ""), "allocationId": row.get("alloc", ""),
            "stream": row.get("stream", ""), "node": row.get("node", ""),
            "line": clean_sample_text(raw, 32768),
            "truncated": len(raw.encode("utf-8")) > 32768,
        })
    warnings = [
        "Time filters use collector observation time, not timestamps embedded in messages.",
        "Results cover retained collected logs only; empty results do not prove no errors.",
        "Pagination freezes the range but is not a storage snapshot; late ingestion or retention can change pages.",
    ]
    if spec["mode"] == "errors":
        warnings.append("Error matches are log lines, not failed attempts. Non-SDK text matching is heuristic; "
                        "remove text/error filters for stack context.")
    next_cursor = None
    if has_more and offset + limit <= wire.MAX_OFFSET:
        next_cursor = base64.urlsafe_b64encode(json.dumps({
            "v": 2, "query": query, "offset": offset + limit,
        }, ensure_ascii=False, separators=(",", ":")).encode()).decode()
    elif has_more:
        warnings.append("Pagination limit reached; narrow the time range or filters to continue.")
    return {
        "source": "luma-observe", "app": query["app"], "query": query,
        "range": {"since": datetime.fromtimestamp(query["since"], timezone.utc).isoformat(),
                  "until": datetime.fromtimestamp(query["until"], timezone.utc).isoformat()},
        "entries": entries, "returned": len(entries),
        "page": {"limit": limit, "hasMore": has_more, "nextCursor": next_cursor},
        "warnings": warnings, "updatedAt": now,
    }
