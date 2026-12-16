"""Regression coverage for debt removal, streaming audit context, and legacy compatibility."""
from __future__ import annotations

import ast
import base64
import concurrent.futures
import hashlib
import io
import json
import os
import secrets
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yaml
from starlette.testclient import TestClient

import luma
from luma import deploy_workflow, nomad_upgrade, registry_access, secret_migration, security_audit
from luma.cli import build_parser, main
from luma.control import dashboard_auth, database, rbac, server
from luma.control.state import init_state, load_state, save_state


class StreamingAuditContextTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.audit_file = self.root / "audit.ndjson"
        self.config_path = self.root / "luma.yaml"
        self.config_path.write_text(
            yaml.safe_dump({"defaults": {"stackRoot": str(self.root / "stacks")}}),
            encoding="utf-8",
        )
        self._env = patch.dict(
            os.environ,
            {
                "LUMA_CONTROL_STATE_DIR": str(self.root / "state"),
                "LUMA_CONTROL_CONFIG": str(self.config_path),
                "LUMA_SECURITY_AUDIT_FILE": str(self.audit_file),
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.state = init_state(domain="luma.example.com", cluster_id="stream-audit", overwrite=True)
        self.token = self.state["deployToken"]

    def _audit_events(self) -> list[dict]:
        return [
            json.loads(line)
            for line in self.audit_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_streaming_endpoints_preserve_bearer_audit_context_on_bounded_executor(self):
        executor = server._stream_executor()
        self.assertIsInstance(executor, concurrent.futures.ThreadPoolExecutor)
        self.assertEqual(executor._max_workers, server._STREAM_EXECUTOR_MAX_WORKERS)

        cases = [
            ("/v1/deployments/stream", "handle_deployment", {"manifest": "name: app\n"}),
            ("/v1/compose-deployments/stream", "handle_compose_deployment", {"manifest": "name: stack\n", "composeContent": "services: {}\n"}),
            ("/v1/applications/update/stream", "handle_application_update", {"name": "app"}),
        ]
        for path, handler_name, body in cases:
            with self.subTest(path=path):
                if self.audit_file.exists():
                    self.audit_file.unlink()
                observed_threads: list[str] = []

                def fake_handler(token, payload, *, progress=None, **_kwargs):
                    observed_threads.append(threading.current_thread().name)
                    server.require_token(load_state(), token, token_type="deploy")
                    if progress:
                        progress({"name": "Submit", "status": "ok", "message": "submitted"})
                    security_audit.record("nomad.job.register", job="demo")
                    return {"service": "demo"}

                with patch.object(server, handler_name, side_effect=fake_handler):
                    with TestClient(server.create_app(), base_url="https://luma.example.com") as client:
                        resp = client.post(
                            path,
                            json=body,
                            headers={"Authorization": f"Bearer {self.token}"},
                        )

                self.assertEqual(resp.status_code, 200)
                self.assertTrue(observed_threads and observed_threads[0].startswith("luma-stream"))
                lines = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
                self.assertEqual(lines[-1]["status"], "done")

                request_id = resp.headers["x-luma-request-id"]
                events = self._audit_events()
                job_events = [e for e in events if e["event"] == "nomad.job.register"]
                self.assertEqual(len(job_events), 1)
                ev = job_events[0]
                self.assertEqual(ev["requestId"], request_id)
                self.assertEqual(ev["actorKind"], "deploy")
                self.assertEqual(ev["actor"], security_audit.credential_id(self.token))
                self.assertTrue(ev["authenticated"])
                self.assertNotEqual(ev["actorKind"], "local-process")

    def test_streaming_deployment_preserves_dashboard_session_actor(self):
        def fake_deploy(token, payload, *, progress=None, **_kwargs):
            server.require_token(load_state(), token, token_type="deploy")
            security_audit.record("nomad.job.register", job="session-app")
            return {"service": "session-app"}

        with patch.object(server, "handle_deployment", side_effect=fake_deploy):
            with TestClient(server.create_app(), base_url="https://luma.example.com") as client:
                session_resp = client.post(
                    "/v1/auth/session",
                    headers={
                        "Authorization": f"Bearer {self.token}",
                        "Origin": "https://luma.example.com",
                    },
                )
                self.assertEqual(session_resp.status_code, 200, session_resp.text)
                session_id = session_resp.json()["session"]["id"]

                resp = client.post(
                    "/v1/deployments/stream",
                    json={"manifest": "name: session-app\n"},
                    headers={"Origin": "https://luma.example.com"},
                )

        self.assertEqual(resp.status_code, 200, resp.text)
        request_id = resp.headers["x-luma-request-id"]
        job_events = [e for e in self._audit_events() if e["event"] == "nomad.job.register"]
        self.assertEqual(len(job_events), 1)
        ev = job_events[0]
        self.assertEqual(ev["requestId"], request_id)
        self.assertEqual(ev["actorKind"], "session")
        self.assertEqual(ev["actor"], session_id)
        self.assertTrue(ev["authenticated"])

    def test_streaming_deployment_propagates_rbac_principal_and_audit_for_api_token_and_non_owner_session(self):
        with TestClient(server.create_app(), base_url="https://luma.example.com") as client:
            owner_headers = {"Authorization": f"Bearer {self.token}"}
            user_resp = client.post(
                "/v1/rbac/users",
                headers=owner_headers,
                json={"username": "alice", "role": "deployer", "appScopes": ["bidai-*"]},
            )
            self.assertEqual(user_resp.status_code, 200, user_resp.text)
            alice = user_resp.json()["user"]

            tok_resp = client.post(
                "/v1/rbac/tokens",
                headers=owner_headers,
                json={"name": "alice-ci", "userId": alice["id"], "role": "deployer", "appScopes": ["bidai-*"]},
            )
            self.assertEqual(tok_resp.status_code, 200, tok_resp.text)
            alice_token = tok_resp.json()["token"]
            alice_token_id = tok_resp.json()["record"]["id"]

            viewer_resp = client.post(
                "/v1/rbac/users",
                headers=owner_headers,
                json={"username": "bob", "role": "viewer", "appScopes": ["*"]},
            )
            self.assertEqual(viewer_resp.status_code, 200, viewer_resp.text)
            viewer_tok_resp = client.post(
                "/v1/rbac/tokens",
                headers=owner_headers,
                json={"name": "bob-ro", "userId": viewer_resp.json()["user"]["id"], "role": "viewer"},
            )
            self.assertEqual(viewer_tok_resp.status_code, 200, viewer_tok_resp.text)
            viewer_token = viewer_tok_resp.json()["token"]

            # External /v1/registries remains RBAC-guarded; deleted /v1/registry/* has no stale rule.
            self.assertEqual(client.get("/v1/registries", headers={"Authorization": f"Bearer {viewer_token}"}).status_code, 200)
            self.assertEqual(
                client.post(
                    "/v1/registries",
                    headers={"Authorization": f"Bearer {viewer_token}"},
                    json={"host": "ghcr.io", "username": "u", "password": "p"},
                ).status_code,
                403,
            )
            self.assertEqual(rbac.required_permissions("POST", "/v1/registry/gc"), ("cluster:security:write",))

            seen_principals: list[rbac.Principal | None] = []
            seen_threads: list[str] = []

            def fake_deploy(token, payload, *, progress=None, **_kwargs):
                seen_threads.append(threading.current_thread().name)
                # Principal ContextVar must ALREADY be propagated before require_token runs.
                seen_principals.append(rbac.current_principal())
                manifest = yaml.safe_load(str(payload.get("manifest") or "")) or {}
                app_name = str(manifest.get("name") or "")
                rbac.require_app_access(app_name)
                server.require_token(load_state(), token, token_type="deploy")
                security_audit.record("nomad.job.register", job=app_name)
                return {"service": app_name}

            with patch.object(server, "handle_deployment", side_effect=fake_deploy):
                # 1) Scoped RBAC API token on allowed app -> audit records real userId/tokenId/role
                if self.audit_file.exists():
                    self.audit_file.unlink()
                resp = client.post(
                    "/v1/deployments/stream",
                    json={"manifest": "name: bidai-api\n"},
                    headers={"Authorization": f"Bearer {alice_token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                events_out = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
                self.assertEqual(events_out[-1]["status"], "done")
                self.assertTrue(seen_threads[-1].startswith("luma-stream"))
                self.assertIsNotNone(seen_principals[-1])
                self.assertEqual(seen_principals[-1].id, alice["id"])
                self.assertEqual(seen_principals[-1].role, "deployer")
                self.assertEqual(seen_principals[-1].token_id, alice_token_id)

                req_id = resp.headers["x-luma-request-id"]
                audit_rows = self._audit_events()
                job_ev = [e for e in audit_rows if e["event"] == "nomad.job.register"][0]
                end_ev = [e for e in audit_rows if e["event"] == "request.end"][-1]
                for ev in (job_ev, end_ev):
                    self.assertEqual(ev["requestId"], req_id)
                    self.assertEqual(ev["actorKind"], "api-token")
                    self.assertEqual(ev["userId"], alice["id"])
                    self.assertEqual(ev["username"], "alice")
                    self.assertEqual(ev["role"], "deployer")
                    self.assertEqual(ev["tokenId"], alice_token_id)
                    self.assertTrue(ev["authenticated"])

                # 2) Scoped RBAC API token on out-of-scope app -> stream fails with code="forbidden"
                if self.audit_file.exists():
                    self.audit_file.unlink()
                denied = client.post(
                    "/v1/deployments/stream",
                    json={"manifest": "name: other-app\n"},
                    headers={"Authorization": f"Bearer {alice_token}"},
                )
                self.assertEqual(denied.status_code, 200, denied.text)
                denied_lines = [json.loads(line) for line in denied.text.splitlines() if line.strip()]
                self.assertEqual(denied_lines[-1]["status"], "fail")
                self.assertEqual(denied_lines[-1]["errorInfo"]["code"], "forbidden")
                self.assertFalse(any(e["event"] == "nomad.job.register" for e in self._audit_events()))

                # 3) Non-owner browser session on allowed app -> audit records real userId/role & session actor
                with database.transaction(owner="test.non_owner_session") as conn:
                    dashboard_auth._schema(conn)
                    raw_session = dashboard_auth._create_session(
                        conn,
                        method="passkey",
                        passkey_id="pk-alice-1",
                        user_agent="pytest",
                        now=time.time(),
                        user_id=alice["id"],
                    )
                if self.audit_file.exists():
                    self.audit_file.unlink()
                client.cookies.set(dashboard_auth.SESSION_COOKIE, raw_session)
                sess_resp = client.post(
                    "/v1/deployments/stream",
                    json={"manifest": "name: bidai-web\n"},
                    headers={"Origin": "https://luma.example.com"},
                )
                self.assertEqual(sess_resp.status_code, 200, sess_resp.text)
                sess_lines = [json.loads(line) for line in sess_resp.text.splitlines() if line.strip()]
                self.assertEqual(sess_lines[-1]["status"], "done")
                self.assertIsNotNone(seen_principals[-1])
                self.assertEqual(seen_principals[-1].id, alice["id"])
                self.assertEqual(seen_principals[-1].auth_kind, "session")

                sess_req_id = sess_resp.headers["x-luma-request-id"]
                sess_job = [e for e in self._audit_events() if e["event"] == "nomad.job.register"][0]
                self.assertEqual(sess_job["requestId"], sess_req_id)
                self.assertEqual(sess_job["actorKind"], "session")
                self.assertEqual(sess_job["userId"], alice["id"])
                self.assertEqual(sess_job["username"], "alice")
                self.assertEqual(sess_job["role"], "deployer")
                self.assertTrue(sess_job["authenticated"])


class BuilderAuthConsolidationTests(unittest.TestCase):
    def test_builder_auth_module_removed_and_routes_keep_lbs_prefix(self):
        pkg_root = Path(luma.__file__).resolve().parent
        self.assertFalse((pkg_root / "control" / "builder_auth.py").exists())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(
                os.environ,
                {
                    "LUMA_CONTROL_STATE_DIR": str(root / "state"),
                    "LUMA_BUILD_URL": "https://builder.luma.example.com",
                },
            ):
                state = init_state(domain="luma.example.com", cluster_id="auth-test", overwrite=True)
                token = state["deployToken"]
                with TestClient(server.create_app(), base_url="https://luma.example.com") as client:
                    login_resp = client.post(
                        "/v1/auth/session",
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Origin": "https://luma.example.com",
                        },
                    )
                    self.assertEqual(login_resp.status_code, 200, login_resp.text)

                    verifier = secrets.token_urlsafe(32)
                    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                    authz = client.post(
                        "/v1/auth/builder/authorize",
                        headers={"Origin": "https://luma.example.com"},
                        json={"challenge": challenge},
                    )
                    self.assertEqual(authz.status_code, 200, authz.text)
                    code = parse_qs(urlsplit(authz.json()["redirectUrl"]).query)["code"][0]

                    exchanged = client.post(
                        "/v1/auth/builder/exchange",
                        json={"code": code, "verifier": verifier},
                    )
                    self.assertEqual(exchanged.status_code, 200, exchanged.text)
                    session_token = exchanged.json()["token"]
                    self.assertTrue(session_token.startswith("lbs_"))

                    verified = client.post(
                        "/v1/auth/builder/verify",
                        headers={"Authorization": f"Bearer {session_token}"},
                    )
                    self.assertEqual(verified.status_code, 200, verified.text)
                    self.assertTrue(verified.json()["authenticated"])

                    logged_out = client.post(
                        "/v1/auth/builder/logout",
                        headers={"Authorization": f"Bearer {session_token}"},
                    )
                    self.assertEqual(logged_out.status_code, 200, logged_out.text)

                    after_logout = client.post(
                        "/v1/auth/builder/verify",
                        headers={"Authorization": f"Bearer {session_token}"},
                    )
                    self.assertEqual(after_logout.status_code, 401)


class CliRetirementAndCompatTests(unittest.TestCase):
    def test_hidden_deprecation_stubs_and_help_hygiene(self):
        parser = build_parser()
        top_help = parser.format_help()
        self.assertNotIn("\n  import ", top_help)
        self.assertIn("addon", top_help)
        self.assertIn("dashboard", top_help)

        deploy_out = io.StringIO()
        with patch("sys.stdout", deploy_out), self.assertRaises(SystemExit) as raised:
            parser.parse_args(["deploy", "--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("luma builder submit", deploy_out.getvalue())
        self.assertNotIn("luma import", deploy_out.getvalue())

        for argv, expected in (
            (["--no-env", "import", "acme/app"], "luma builder submit"),
            (["--no-env", "build", "retry", "build-1"], "luma builder retry"),
            (["--no-env", "build", "cancel", "build-1"], "luma builder cancel"),
        ):
            stderr = io.StringIO()
            with self.subTest(argv=argv), patch("sys.stderr", stderr):
                code = main(argv)
            self.assertEqual(code, 1)
            self.assertIn(expected, stderr.getvalue())

        # Legacy SQLite workflow recipes remain parseable by deploy_workflow.
        self.assertEqual(deploy_workflow.parse_recipe(["import", "acme/app", "--ref", "main"]).ref, "main")
        self.assertEqual(deploy_workflow.parse_recipe(["build", "retry", "build-1"]).id, "build-1")


class LegacyRegistryAndDecouplingTests(unittest.TestCase):
    def test_managed_registry_modules_and_routes_removed_but_external_and_cgnat_preserved(self):
        pkg_root = Path(luma.__file__).resolve().parent
        for rel in ("registry_management.py", "orbstack_registry.py"):
            self.assertFalse((pkg_root / rel).exists(), rel)

        # CGNAT HTTP tolerance preserved for existing live stacks (e.g. granary/metabase).
        self.assertTrue(registry_access.registry_host_allows_http({}, "100.66.177.70:5000"))
        self.assertFalse(registry_access.registry_host_allows_http({}, "ghcr.io"))
        self.assertFalse(
            registry_access.registry_host_allows_http({}, "crpi-demo.cn-beijing.personal.cr.aliyuncs.com")
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "luma.yaml"
            cfg.write_text(yaml.safe_dump({"defaults": {"stackRoot": str(root / "stacks")}}), encoding="utf-8")
            with patch.dict(
                os.environ,
                {"LUMA_CONTROL_STATE_DIR": str(root / "state"), "LUMA_CONTROL_CONFIG": str(cfg)},
            ):
                state = init_state(domain="luma.example.com", cluster_id="legacy-reg", overwrite=True)
                token = state["deployToken"]
                # Seed legacy managed-registry keys that still exist in live SQLite state.
                state["managedRegistry"] = {"host": "100.66.177.70:5000", "node": "builder"}
                state["managedRegistryTransports"] = {"100.66.177.70:5000": "http"}
                state["registryManagement"] = {"policy": {"mode": "recommend", "maxAgeDays": 7}}
                state["build"] = {
                    "registryHost": "100.66.177.70:5000",
                    "pushHost": "100.66.177.70:5000",
                    "localRegistryHost": "crpi-demo.cn-beijing.personal.cr.aliyuncs.com",
                }
                state["builderTasks"] = {"legacy-1": {"id": "legacy-1", "status": "succeeded"}}
                state["nodes"] = {
                    "worker-1": {"name": "worker-1", "region": "home", "nomadStatus": "ready"},
                }
                save_state(state)

                reloaded = load_state()
                self.assertEqual(reloaded["managedRegistry"]["host"], "100.66.177.70:5000")

                # Removed self-hosted registry HTTP routes return 404; /v1/registries works.
                with TestClient(server.create_app(), base_url="https://luma.example.com") as client:
                    headers = {"Authorization": f"Bearer {token}"}
                    for method, route in (
                        ("GET", "/v1/registry/inventory"),
                        ("GET", "/v1/registry/policy"),
                        ("POST", "/v1/registry/deletions"),
                        ("POST", "/v1/registry/gc"),
                        ("POST", "/v1/registry/serve"),
                    ):
                        resp = client.request(method, route, headers=headers, json={} if method == "POST" else None)
                        self.assertEqual(resp.status_code, 404, (method, route, resp.status_code))

                    set_resp = client.post(
                        "/v1/registries",
                        headers=headers,
                        json={"host": "ghcr.io", "username": "octo", "password": "secret"},
                    )
                    self.assertEqual(set_resp.status_code, 200)
                    list_resp = client.get("/v1/registries", headers=headers)
                    self.assertEqual(list_resp.status_code, 200)
                    self.assertTrue(any(r["host"] == "ghcr.io" for r in list_resp.json()["registries"]))
                    del_resp = client.post(
                        "/v1/registries/remove",
                        headers=headers,
                        json={"host": "ghcr.io"},
                    )
                    self.assertEqual(del_resp.status_code, 200)

                # New service deploys never mirror external images into luma-cache.
                deployed_jobs: list[str] = []
                with patch.object(server, "resolve_service_image", side_effect=lambda _cfg, svc, **_kw: (svc, {})), patch.object(
                    server, "_prepare_nomad_workload_security", side_effect=lambda _cfg, _st, job: job
                ), patch.object(
                    server, "deploy_to_nomad", side_effect=lambda _cfg, job, *_a, **_kw: deployed_jobs.append(job) or "ok"
                ), patch.object(server, "_refresh_nomad_cni_hostports_for_job", return_value={}):
                    server.handle_deployment(
                        token,
                        {
                            "manifest": "name: external-app\nimage: ghcr.io/acme/app:1\nregion: home\nnode: worker-1\nexposure: none\n",
                            "skipDns": True,
                        },
                    )
                self.assertEqual(len(deployed_jobs), 1)
                self.assertIn("ghcr.io/acme/app:1", deployed_jobs[0])
                self.assertNotIn("luma-cache", deployed_jobs[0])

    def test_nomad_upgrade_and_secret_migration_trimmed_cleanly(self):
        for kept in ("maintain_once", "run", "main", "install_supervisor", "_maintain_certificates", "_consumers", "_matches_expected_job", "inventory"):
            self.assertTrue(hasattr(nomad_upgrade, kept), kept)
        for removed in ("prepare", "reconcile_once", "_repair_rpc_transition", "_prefetch_downloads", "migration_steps"):
            self.assertFalse(hasattr(nomad_upgrade, removed), removed)

        self.assertTrue(hasattr(secret_migration, "_system_secrets"))
        for removed in ("migrate", "_upgrade_job", "_restore_history", "_retire_history"):
            self.assertFalse(hasattr(secret_migration, removed), removed)

    def test_local_build_and_prerequisites_do_not_import_agent(self):
        repo_root = Path(__file__).resolve().parents[1]
        for rel in ("luma/local_build.py", "luma/build_prerequisites.py", "luma/cli/builds.py"):
            tree = ast.parse((repo_root / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertNotIn("agent", mod.split("."), f"{rel} must not import from agent")
                    for alias in node.names:
                        self.assertNotEqual(alias.name, "agent", f"{rel} must not import agent")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn("agent", alias.name.split("."), f"{rel} must not import agent")


if __name__ == "__main__":
    unittest.main()
