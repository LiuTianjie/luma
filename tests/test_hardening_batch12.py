"""Batch 1 + Batch 2 hardening regression suite.

Covers metric-aware local storage placement, unified security_audit request_id,
centralized observe_endpoints, single-source luma/contracts/ sync, Nomad
firewall 17443/tcp tailscale rule, and host CLI maintenance/key-rotation
handlers.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from luma import (
    alert_sources as shim_alert_sources,
    log_alert_rules as shim_log_alert_rules,
    log_query_contract as shim_log_query_contract,
    nomad_firewall,
    observe_grafana,
    security_audit,
    task_results as shim_task_results,
)
from luma.cli import manager as cli_manager, security as cli_security
from luma.contracts import (
    alert_sources as canonical_alert_sources,
    log_alert_rules as canonical_log_alert_rules,
    log_query_contract as canonical_log_query_contract,
    task_results as canonical_task_results,
)
from luma.control import (
    log_alerts,
    observe,
    observe_endpoints,
    observe_log_reader,
    observe_status,
    observe_tasks,
    state,
    task_results,
)
from luma.errors import LumaError
from luma.local_storage import choose_storage_node


ROOT = Path(__file__).resolve().parents[1]


def _load_sync_contracts():
    spec = importlib.util.spec_from_file_location("sync_contracts_mod", ROOT / "scripts" / "sync-contracts.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class MetricAwareStorageSelectionTests(unittest.TestCase):
    def test_explicit_requested_and_previous_owner_always_win_over_metrics(self):
        metrics = {
            "node-a": {"diskUsedPercent": 92.0, "diskAvailableBytes": 1_000, "memoryAvailableBytes": 1_000},
            "node-b": {"diskUsedPercent": 10.0, "diskAvailableBytes": 999_000, "memoryAvailableBytes": 999_000},
        }
        self.assertEqual(
            choose_storage_node(
                slug="app",
                requested=["node-a"],
                previous="",
                candidates=["node-a", "node-b"],
                node_metrics=metrics,
            ),
            "node-a",
        )
        self.assertEqual(
            choose_storage_node(
                slug="app",
                requested=[],
                previous="node-a",
                candidates=["node-a", "node-b"],
                node_metrics=metrics,
            ),
            "node-a",
        )

    def test_prefers_under_85_disk_then_ranks_by_disk_and_memory_with_deterministic_tiebreak(self):
        metrics = {
            "hot-big": {"diskUsedPercent": 86.0, "diskAvailableBytes": 500_000, "memoryAvailableBytes": 500_000},
            "cool-small": {"diskUsedPercent": 40.0, "diskAvailableBytes": 100_000, "memoryAvailableBytes": 800_000},
            "cool-big-lowmem": {"diskUsedPercent": 50.0, "diskAvailableBytes": 300_000, "memoryAvailableBytes": 100_000},
            "cool-big-highmem": {"diskUsedPercent": 55.0, "diskAvailableBytes": 300_000, "memoryAvailableBytes": 400_000},
        }
        self.assertEqual(
            choose_storage_node(slug="app", requested=[], candidates=list(metrics.keys()), node_metrics=metrics),
            "cool-big-highmem",
        )

        # Deterministic alphabetical tie-breaker when disk and memory are identical.
        tied = {
            "zeta": {"diskUsedPercent": 30.0, "diskAvailableBytes": 200_000, "memoryAvailableBytes": 100_000},
            "alpha": {"diskUsedPercent": 30.0, "diskAvailableBytes": 200_000, "memoryAvailableBytes": 100_000},
        }
        self.assertEqual(
            choose_storage_node(slug="app", requested=[], candidates=["zeta", "alpha"], node_metrics=tied),
            "alpha",
        )

        # Fallback when EVERY candidate has diskUsedPercent >= 85%.
        all_hot = {
            "hot-1": {"diskUsedPercent": 90.0, "diskAvailableBytes": 50_000, "memoryAvailableBytes": 100_000},
            "hot-2": {"diskUsedPercent": 88.0, "diskAvailableBytes": 120_000, "memoryAvailableBytes": 50_000},
        }
        self.assertEqual(
            choose_storage_node(slug="app", requested=[], candidates=["hot-1", "hot-2"], node_metrics=all_hot),
            "hot-2",
        )

        # Backward compatibility when node_metrics is None or empty.
        self.assertEqual(choose_storage_node(slug="app", requested=[], candidates=["zeta", "alpha"]), "alpha")


class SecurityAuditRequestIdTests(unittest.TestCase):
    def test_current_request_id_empty_outside_and_populated_inside_middleware(self):
        self.assertEqual(security_audit.current_request_id(), "")

        seen: list[str] = []

        async def inner_app(scope, receive, send):
            seen.append(security_audit.current_request_id())
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        middleware = security_audit.SecurityAuditMiddleware(inner_app)

        async def run():
            scope = {
                "type": "http",
                "method": "GET",
                "path": "/health",
                "headers": [],
                "client": ("127.0.0.1", 12345),
            }
            async def receive():
                return {"type": "http.request", "body": b""}
            async def send(msg):
                return None
            with patch.dict(os.environ, {"LUMA_SECURITY_AUDIT_FILE": ""}, clear=False):
                await middleware(scope, receive, send)

        asyncio.run(run())
        self.assertEqual(len(seen), 1)
        self.assertTrue(len(seen[0]) >= 16)
        # Context must be cleaned up after request finishes.
        self.assertEqual(security_audit.current_request_id(), "")


class ObserveEndpointsTests(unittest.TestCase):
    def test_defaults_overrides_validation_and_consumers(self):
        clean = {
            "LUMA_OBSERVE_URL": "",
            "LUMA_OBSERVE_METRICS_URL": "",
            "LUMA_OBSERVE_LOGS_URL": "",
            "LUMA_OBSERVE_TRACES_URL": "",
            "LUMA_OBSERVE_LOG_ALERTS_URL": "",
            "LUMA_OBSERVE_LOG_SHIPPER_URL": "",
            "LUMA_OBSERVE_ALERTMANAGER_URL": "",
            "LUMA_OBSERVE_GRAFANA_URL": "",
        }
        with patch.dict(os.environ, clean, clear=False):
            self.assertEqual(
                observe_endpoints.all_endpoints(),
                {
                    "metrics": "http://127.0.0.1:8428",
                    "logs": "http://127.0.0.1:9428",
                    "traces": "http://127.0.0.1:3200",
                    "logAlerts": "http://127.0.0.1:9109",
                    "logShipper": "http://127.0.0.1:9108",
                    "alertmanager": "http://127.0.0.1:9093",
                    "grafana": "http://127.0.0.1:3100",
                },
            )
            self.assertEqual(observe.observe_base_url(), "http://127.0.0.1:8428")
            self.assertEqual(observe_tasks.observe_base_url(), "http://127.0.0.1:8428")
            self.assertEqual(observe_tasks.logs_url(), "http://127.0.0.1:9428")
            self.assertEqual(observe_tasks.traces_url(), "http://127.0.0.1:3200")
            self.assertEqual(observe_status.observe_base_url(), "http://127.0.0.1:8428")
            self.assertEqual(observe_status.alertmanager_url(), "http://127.0.0.1:9093")
            self.assertEqual(observe_status.log_shipper_url(), "http://127.0.0.1:9108")
            self.assertEqual(observe_log_reader._reader_base_url(), "http://127.0.0.1:9109/v1/logs/")
            self.assertEqual(log_alerts.log_alerts_url(), "http://127.0.0.1:9109")
            self.assertEqual(task_results.logs_url(), "http://127.0.0.1:9428")
            self.assertEqual(observe_grafana.grafana_url(), "http://127.0.0.1:3100")

        # LUMA_OBSERVE_METRICS_URL takes precedence over legacy LUMA_OBSERVE_URL.
        with patch.dict(
            os.environ,
            {
                **clean,
                "LUMA_OBSERVE_URL": "http://127.0.0.1:18428",
                "LUMA_OBSERVE_METRICS_URL": "https://vm.internal:8428/",
                "LUMA_OBSERVE_GRAFANA_URL": "http://100.64.0.9:3100",
            },
            clear=False,
        ):
            self.assertEqual(observe_endpoints.metrics_url(), "https://vm.internal:8428")
            self.assertEqual(observe_endpoints.grafana_url(), "http://100.64.0.9:3100")
            self.assertEqual(observe_grafana.grafana_url(), "http://100.64.0.9:3100")

        # Invalid URLs rejected.
        for bad in (
            "ftp://127.0.0.1:8428",
            "http://user:pass@127.0.0.1:8428",
            "http://127.0.0.1:8428/api/v1",
            "http://127.0.0.1:8428?x=1",
            "http://127.0.0.1:8428#frag",
            "http://127.0.0.1:99999",
            "http://127.0.0.1:8428\nfoo",
        ):
            with self.subTest(bad=bad), self.assertRaises(LumaError):
                observe_endpoints.validate_observe_url(bad)


class ContractsSingleSourceTests(unittest.TestCase):
    def test_reexport_shims_and_sync_contracts_drift_check(self):
        self.assertIs(shim_alert_sources.source, canonical_alert_sources.source)
        self.assertIs(shim_log_alert_rules.normalize, canonical_log_alert_rules.normalize)
        self.assertIs(shim_task_results.completion_query, canonical_task_results.completion_query)
        self.assertIs(shim_log_query_contract.definition, canonical_log_query_contract.definition)

        sync_mod = _load_sync_contracts()
        self.assertEqual(sync_mod.sync_contracts(write=False), [])

        # Drift detection catches stale observe/ copies and --write restores them.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "luma" / "contracts").mkdir(parents=True)
            (root / "observe").mkdir(parents=True)
            for name in sync_mod.CONTRACT_FILES:
                src = (ROOT / "luma" / "contracts" / name).read_text(encoding="utf-8")
                (root / "luma" / "contracts" / name).write_text(src, encoding="utf-8")
            drifted = sync_mod.sync_contracts(root=root, write=False)
            self.assertEqual(drifted, list(sync_mod.CONTRACT_FILES))
            written = sync_mod.sync_contracts(root=root, write=True)
            self.assertEqual(written, list(sync_mod.CONTRACT_FILES))
            self.assertEqual(sync_mod.sync_contracts(root=root, write=False), [])


class NomadFirewallDirectTerminalTests(unittest.TestCase):
    def test_install_guard_ufw_allows_direct_terminal_on_tailscale(self):
        remote = Mock()
        remote.sudo.return_value = ""
        remote.sudo_result.return_value = Mock(code=0, output="Status: active\n")
        policy = nomad_firewall.network_policy(
            os_name="linux",
            address="100.64.0.10",
            rpc_peers=["100.64.0.10", "100.64.0.11"],
            http_peers=["100.64.0.10"],
        )
        nomad_firewall.install_guard(remote, policy)
        all_cmds = "\n".join(call.args[0] for call in remote.sudo.call_args_list)
        self.assertIn("ufw prepend allow in on tailscale0 to any port 17443 proto tcp", all_cmds)


class HostCliHandlersTests(unittest.TestCase):
    def test_manager_backup_restore_db_check_and_db_status_handlers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "control"
            archive = root / "backup.tar.gz"
            restored = root / "restored-control"
            with patch.dict(os.environ, {"LUMA_CONTROL_STATE_DIR": str(state_dir)}, clear=False):
                state.init_state(domain="luma.example.com", cluster_id="cli-test", overwrite=True)

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_manager.cmd_manager(
                        argparse.Namespace(manager_command="db-check", database=None, format="json")
                    )
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                self.assertTrue(payload["ok"])
                self.assertTrue(payload["result"]["ok"])

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_manager.cmd_manager(
                        argparse.Namespace(manager_command="db-status", database=None, format="text")
                    )
                self.assertEqual(rc, 0)
                self.assertIn("Control database status: ok", buf.getvalue())

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_manager.cmd_manager(
                        argparse.Namespace(manager_command="backup", output=archive, format="json")
                    )
                self.assertEqual(rc, 0)
                backup_out = json.loads(buf.getvalue())["result"]
                self.assertEqual(Path(backup_out["path"]), archive)
                self.assertTrue(archive.is_file())

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_manager.cmd_manager(
                        argparse.Namespace(
                            manager_command="restore",
                            archive=archive,
                            destination=restored,
                            format="json",
                        )
                    )
                self.assertEqual(rc, 0)
                restore_out = json.loads(buf.getvalue())["result"]
                self.assertEqual(Path(restore_out["destination"]), restored)
                self.assertTrue((restored / "control.sqlite3").is_file())

    def test_security_rotate_storage_key_handler_requires_root_and_prints_json(self):
        with patch("luma.cli.security.os.geteuid", return_value=1000):
            with self.assertRaisesRegex(LumaError, "sudo"):
                cli_security.cmd_security(argparse.Namespace(security_command="rotate-storage-key"))

        expected = {"previousKeyId": "old-id", "activeKeyId": "new-id", "retiredCount": 1}
        buf = io.StringIO()
        with patch("luma.cli.security.os.geteuid", return_value=0), \
             patch("luma.secret_storage.rotate_key", return_value=expected) as rotate:
            with redirect_stdout(buf):
                rc = cli_security.cmd_security(argparse.Namespace(security_command="rotate-storage-key"))
        self.assertEqual(rc, 0)
        rotate.assert_called_once_with()
        self.assertEqual(json.loads(buf.getvalue()), expected)


class SystemStackDeploymentGuardTests(unittest.TestCase):
    def test_compose_and_service_deployments_reject_system_stacks(self):
        from luma.control import server as control_server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "control"
            cfg_path = root / "luma.yaml"
            cfg_path.write_text("defaults:\n  engine: nomad\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {"LUMA_CONTROL_STATE_DIR": str(state_dir), "LUMA_CONTROL_CONFIG": str(cfg_path)},
                clear=False,
            ):
                init = state.init_state(domain="luma.example.com", cluster_id="sys-guard", overwrite=True)
                token = init["deployToken"]
                for sys_stack in ("luma-control", "traefik", "egress", "traefik-node-edge1", "luma-storage-s1"):
                    with self.subTest(stack=sys_stack):
                        compose_body = {
                            "sourceName": "luma.compose.yml",
                            "manifest": f"name: {sys_stack}\nregion: cn\nservices:\n  web:\n    exposure: none\n",
                            "composeContent": "services:\n  web:\n    image: nginx:alpine\n",
                        }
                        with self.assertRaisesRegex(LumaError, "system stack"):
                            control_server.handle_compose_deployment(token, compose_body)
                        with self.assertRaisesRegex(LumaError, "system stack"):
                            control_server.handle_compose_deployment_preview(token, compose_body)
                        svc_body = {
                            "manifest": f"name: {sys_stack}\nimage: nginx:alpine\nregion: cn\nexposure: none\nport: 80\n",
                        }
                        with self.assertRaisesRegex(LumaError, "system stack"):
                            control_server.handle_deployment(token, svc_body)


if __name__ == "__main__":
    unittest.main()
