#!/usr/bin/env python3
"""Isolated, diskless LogsQL aggregation. No query runs in the Control process."""
from __future__ import annotations

import json
import math
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if __package__:
    from .task_results import failure_query
    from .alert_sources import MAX_EXCHANGE_BYTES, bounded_sources
    from .log_alert_rules import execution_sample, INTERVAL, MAX_AGE, MAX_RULES, bounded_samples, compile_query, fingerprint, normalize
else:  # container entry point (also used by standalone rule tests)
    from task_results import failure_query
    from alert_sources import MAX_EXCHANGE_BYTES, bounded_sources
    from log_alert_rules import execution_sample, INTERVAL, MAX_AGE, MAX_RULES, bounded_samples, compile_query, fingerprint, normalize


MAX_BODY = MAX_EXCHANGE_BYTES
QUERY_TIMEOUT = 2


def query_logs(rule, now):
    with urllib.request.urlopen('http://127.0.0.1:9108/coverage', timeout=0.5) as response:
        coverage = json.loads(response.read(65536))
    selected = [r for r in coverage if r['app'] == rule['target']
                and (not rule['logQuery']['task'] or r['task'] == rule['logQuery']['task'])]
    if not selected or any(not -5 <= now-r['at'] < 120 or
                           (r.get('gapAt', 0) and now-r['gapAt'] < rule['logQuery']['windowSeconds'])
                           for r in selected):
        raise ValueError('Log collection is not caught up')
    task_failures = rule['logQuery'].get('mode') == 'task_failures'
    base, condition = ('', '') if task_failures else compile_query(rule['target'], rule['logQuery'])
    query = (base + ' | unpack_json result_prefix "source."'
             + f' | stats by (source.attributes.task.name, task) count() as total, count() if ({condition}) as matches, '
             + f'json_values(_time, _msg, task, alloc, stream) limit 1 if ({condition}) as samples')
    if task_failures:
        query = failure_query(rule['target'], rule['logQuery'], sources=True)
    else:
        if rule['logQuery']['field']:
            query += f", count(parsed.{rule['logQuery']['field']}) as parsed"
        query += (' | stats count() as source_groups, sum(total) as total, sum(matches) as matches, '
                  'json_values(samples) limit 3 if (matches:>0) as sample_groups, '
                  'json_values(source.attributes.task.name, task, matches) limit 17 if (matches:>0) as sources')
        if rule['logQuery']['field']:
            query += ', sum(parsed) as parsed'
    params = urllib.parse.urlencode({'query': query, 'start': now-rule['logQuery']['windowSeconds'],
                                    'end': now, 'timeout': '1s'})
    req = urllib.request.Request('http://127.0.0.1:9428/select/logsql/query', data=params.encode())
    with urllib.request.urlopen(req, timeout=QUERY_TIMEOUT) as response:
        raw = response.read(262145)
    if len(raw) > 262144:
        raise ValueError('Oversized aggregate')
    rows = [json.loads(line) for line in raw.splitlines() if line]
    if len(rows) != 1:
        raise ValueError('Missing aggregate')
    # sum() over no groups is NaN in VictoriaLogs 1.25. A zero group count
    # identifies an empty source window, which remains unknown to the evaluator.
    total, matches = ((0.0, 0.0) if float(rows[0].get('source_groups', -1)) == 0 else
                      (float(rows[0]['total']), float(rows[0]['matches'])))
    if not all(math.isfinite(v) and v >= 0 for v in (total, matches)) or matches > total:
        raise ValueError('Invalid aggregate')
    # No source logs is unknown, never automatic recovery. Idle services may stay unknown.
    if rule['logQuery']['field'] and total and not float(rows[0].get('parsed', 0)):
        return {'status': 'invalid_format', 'value': None, 'total': total, 'sampledAt': now}
    original = aggregate_samples(rows[0])
    samples = bounded_samples(enrich_samples(rule, now, original))
    sources = []
    for packed in json.loads(rows[0].get('sources') or '[]')[:17]:
        item = json.loads(packed) if isinstance(packed, str) else packed
        name = item.get('sdk.attributes.task.name') or item.get('source.attributes.task.name')
        sources.append({'kind': 'task' if name else 'service', 'name': name or item.get('task'),
                        'count': float(item.get('matches', 0))})
    return {'value': matches if total else None, 'total': total, 'sampledAt': now,
            'sample': samples[0]['_msg'] if samples else '', 'samples': samples,
            'sources': bounded_sources(sources, matches),
            'status': 'ok' if total else 'no_source_logs'}


