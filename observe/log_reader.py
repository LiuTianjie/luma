"""Read-only historical search contract served by the existing Observe log worker."""
from __future__ import annotations

import json
import math
import re
import time
import urllib.parse
import urllib.request

if __package__:
    from . import log_query_contract as wire
    from .task_results import FAILED, RETRYING
else:  # standalone Observe image
    import log_query_contract as wire
    from task_results import FAILED, RETRYING

STORE_URL = 'http://127.0.0.1:9428/select/logsql/query'

# Treat the SDK's known lifecycle records as data, not prose. In particular,
# a queue named "critical" says nothing about the severity of its events.
SDK_LIFECYCLE = ('sdk.event:in("task.started", "task.stage", "task.published", "task.finished", '
                 '"business_outcome", "task.phase.started", "task.phase.finished", "task.phases.omitted")')
ERROR_LEVEL = r"(?i)^(error|critical|fatal)$"
# Ignore empty diagnostic fields (including INFO dumps of {'error': None}),
# not the whole line: a real ERROR or traceback may appear beside one.
EMPTY_DIAGNOSTIC = (r'''(?i)\b(?:error|exception|failed)(?:\.(?:type|message))?(?:["']\s*:|\s*=)\s*'''
                    r'''(?:null\b|none\b|false\b|0\b|""|'')''')
ERROR_TEXT = (r"(?i)(\b(error|fatal|exception|traceback|failed)\b|\b\w+(?:Error|Exception)(?::|$)|失败|超时"
              r"|(?:^\s*|\[\s*|\blevel=)critical\b|\s(?-i:CRITICAL)(?:\s|:))")

# Adding a mode here publishes its UI/CLI label and its predicate together.
MODES = {
    'all': ('All lines', '全部日志', ''),
    'errors': ('Error evidence', '错误证据', ''),
    'failed': ('Failed completions', '失败完成记录', 'sdk.event:="task.finished" AND ' + FAILED),
    'problems': ('Failed or retrying completions', '失败或重试完成记录',
                 f'sdk.event:="task.finished" AND ({FAILED} OR {RETRYING})'),
}


def catalog():
    return {'version': 1, 'modes': [{'id': k, 'label': v[0], 'zh': v[1]} for k, v in MODES.items()]}


def compile_query(scope, spec, limit, offset):
    """All interpolated strings are literals, field names are validated by the contract."""
    quote = lambda v: json.dumps(v, ensure_ascii=False)
    selectors = ['app=' + quote(scope['app'])]
    conditions = []
    for k in ('task', 'stream'):
        value = scope.get(k) or spec.get(k)
        if value:
            selectors.append(k + '=' + quote(value))
        if spec.get(k) and spec[k] != value:
            conditions.append(k + ':=' + quote(spec[k]))  # intersect; never widen a saved scope
    if scope.get('allocation'):
        conditions.append('alloc:=' + quote(scope['allocation']))
    for source in (spec, scope):
        for k, prefix in (('contains', ''), ('exclude', 'NOT ')):
            if source.get(k):
                conditions.append(prefix + '_msg:~' + quote(re.escape(source[k])))
    expr = ' AND '.join(['{' + ','.join(selectors) + '}', *conditions])
    mode = spec['mode']
    if mode not in MODES:
        raise ValueError('Unsupported Observe log mode')
    if mode != 'all' or 'field' in spec:
        expr += ' | unpack_json result_prefix "sdk."'
    if mode == 'errors':
        level = quote(ERROR_LEVEL)
        expr += (
            ' | copy _msg as evidence'
            f' | replace_regexp({quote(EMPTY_DIAGNOSTIC)}, "") at evidence'
            ' | filter sdk.event:in("task.failure", "task.failure.detail")'
            f' OR {FAILED} OR {RETRYING} OR sdk.attributes.phase.outcome:="failed"'
            f' OR severity:~{level} OR sdk.severity_text:~{level} OR sdk.level:~{level} OR sdk.severity:~{level}'
            f' OR (NOT {SDK_LIFECYCLE} AND evidence:~{quote(ERROR_TEXT)})'
        )
    elif MODES[mode][2]:
        expr += ' | filter ' + MODES[mode][2]
    if 'field' in spec:
        expr += ' | filter ' + quote('sdk.' + spec['field']) + ':=' + quote(spec['equals'])
    return expr + (f' | sort by (_time desc, _stream_id, alloc, _msg) offset {offset} limit {limit + 1}'
                   ' | fields _time, _msg, app, task, alloc, stream, node')


def read(body):
    if not isinstance(body, dict) or set(body) != {'scope', 'definition', 'limit', 'offset'}:
        raise ValueError('Invalid log query envelope')
    scope, limit, offset = body['scope'], body['limit'], body['offset']
    if not isinstance(scope, dict) or scope.keys() - {'app', 'since', 'until', 'allocation', *wire.QUALIFIERS}:
        raise ValueError('Invalid log query scope')
    wire.application(scope.get('app'))
    wire.definition({k: scope[k] for k in wire.QUALIFIERS if k in scope})
    wire.text(scope.get('allocation', ''), 'allocation')
    start, end = scope.get('since'), scope.get('until')
    if (any(type(v) not in (int, float) or not math.isfinite(v) for v in (start, end)) or
            start < 0 or end > time.time() + 60 or not 0 < end - start <= wire.MAX_WINDOW or
            type(limit) is not int or not 1 <= limit <= 500 or type(offset) is not int or not 0 <= offset <= wire.MAX_OFFSET):
        raise ValueError('Invalid log query bounds')
    expr = compile_query(scope, wire.definition(body['definition']), limit, offset)
    params = urllib.parse.urlencode({'query': expr, 'start': start, 'end': end, 'timeout': '5s'}).encode()
    with urllib.request.urlopen(STORE_URL, data=params, timeout=7) as response:
        data = response.read(wire.MAX_RESPONSE + 1)
    if len(data) > wire.MAX_RESPONSE:
        raise OverflowError('Log result exceeds byte limit')
    return data  # preserve NDJSON and ordering; Control redacts before replying to its client
