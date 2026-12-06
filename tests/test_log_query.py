"""Historical log contracts: authentication, bounded filters, paging and failure semantics."""
import asyncio
import base64
import contextlib
import io
import json
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

from luma.cli import main
from luma.control import log_query, observe_log_reader, server
from observe import log_alerts, log_reader
from luma.control.client import ControlClient
from luma.errors import LumaError


class LogQueryTests(unittest.TestCase):
    def query(self, params, rows):
        with patch.object(log_query, "load_auth_state", return_value={}), \
                patch.object(log_query, "require_token"), \
                patch.object(log_query.time, "time", return_value=1800000000), \
                patch.object(observe_log_reader, "rows", return_value=rows):
            return log_query.handle_log_query("secret", params)

    def test_denied_token_never_reaches_log_store(self):
        with patch.object(log_query, "load_auth_state", return_value={}), \
                patch.object(log_query, "require_token", side_effect=LumaError("unauthorized")), \
                patch.object(observe_log_reader, "rows") as backend:
            with self.assertRaisesRegex(LumaError, "unauthorized"):
                log_query.handle_log_query("wrong", {"app": "prod"})
        backend.assert_not_called()

    def test_literals_cannot_escape_app_or_inject_a_pipeline(self):
        query, limit, offset = log_query.normalize({
            "app": 'prod"} | stats count() #', "task": "worker",
            "contains": 'timeout.*" | limit 1', "exclude": "Bearer",
        }, 1800000000)
        expression = log_reader.compile_query(query, {"mode": "all"}, limit, offset)
        self.assertTrue(expression.startswith('{app="prod\\\"} | stats count() #",task="worker"}'))
        self.assertIn(json.dumps(__import__('re').escape(query['contains'])), expression)
        self.assertIn('NOT _msg:~"Bearer"', expression)

    def test_cursor_freezes_window_filters_and_preserves_repeated_lines(self):
        rows = [{"_time": "2027-01-15T08:00:00Z", "_msg": "ERROR repeated", "task": "worker"}] * 3
        first = self.query({"app": "prod", "since": "1h", "contains": "repeated", "limit": 2}, rows)
        self.assertEqual(len(first["entries"]), 2)
        self.assertEqual(first["entries"][0], first["entries"][1])
        cursor = first["page"]["nextCursor"]
        frozen, limit, offset = log_query.normalize({"app": "prod", "cursor": cursor, "limit": 1}, 1800000300)
        self.assertEqual(frozen, first["query"])
        self.assertEqual((limit, offset), (1, 2))
        for params in ({"app": "other", "cursor": cursor},
                       {"app": "prod", "cursor": cursor, "since": "1h"}):
            with self.assertRaises(LumaError):
                log_query.normalize(params, 1800000300)

    def test_invalid_and_forged_requests_are_bounded(self):
        bad = [
            {"app": "*"}, {"app": "prod", "since": "2d"},
            {"app": "prod", "since": "2026-11-01T10:00:00"},
            {"app": "prod", "since": "nan"}, {"app": "prod", "limit": "501"},
            {"app": "prod", "stream": "arbitrary"}, {"app": "prod", "cursor": "!invalid"},
            {"app": "prod", "query": "*"},
            {"app": "prod", "cursor": base64.urlsafe_b64encode(json.dumps({
                "v": 1, "query": {"app": "prod"}, "offset": 10001,
            }).encode()).decode()},
        ]
        for params in bad:
            with self.subTest(params=params), self.assertRaises(LumaError):
                log_query.normalize(params, 1800000000)

    def test_redaction_and_caps_do_not_claim_complete_results(self):
        result = self.query({"app": "prod", "errors": "true", "limit": 1}, [
            {"_time": "now", "_msg": "Authorization: Bearer secret-token\n" + "x" * 33000},
            {"_msg": "more"},
        ])
        self.assertNotIn("secret-token", result["entries"][0]["line"])
        self.assertTrue(result["entries"][0]["truncated"])
        self.assertTrue(result["page"]["hasMore"])
        self.assertTrue(any("heuristic" in warning for warning in result["warnings"]))

    def test_backend_time_filters_are_parameters_and_outages_are_errors(self):
        now = time.time()
        scope = {"app": "prod", "since": now - 10, "until": now}
        body = dict(scope=scope, definition={"mode": "all"}, limit=10, offset=0)
        response = io.BytesIO(b'{"app":"prod","_msg":"hello"}\n')
        with patch.object(log_reader.urllib.request, "urlopen", return_value=response) as opened:
            data = log_reader.read(body)
        params = parse_qs(opened.call_args.kwargs["data"].decode())
        self.assertEqual(float(params["start"][0]), scope["since"])
        self.assertEqual(float(params["end"][0]), scope["until"])
        self.assertEqual(json.loads(data)["_msg"], "hello")
        for change in ({"scope": {**scope, "until": now + 86401}}, {"definition": {"query": "*"}}, {"offset": -1}):
            with self.assertRaises(ValueError):
                log_reader.read({**body, **change})
        for error, message in [(TimeoutError(), "unavailable or timed out"),
                               (HTTPError("local", 404, "not installed", {}, None), "Upgrade the Observe")]:
            with patch.object(observe_log_reader.urllib.request, "urlopen", side_effect=error):
                with self.assertRaisesRegex(LumaError, message):
                    observe_log_reader.rows(scope, {"mode": "errors"}, 10, 0)

    def test_endpoint_and_client_keep_authenticated_scope(self):
        request = server.Request({
            "type": "http", "method": "GET", "path": "/v1/logs/query",
            "query_string": b'app=prod&contains=timeout',
            "headers": [(b'authorization', b'Bearer secret')],
        })
        with patch.object(server, "handle_log_query", return_value={"entries": []}) as handler:
            response = asyncio.run(server._asgi_authenticated_get(request))
        self.assertEqual(response.status_code, 200)
        handler.assert_called_once_with("secret", {"app": "prod", "contains": "timeout"})
        client = ControlClient("https://control.test", "secret")
        with patch.object(client, "request", return_value={}) as send:
            client.query_logs("prod", query={"contains": "a&app=other"})
        self.assertEqual(parse_qs(urlparse(send.call_args.args[1]).query),
                         {"app": ["prod"], "contains": ["a&app=other"]})

    def test_cli_exposes_structured_history_and_existing_incidents(self):
        client = Mock()
        client.query_logs.return_value = {"entries": [], "page": {"hasMore": False}}
        client.app_alerts.return_value = {"items": [], "nextCursor": None}
        with patch("luma.cli.apps._control_context", return_value=("https://control.test", "secret", False, None)), \
                patch("luma.cli.apps.common.ControlClient", return_value=client), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--no-env", "app", "log-query", "prod", "--since", "1h", "--errors", "--format", "json"]), 0)
            self.assertTrue(json.loads(output.getvalue())["ok"])
            self.assertEqual(main(["--no-env", "app", "alerts", "prod", "--format", "json"]), 0)
        client.query_logs.assert_called_once_with("prod", query={"limit": 100, "since": "1h", "errors": "true"})
        client.app_alerts.assert_called_once_with("prod", query={"limit": 50})