def aggregate_samples(aggregate):
    """Unpack bounded nested json_values results from both LogsQL encodings."""
    result = []

    def visit(value, depth=0):
        if depth > 20 or len(result) >= 3:
            return
        if isinstance(value, str):
            visit(json.loads(value), depth + 1)
        elif isinstance(value, list):
            for item in value[:3]:
                visit(item, depth + 1)
        elif isinstance(value, dict):
            if '_msg' in value:
                result.append(value)
            else:
                for key in ('sample_groups', 'attempts', 'samples'):
                    if key in value:
                        visit(value[key], depth + 1)
    visit(aggregate)
    return result


def enrich_samples(rule, now, rows):
    """One batched lookup for at most three executions; count availability is independent."""
    samples = [execution_sample(row) for row in rows]
    predicates = []
    for row, sample in zip(rows, samples):
        if not sample.get('trace_id') or not sample.get('span_id'):
            continue
        parts = ['sdk.trace_id:=' + json.dumps(sample['trace_id']), 'sdk.span_id:=' + json.dumps(sample['span_id'])]
        if sample.get('task_id'):
            parts.append('"sdk.attributes.messaging.message.id":=' + json.dumps(sample['task_id']))
        for key in ('task', 'alloc'):
            if row.get(key):
                parts.append(f'{key}:={json.dumps(row[key])}')
        predicates.append('(' + ' AND '.join(parts) + ')')
    if not predicates:
        return samples
    try:
        query = ('{app=' + json.dumps(rule['target']) + '} | unpack_json result_prefix "sdk."'
                 ' | filter sdk.event:="task.failure.detail" AND (' + ' OR '.join(predicates) + ')'
                 ' | stats by (sdk.trace_id, sdk.span_id, sdk.attributes.messaging.message.id) '
                 'json_values(_time, _msg, task, alloc, stream) limit 1 as details | limit 4')
        params = urllib.parse.urlencode({'query': query, 'start': now-rule['logQuery']['windowSeconds']-60,
                                        'end': now, 'timeout': '1s'})
        request = urllib.request.Request('http://127.0.0.1:9428/select/logsql/query', data=params.encode())
        with urllib.request.urlopen(request, timeout=QUERY_TIMEOUT) as response:
            raw = response.read(262145)
        if len(raw) > 262144:
            return samples
        groups = [json.loads(line) for line in raw.splitlines() if line]
        if len(groups) > 3:
            return samples
        for group in groups:
            for row in json.loads(group.get('details') or '[]')[:1]:
                detail = execution_sample(json.loads(row) if isinstance(row, str) else row)
                for index, sample in enumerate(samples):
                    if (all(detail.get(k) == sample.get(k) for k in ('trace_id', 'span_id'))
                            and (not sample.get('task_id') or detail.get('task_id') == sample['task_id'])
                            and all(not sample.get(k) or detail.get(k) == sample[k] for k in ('task', 'alloc'))):
                        samples[index] = detail
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return samples