@unittest.skipUnless(os.environ.get("LUMA_TEST_LOGS_URL"), "requires an isolated VictoriaLogs fixture")
class ErrorFilterIntegrationTests(unittest.TestCase):
    def test_error_evidence_is_filtered_in_storage_before_paging(self):
        base = os.environ["LUMA_TEST_LOGS_URL"]
        app = "error-filter-fixture-" + str(time.time_ns())

        def event(name, **attributes):
            return json.dumps({"event": name, "attributes": attributes})

        ordinary = [event("task.started", **{"task.queue": "critical"}),
                    event("task.finished", outcome="succeeded", **{"error.type": "", "task.queue": "critical"}),
                    "[INFO] completed on critical queue: {'error': None, 'failed': 0}", '  File "worker.py", line 42']
        evidence = [event("task.failure"), event("task.failure.detail"), event("task.finished", outcome="retrying"),
                    event("task.finished", outcome="succeeded", **{"task.business.outcome": "failed"}),
                    event("task.finished", outcome="failed"), event("task.published", outcome="failed"),
                    event("task.phase.finished", **{"phase.outcome": "failed"}), '{"level":"CRITICAL","msg":"disk full"}',
                    "ERROR: null value; error=null", "connection error=refused",
                    "Traceback (most recent call last):", "TimeoutError: disconnected"]
        # Same stream and timestamp, repeated lines; no severity inference from stderr.
        rows = [{"app": app, "stream": "stderr", "_time": int(time.time()) - 5, "_msg": msg}
                for msg in ordinary + evidence + evidence[:1]]
        with urlopen(Request(base + "/insert/jsonline?_stream_fields=app,stream",
                             data="\n".join(json.dumps(row) for row in rows).encode(),
                             headers={"Content-Type": "application/stream+json"})) as response:
            self.assertEqual(response.status, 200)
        with urlopen(Request(base + "/internal/force_flush", data=b"")) as response:
            self.assertEqual(response.status, 200)
        reader = log_alerts.LogServer(("127.0.0.1", 0), log_alerts.Handler)
        thread = threading.Thread(target=reader.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(reader.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(reader.shutdown)
        with patch.object(log_reader, 'STORE_URL', base + '/select/logsql/query'), \
                patch.object(observe_log_reader, 'READER_URL', f'http://127.0.0.1:{reader.server_port}/v1/logs/'), \
                patch.object(log_query, 'load_auth_state', return_value={'deployToken': 'test'}):
            def page(**params):
                return log_query.handle_log_query('test', {'app': app, **params})

            first = page(errors='true', limit=3)
            self.assertTrue(first['page']['hasMore'])
            second = page(cursor=first['page']['nextCursor'], limit=20)
            self.assertCountEqual([r['line'] for r in first['entries'] + second['entries']], evidence + evidence[:1])
            failed = page(mode='failed', field='attributes.task.business.outcome', equals='failed')
            self.assertEqual([r['line'] for r in failed['entries']], [evidence[3]])
            self.assertEqual(page(mode='problems')['returned'], 3)
            self.assertEqual(page(stream='stdout')['returned'], 0)