class Engine:
    """One serial query worker, at most 20 rules, one cached preview, no files."""
    def __init__(self, query=query_logs, clock=time.time):
        self.query, self.clock = query, clock
        self.lock = threading.Lock()
        self.rules, self.results = {}, {}
        self.last_sync = 0
        self.preview = None
        self.last_preview = 0

    def exchange(self, items):
        if not isinstance(items, list) or len(items) > MAX_RULES:
            raise ValueError('At most 20 log rules')
        rules = {}
        for item in items:
            target = item['target']
            config = normalize(target, item['logQuery'])
            key = fingerprint(target, config)
            rules[key] = {'target': target, 'logQuery': config}
        with self.lock:
            self.last_sync = self.clock()
            self.rules = rules
            self.results = {k: v for k, v in self.results.items() if k in rules}
            return {'results': {k: {field: value for field, value in v.items() if field != 'sample'} for k, v in self.results.items()
                                if self.clock()-v['sampledAt'] <= MAX_AGE}}

    def request_preview(self, item):
        config = normalize(item['target'], item['logQuery'])
        key = fingerprint(item['target'], config)
        with self.lock:
            now = self.clock()
            if self.preview and self.preview['key'] == key and now-self.preview['at'] < INTERVAL:
                return self.preview.get('result', {'status': 'pending'})
            if now-self.last_preview < 10:
                return {'status': 'busy'}
            self.last_preview = now
            self.preview = {'key': key, 'at': now, 'rule': {'target': item['target'], 'logQuery': config}}
            return {'status': 'pending'}

    def step(self):
        with self.lock:
            now = self.clock()
            if now-self.last_sync > MAX_AGE:
                self.rules, self.results = {}, {}
            work = [(key, rule, False) for key, rule in self.rules.items()
                    if now-self.results.get(key, {}).get('sampledAt', 0) >= INTERVAL]
            if self.preview and 'result' not in self.preview:
                work.append((self.preview['key'], self.preview['rule'], True))
            work.sort(key=lambda item: self.preview['at'] if item[2] else self.results.get(item[0], {}).get('sampledAt', 0))
        # One query per step, at most one per 2 seconds globally. Preview cannot starve rules.
        if not work:
            return
        key, rule, preview = work[0]
        try:
            result = self.query(rule, now)
        except Exception:
            result = {'status': 'unavailable', 'value': None, 'sampledAt': now}
        with self.lock:
            if preview:
                if self.preview and self.preview['key'] == key:
                    self.preview['result'] = result
            elif key in self.rules:
                self.results[key] = result


class LogServer(ThreadingHTTPServer):
    # Historical reads can wait on storage; keep capacity for /sync and /preview.
    handlers = threading.BoundedSemaphore(8)

    def process_request(self, request, address):
        if not self.handlers.acquire(blocking=False):
            try:
                request.settimeout(0.2)
                request.sendall(b'HTTP/1.0 503 Busy\r\nContent-Length: 0\r\n\r\n')
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.handlers.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.handlers.release()


class Handler(BaseHTTPRequestHandler):
    searches = threading.BoundedSemaphore(4)
    engine: Engine

    def log_message(self, *_args):
        pass

    def do_POST(self):
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= MAX_BODY:
                raise ValueError('Request too large')
            body = json.loads(self.rfile.read(size))
            if self.path in ('/v1/logs/modes', '/v1/logs/query'):
                if __package__:
                    from .log_reader import catalog, read
                else:
                    from log_reader import catalog, read
                if self.path.endswith('/modes'):
                    if body != {}:
                        raise ValueError('Invalid catalog request')
                    self.reply(json.dumps(catalog()).encode(), 'application/json')
                elif not self.searches.acquire(blocking=False):
                    self.send_error(429, 'Log search busy')
                else:
                    try:
                        data = read(body)
                        self.reply(data, 'application/x-ndjson')
                    except OverflowError:
                        self.send_error(413, 'Reduce the page size')
                    except OSError:
                        self.send_error(503, 'Log store unavailable')
                    finally:
                        self.searches.release()
                return
            if self.path == '/sync':
                result = self.engine.exchange(body['rules'])
            elif self.path == '/preview':
                result = self.engine.request_preview(body)
            else:
                self.send_error(404)
                return
            self.reply(json.dumps(result, ensure_ascii=False).encode(), 'application/json')
        except (ValueError, KeyError, TypeError):
            self.send_error(400, 'Invalid log request or unsupported mode')

    def reply(self, data, content_type):
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def setup(self):
        super().setup()
        self.connection.settimeout(2)


def main():
    Handler.engine = Engine()
    def run():
        while True:
            Handler.engine.step()
            time.sleep(2)
    threading.Thread(target=run, daemon=True).start()
    LogServer(('127.0.0.1', 9109), Handler).serve_forever()


if __name__ == '__main__':
    main()
