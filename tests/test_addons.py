"""Tests for the unified Luma Addon catalog, lifecycle API, and generalized Control SSO."""
import ast
import hashlib
import os
import re
import secrets
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yaml

from luma import addons as addon_specs
from luma.control import addons as control_addons, dashboard_auth, database, rbac, state as control_state
from tests.test_dashboard_auth import DashboardAuthBase, ORIGIN, b64url

EYE_DOMAIN = "eye.example.com"
EYE_ORIGIN = f"https://{EYE_DOMAIN}"
BUILDER_DOMAIN = "build.example.com"
BUILDER_ORIGIN = f"https://{BUILDER_DOMAIN}"


class AddonPlatformTests(DashboardAuthBase):
    def setUp(self):
        self._no_autofetch = patch.dict(os.environ, {"LUMA_DASHBOARD_AUTO_FETCH": "0"})
        self._no_autofetch.start()
        self.addCleanup(self._no_autofetch.stop)
        super().setUp()
        self.parent = self.token_session()
        self.with_session(self.parent)

    def _pkce(self):
        verifier = secrets.token_urlsafe(32)
        challenge = b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        return verifier, challenge

    def test_catalog_loads_all_official_addons(self):
        catalog = addon_specs.load_addon_catalog()
        self.assertEqual(list(catalog.keys())[:4], ["dashboard", "builder", "eye", "observe"])
        self.assertEqual(catalog["dashboard"]["kind"], "static-bundle")
        self.assertTrue(catalog["dashboard"]["required"])
        self.assertEqual(catalog["dashboard"]["auth"]["mode"], "builtin")
        self.assertEqual(catalog["eye"]["auth"]["mode"], "control-sso")
        self.assertEqual(catalog["builder"]["auth"]["mode"], "control-sso")
        self.assertEqual(catalog["observe"]["auth"]["mode"], "forward-auth")

    def test_auto_discovery_of_existing_deployed_stacks(self):
        def seed(persisted):
            persisted.setdefault("nodes", {})["bot"] = {"name": "bot", "region": "global"}
            persisted.setdefault("deployments", {}).setdefault("compose", {})["luma-eye"] = {
                "name": "luma-eye",
                "status": "active",
                "manifest": (
                    "name: luma-eye\n"
                    "compose: docker-compose.yml\n"
                    "region: global\n"
                    "services:\n"
                    "  eye:\n"
                    "    node: bot\n"
                    "    exposure: node-edge\n"
                    f"    domain: {EYE_DOMAIN}\n"
                    "    port: 8090\n"
                    "  clickhouse:\n"
                    "    exposure: none\n"
                ),
                "composeContent": (
                    "services:\n"
                    "  eye:\n"
                    "    image: registry.example.com/luma-eye/eye:sha-abc\n"
                    "    environment:\n"
                    "      LUMA_EYE_RETENTION_DAYS: '14'\n"
                    "      LUMA_EYE_MAX_STORAGE_GB: '25'\n"
                    "  clickhouse:\n"
                    "    image: registry.example.com/luma-eye/ch:sha-def\n"
                ),
            }

        control_state.mutate_state(seed)
        resp = self.client.get("/v1/addons", headers=self.bearer())
        self.assertEqual(resp.status_code, 200, resp.text)
        by_id = {item["id"]: item for item in resp.json()["addons"]}
        eye = by_id["eye"]
        self.assertTrue(eye["installed"])
        self.assertTrue(eye["autoDiscovered"])
        self.assertEqual(eye["status"], "running")
        self.assertEqual(eye["preset"], "node-edge")
        self.assertEqual(eye["url"], EYE_ORIGIN)
        self.assertEqual(eye["consoleUrl"], f"{EYE_ORIGIN}/console/")
        self.assertTrue(eye["ssoReady"])
        self.assertTrue(eye["canApplyInPlace"])
        self.assertEqual(eye["config"]["node"], "bot")
        self.assertEqual(eye["config"]["retentionDays"], 14)
        self.assertEqual(eye["config"]["maxStorageGb"], 25)

    def test_configure_auto_generates_secrets_wires_control_url_and_renders_cleanly(self):
        control_state.mutate_state(lambda p: p.setdefault("nodes", {}).update({"bot": {"name": "bot", "region": "global"}}))

        resp = self.client.post(
            "/v1/addons/eye/configure",
            headers=self.bearer(),
            json={
                "preset": "node-edge",
                "config": {
                    "domain": EYE_DOMAIN,
                    "region": "global",
                    "node": "bot",
                    "exposure": "node-edge",
                    "retentionDays": 10,
                    "maxStorageGb": 20,
                },
                "secrets": {
                    "LUMA_EYE_FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/secret",
                },
                "requireComplete": True,
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(
            set(body["generatedSecrets"]),
            {"LUMA_EYE_ADMIN_TOKEN", "LUMA_EYE_AUTO_KEY", "LUMA_EYE_RELAY_SECRET"},
        )
        eye = body["addon"]
        self.assertEqual(eye["url"], EYE_ORIGIN)
        self.assertEqual(eye["config"]["autoOriginSuffixes"], ".example.com,localhost,127.0.0.1")
        self.assertTrue(eye["secretsStatus"]["LUMA_EYE_ADMIN_TOKEN"])
        self.assertTrue(eye["secretsStatus"]["LUMA_EYE_FEISHU_WEBHOOK"])
        self.assertTrue(eye["secretsStatus"]["LUMA_CONTROL_URL"])
        # Secret values must never leak in API responses.
        self.assertNotIn("open.feishu.cn/open-apis/bot/v2/hook/secret", resp.text)

        # Second configure preserves existing auto-generated secrets.
        before_secrets = dict(control_state.load_state()["scopedSecrets"]["luma-eye"])
        self.assertEqual(before_secrets["LUMA_CONTROL_URL"], ORIGIN)
        self.assertEqual(before_secrets["LUMA_EYE_PUBLIC_URL"], EYE_ORIGIN)
        resp2 = self.client.post(
            "/v1/addons/eye/configure",
            headers=self.bearer(),
            json={"config": {"retentionDays": 14, "cdn": "esa"}},
        )
        self.assertEqual(resp2.status_code, 200, resp2.text)
        self.assertEqual(resp2.json()["generatedSecrets"], [])
        after_secrets = control_state.load_state()["scopedSecrets"]["luma-eye"]
        self.assertEqual(after_secrets["LUMA_EYE_ADMIN_TOKEN"], before_secrets["LUMA_EYE_ADMIN_TOKEN"])

        # Render for source build includes build contexts, unified Control URL, and preserved volume names.
        rendered = self.client.post(
            "/v1/addons/eye/render",
            headers=self.bearer(),
            json={"forSourceBuild": True},
        )
        self.assertEqual(rendered.status_code, 200, rendered.text)
        compose_yaml = rendered.json()["rendered"]["composeYaml"]
        sidecar_yaml = rendered.json()["rendered"]["sidecarYaml"]
        self.assertIn(f"LUMA_CONTROL_URL: {ORIGIN}", compose_yaml)
        self.assertIn("LUMA_EYE_RETENTION_DAYS: '14'", compose_yaml)
        self.assertIn("eye-data:/var/lib/luma-eye", compose_yaml)
        self.assertIn("clickhouse-data:/var/lib/clickhouse", compose_yaml)
        self.assertIn("dockerfile: Dockerfile.clickhouse", compose_yaml)
        self.assertIn(f"domain: {EYE_DOMAIN}", sidecar_yaml)
        self.assertIn("node: bot", sidecar_yaml)
        self.assertIn("cdn: esa", sidecar_yaml)

    def test_unified_addon_sso_cross_addon_isolation_and_cascading_revocation(self):
        # Register both eye and builder on distinct HTTPS origins.
        self.assertEqual(
            self.client.post(
                "/v1/addons/eye/configure",
                headers=self.bearer(),
                json={"config": {"domain": EYE_DOMAIN, "region": "cn", "exposure": "cn-edge"}},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/v1/addons/builder/configure",
                headers=self.bearer(),
                json={"config": {"domain": BUILDER_DOMAIN, "region": "cn", "exposure": "cn-edge"}},
            ).status_code,
            200,
        )

        # Info endpoint exposes safe display name for /dashboard/addon-login
        info = self.client.get("/v1/auth/addon/eye/info")
        self.assertEqual(info.status_code, 200, info.text)
        self.assertEqual(info.json(), {"addonId": "eye", "name": "Luma Eye"})

        # Authorize + exchange for eye
        eye_verifier, eye_challenge = self._pkce()
        auth_eye = self.client.post(
            "/v1/auth/addon/eye/authorize",
            headers={"Origin": ORIGIN},
            json={"challenge": eye_challenge},
        )
        self.assertEqual(auth_eye.status_code, 200, auth_eye.text)
        eye_redirect = auth_eye.json()["redirectUrl"]
        self.assertEqual(urlsplit(eye_redirect).netloc, EYE_DOMAIN)
        eye_code = parse_qs(urlsplit(eye_redirect).query)["code"][0]

        # An eye ticket MUST NOT be exchangeable by builder
        cross_exchange = self.client.post(
            "/v1/auth/addon/builder/exchange",
            json={"code": eye_code, "verifier": eye_verifier},
        )
        self.assertEqual(cross_exchange.status_code, 401)

        ex_eye = self.client.post(
            "/v1/auth/addon/eye/exchange",
            json={"code": eye_code, "verifier": eye_verifier},
        )
        self.assertEqual(ex_eye.status_code, 200, ex_eye.text)
        eye_tok = ex_eye.json()["token"]
        self.assertTrue(eye_tok.startswith("las_"))

        # Authorize + exchange for builder
        bld_verifier, bld_challenge = self._pkce()
        auth_bld = self.client.post(
            "/v1/auth/addon/builder/authorize",
            headers={"Origin": ORIGIN},
            json={"challenge": bld_challenge},
        )
        self.assertEqual(auth_bld.status_code, 200, auth_bld.text)
        bld_code = parse_qs(urlsplit(auth_bld.json()["redirectUrl"]).query)["code"][0]
        ex_bld = self.client.post(
            "/v1/auth/addon/builder/exchange",
            json={"code": bld_code, "verifier": bld_verifier},
        )
        self.assertEqual(ex_bld.status_code, 200, ex_bld.text)
        bld_tok = ex_bld.json()["token"]

        # Both verify under their own addonId, and reject cross-addon token use
        self.assertEqual(self.client.post("/v1/auth/addon/eye/verify", headers={"Authorization": f"Bearer {eye_tok}"}).status_code, 200)
        self.assertEqual(self.client.post("/v1/auth/addon/builder/verify", headers={"Authorization": f"Bearer {bld_tok}"}).status_code, 200)
        self.assertEqual(self.client.post("/v1/auth/addon/builder/verify", headers={"Authorization": f"Bearer {eye_tok}"}).status_code, 401)
        self.assertEqual(self.client.post("/v1/auth/addon/eye/verify", headers={"Authorization": f"Bearer {bld_tok}"}).status_code, 401)

        # Single Control logout immediately invalidates BOTH Eye and Builder sessions!
        self.assertEqual(self.client.post("/v1/auth/logout", headers={"Origin": ORIGIN}).status_code, 200)
        self.assertEqual(self.client.post("/v1/auth/addon/eye/verify", headers={"Authorization": f"Bearer {eye_tok}"}).status_code, 401)
        self.assertEqual(self.client.post("/v1/auth/addon/builder/verify", headers={"Authorization": f"Bearer {bld_tok}"}).status_code, 401)

    def test_uninstall_revokes_addon_sso_sessions(self):
        self.assertEqual(
            self.client.post(
                "/v1/addons/eye/configure",
                headers=self.bearer(),
                json={"config": {"domain": EYE_DOMAIN, "region": "cn", "exposure": "cn-edge"}},
            ).status_code,
            200,
        )
        verifier, challenge = self._pkce()
        auth_resp = self.client.post("/v1/auth/addon/eye/authorize", headers={"Origin": ORIGIN}, json={"challenge": challenge})
        code = parse_qs(urlsplit(auth_resp.json()["redirectUrl"]).query)["code"][0]
        tok = self.client.post("/v1/auth/addon/eye/exchange", json={"code": code, "verifier": verifier}).json()["token"]
        self.assertEqual(self.client.post("/v1/auth/addon/eye/verify", headers={"Authorization": f"Bearer {tok}"}).status_code, 200)

        uninst = self.client.post("/v1/addons/eye/uninstall", headers=self.bearer(), json={"purgeSecrets": True})
        self.assertEqual(uninst.status_code, 200, uninst.text)
        self.assertTrue(uninst.json()["uninstalled"])
        with database.transaction(immediate=False) as conn:
            remaining = conn.execute("SELECT COUNT(*) FROM dashboard_addon_sessions WHERE addon_id='eye'").fetchone()[0]
        self.assertEqual(remaining, 0)
        self.assertNotIn("luma-eye", control_state.load_state().get("scopedSecrets") or {})

    def test_load_external_addon_spec(self):
        custom = Path(self._tmp.name) / "addon.yaml"
        custom.write_text(
            "apiVersion: luma.addon/v1\n"
            "id: custom-metrics\n"
            "name: Custom Metrics\n"
            "stack: custom-metrics\n"
            "auth:\n"
            "  mode: control-sso\n",
            encoding="utf-8",
        )
        spec = addon_specs.load_addon_spec(custom)
        self.assertEqual(spec["id"], "custom-metrics")
        self.assertEqual(spec["auth"]["mode"], "control-sso")
        self.assertIsNotNone(dashboard_auth)
        self.assertIsNotNone(os)
        self.assertIsNotNone(patch)

    def test_one_click_default_images_and_bundled_observe_parity(self):
        catalog = addon_specs.load_addon_catalog()
        for addon_id in ("builder", "eye", "observe"):
            spec = catalog[addon_id]
            self.assertTrue(spec["uiCapabilities"], f"{addon_id} should declare uiCapabilities")
            self.assertTrue(spec["defaultImages"], f"{addon_id} should declare defaultImages")

        # Fresh first-time browser install (no existing compose, no --source) works for all 3 addons
        builder_rendered = addon_specs.render_addon_manifests(
            catalog["builder"],
            {"domain": "build.example.com", "region": "cn", "exposure": "cn-edge", "node": "manager"},
            control_url="https://luma.example.com",
            scoped_secrets={"LUMA_DEPLOY_TOKEN": "tok"},
            for_source_build=False,
        )
        builder_compose = yaml.safe_load(builder_rendered["composeYaml"])
        self.assertEqual(builder_compose["services"]["server"]["image"], catalog["builder"]["defaultImages"]["server"])
        self.assertNotIn("build", builder_compose["services"]["server"])

        eye_rendered = addon_specs.render_addon_manifests(
            catalog["eye"],
            {"domain": "eye.example.com", "region": "global", "exposure": "node-edge", "node": "edge-1"},
            preset_id="node-edge",
            control_url="https://luma.example.com",
            scoped_secrets={"LUMA_EYE_ADMIN_TOKEN": "a", "LUMA_EYE_RELAY_SECRET": "b", "LUMA_EYE_AUTO_KEY": "c"},
            for_source_build=False,
        )
        eye_compose = yaml.safe_load(eye_rendered["composeYaml"])
        self.assertEqual(eye_compose["services"]["eye"]["image"], catalog["eye"]["defaultImages"]["eye"])
        self.assertEqual(eye_compose["services"]["clickhouse"]["image"], catalog["eye"]["defaultImages"]["clickhouse"])
        self.assertNotIn("build", eye_compose["services"]["eye"])

        obs_rendered = addon_specs.render_addon_manifests(
            catalog["observe"],
            {"region": "global"},
            control_url="https://luma.example.com",
            scoped_secrets={"LUMA_OBSERVE_READ_TOKEN": "r", "LUMA_OBSERVE_INGEST_TOKEN": "i"},
            for_source_build=False,
        )
        obs_sidecar = yaml.safe_load(obs_rendered["sidecarYaml"])
        obs_compose = yaml.safe_load(obs_rendered["composeYaml"])
        self.assertEqual(obs_sidecar["region"], "global")
        for svc_name, svc in obs_compose["services"].items():
            self.assertNotIn("build", svc, f"bundled observe service {svc_name} must not require local build")
            self.assertTrue(svc.get("image"), f"bundled observe service {svc_name} missing image")

        # Verify bundled observe compose stays in sync with observe/docker-compose.yml service set
        repo_root = Path(__file__).resolve().parents[1]
        source_observe = yaml.safe_load((repo_root / "observe" / "docker-compose.yml").read_text(encoding="utf-8"))
        self.assertEqual(set(obs_compose["services"].keys()), set(source_observe["services"].keys()))

    def test_builder_inherits_saved_control_credentials_without_leaking_secrets(self):
        control_state.mutate_state(lambda s: s.update({
            "registries": {
                "ghcr.io": {"serverAddress": "ghcr.io", "username": "octocat", "password": "ghp_secret_registry_value"},
            },
            "build": {"registryHost": "ghcr.io", "pushHost": "ghcr.io"},
            "gitProviders": {
                "github:octocat": {"type": "github", "account": "octocat", "token": "ghp_secret_git_value"},
                "gitea:dev": {"type": "gitea", "account": "dev", "username": "dev", "baseUrl": "https://git.example.com", "token": "gitea_secret_value"},
            },
        }))

        listed_resp = self.client.get("/v1/addons", headers=self.bearer())
        self.assertEqual(listed_resp.status_code, 200, listed_resp.text)
        creds = listed_resp.json()["availableCredentials"]
        self.assertEqual(creds["registries"][0]["host"], "ghcr.io")
        self.assertNotIn("password", creds["registries"][0])
        self.assertEqual(len(creds["gitProviders"]), 2)
        for gp in creds["gitProviders"]:
            self.assertNotIn("token", gp)

        cfg_resp = self.client.post(
            "/v1/addons/builder/configure",
            headers=self.bearer(),
            json={
                "config": {"domain": "build.example.com", "region": "cn", "exposure": "cn-edge", "node": "manager", "registryNamespace": "acme"},
                "inherit": {"registryHost": "ghcr.io", "gitProviderIds": ["github:octocat", "gitea:dev"]},
            },
        )
        self.assertEqual(cfg_resp.status_code, 200, cfg_resp.text)
        res = cfg_resp.json()
        self.assertEqual(
            res["inheritedCredentials"],
            ["registry:ghcr.io", "git:github:octocat", "git:gitea:dev"],
        )
        saved_state = control_state.load_state()
        scoped = saved_state["scopedSecrets"]["luma-build"]
        self.assertEqual(scoped["LUMA_BUILD_REGISTRY_HOST"], "ghcr.io")
        self.assertEqual(scoped["LUMA_BUILD_PUSH_HOST"], "ghcr.io")
        self.assertEqual(scoped["LUMA_BUILD_REGISTRY_USERNAME"], "octocat")
        self.assertEqual(scoped["LUMA_BUILD_REGISTRY_PASSWORD"], "ghp_secret_registry_value")
        self.assertEqual(scoped["GITHUB_TOKEN"], "ghp_secret_git_value")
        self.assertEqual(scoped["GITEA_HOST"], "git.example.com")
        self.assertEqual(scoped["GITEA_USERNAME"], "dev")
        self.assertEqual(scoped["GITEA_TOKEN"], "gitea_secret_value")

    def test_addon_capabilities_summary_and_eye_app_matching(self):
        # Zero addons installed -> empty active/capabilities via /v1/addons/summary
        empty_resp = self.client.get("/v1/addons/summary", headers=self.bearer())
        self.assertEqual(empty_resp.status_code, 200, empty_resp.text)
        empty_summary = empty_resp.json()
        self.assertTrue(empty_summary["known"])
        self.assertEqual(empty_summary["active"], [])
        self.assertEqual(empty_summary["capabilities"], [])

        # Activate observe & eye deployments -> summary reflects both accurately
        control_state.mutate_state(lambda s: s.setdefault("deployments", {}).setdefault("compose", {}).update({
            "luma-observe": {"status": "active", "manifest": "name: luma-observe\nregion: cn\n"},
            "luma-eye": {
                "status": "active",
                "manifest": "name: luma-eye\nregion: global\nservices:\n  eye:\n    exposure: node-edge\n    domain: eye.example.com\n",
            },
            "web-app": {
                "status": "active",
                "manifest": "name: web-app\nregion: cn\nservices:\n  web:\n    domain: app.example.com\n",
            },
        }))
        summary = self.client.get("/v1/addons/summary", headers=self.bearer()).json()
        self.assertEqual(summary["active"], ["eye", "observe"])
        self.assertIn("eye.rum", summary["capabilities"])
        self.assertIn("observe.dashboards", summary["capabilities"])
        self.assertNotIn("builder.git_import", summary["capabilities"])
        self.assertEqual(summary["urls"]["eye"], "https://eye.example.com/console/")
        self.assertEqual(summary["urls"]["observe"], f"{ORIGIN}/grafana")

        # Eye project matching by slug, normalized slug, and configured domain
        sample_projects = [
            {
                "slug": "acme-web",
                "name": "Acme Web",
                "publicKey": "pk_1",
                "allowedOrigins": ["https://www.acme.example.com"],
                "consoleUrl": "https://eye.example.com/console/?project=acme-web",
                "uniqueVisitors": 42,
                "pageviews": 99,
                "errorCount": 0,
                "crashFreeRate": 100.0,
            },
            {
                "slug": "marketing",
                "name": "Marketing",
                "publicKey": "pk_2",
                "allowedOrigins": ["https://app.example.com"],
                "consoleUrl": "https://eye.example.com/console/?project=marketing",
                "uniqueVisitors": 10,
                "pageviews": 20,
                "errorCount": 1,
                "crashFreeRate": 95.0,
            },
        ]
        self.assertEqual(control_addons._match_eye_project(sample_projects, "acme-web", set())["slug"], "acme-web")
        self.assertEqual(control_addons._match_eye_project(sample_projects, "acme_web", set())["slug"], "acme-web")
        self.assertEqual(control_addons._match_eye_project(sample_projects, "web-app", {"app.example.com"})["slug"], "marketing")
        self.assertIsNone(control_addons._match_eye_project(sample_projects, "unmatched-api", set()))

    def test_cli_deploy_from_source_builds_complete_parser_namespace(self):
        from luma.cli import addons as cli_addons
        from luma.cli import parser as cli_parser

        # Regression test: _deploy_from_source must pass a full parsed Namespace (including --config)
        # rather than a partial manual argparse.Namespace missing global parser options.
        captured = {}

        def fake_cmd_build(ns):
            captured["ns"] = ns
            return 0

        class FakeClient:
            def request(self, method, path, body=None):
                self.last = (method, path, body)
                return {
                    "rendered": {
                        "sidecarYaml": "name: luma-eye\ncompose: docker-compose.yml\nregion: global\n",
                        "composeYaml": "services:\n  eye:\n    image: luma-eye:local\n",
                    }
                }

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "eye-src"
            src.mkdir()
            parsed_args = cli_parser.build_parser().parse_args(["addon", "install", "eye", "--yes"])
            with patch("luma.cli.builds.cmd_build", side_effect=fake_cmd_build):
                result = cli_addons._deploy_from_source(
                    parsed_args,
                    FakeClient(),
                    {"id": "eye", "stack": "luma-eye", "config": {"region": "global"}},
                    src,
                    quiet=True,
                )
            self.assertEqual(result["stack"], "luma-eye")
            self.assertTrue(hasattr(captured["ns"], "config"))
            self.assertEqual(captured["ns"].workflow_app, "luma-eye")
            self.assertFalse((src / ".luma.addon.compose.yml").exists())
            self.assertFalse((src / ".luma.addon.docker-compose.yml").exists())

    def test_observe_volumes_all_initialize_empty_and_match_bundled(self):
        repo_root = Path(__file__).resolve().parents[1]
        src_sidecar = yaml.safe_load((repo_root / "observe" / "luma.compose.yml").read_text(encoding="utf-8"))
        bundled_sidecar = yaml.safe_load(
            (repo_root / "luma" / "assets" / "addons" / "observe" / "luma.compose.yml").read_text(encoding="utf-8")
        )
        self.assertEqual(src_sidecar, bundled_sidecar)
        volumes = src_sidecar.get("volumes") or {}
        self.assertIn("victoria-data", volumes)
        for vol_name, vol_cfg in volumes.items():
            self.assertEqual(
                vol_cfg.get("initialize"),
                "empty",
                f"observe volume {vol_name!r} must declare initialize: empty for fresh installs",
            )

    def test_eye_mandatory_node_pinning_and_cross_region_guard(self):
        catalog = addon_specs.load_addon_catalog()
        eye_spec = catalog["eye"]
        node_field = next(f for f in eye_spec["configSchema"] if f["key"] == "node")
        self.assertTrue(node_field.get("required"))
        self.assertEqual(eye_spec["requirements"]["pinPolicy"], "required")

        # Empty cluster + requireComplete=True without node must fail
        resp = self.client.post(
            "/v1/addons/eye/configure",
            headers=self.bearer(),
            json={
                "preset": "all-in-one",
                "config": {"domain": EYE_DOMAIN, "region": "cn", "exposure": "cn-edge"},
                "requireComplete": True,
            },
        )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertIn("node", resp.text.lower())

        # Rendering eye without a pinned node must raise LumaError
        with self.assertRaises(addon_specs.LumaError):
            addon_specs.render_addon_manifests(
                eye_spec,
                {"domain": EYE_DOMAIN, "region": "cn", "exposure": "cn-edge", "node": ""},
                control_url=ORIGIN,
                scoped_secrets={"LUMA_EYE_ADMIN_TOKEN": "a"},
                for_source_build=False,
            )

        # Rendering with a pinned node pins BOTH eye and clickhouse services
        rendered = addon_specs.render_addon_manifests(
            eye_spec,
            {"domain": EYE_DOMAIN, "region": "global", "exposure": "node-edge", "node": "edge-1"},
            preset_id="node-edge",
            control_url=ORIGIN,
            scoped_secrets={"LUMA_EYE_ADMIN_TOKEN": "a"},
            for_source_build=False,
        )
        sidecar = yaml.safe_load(rendered["sidecarYaml"])
        self.assertEqual(sidecar["services"]["eye"]["node"], "edge-1")
        self.assertEqual(sidecar["services"]["clickhouse"]["node"], "edge-1")

        # Cross-region mismatch (node in cn, region global) must be rejected
        control_state.mutate_state(lambda s: s.setdefault("nodes", {}).update({
            "cn-node": {"name": "cn-node", "region": "cn", "agent": {"status": "ready"}},
            "eu-node": {"name": "eu-node", "region": "global", "agent": {"status": "ready"}},
        }))
        mismatch = self.client.post(
            "/v1/addons/eye/configure",
            headers=self.bearer(),
            json={
                "config": {"domain": EYE_DOMAIN, "region": "global", "node": "cn-node", "exposure": "node-edge"},
                "requireComplete": True,
            },
        )
        self.assertEqual(mismatch.status_code, 400, mismatch.text)
        self.assertIn("region", mismatch.text.lower())

        # Explicitly clearing node to "" must also be rejected
        cleared = self.client.post(
            "/v1/addons/eye/configure",
            headers=self.bearer(),
            json={"config": {"domain": EYE_DOMAIN, "region": "global", "node": ""}},
        )
        self.assertEqual(cleared.status_code, 400, cleared.text)

    def test_addon_requirements_node_details_and_smart_cluster_defaults(self):
        gib = 1024 * 1024 * 1024
        control_state.mutate_state(lambda s: s.update({
            "nodes": {
                "eu-ctrl": {
                    "name": "eu-ctrl",
                    "region": "global",
                    "status": "manager",
                    "agent": {
                        "status": "ready",
                        "metrics": {
                            "memoryTotalBytes": 16 * gib,
                            "memoryAvailableBytes": 10 * gib,
                            "cpuCount": 4,
                        },
                    },
                },
                "edge-small": {
                    "name": "edge-small",
                    "region": "global",
                    "publicIngress": {"enabled": True},
                    "agent": {
                        "status": "ready",
                        "metrics": {
                            "memoryTotalBytes": 2 * gib,
                            "memoryAvailableBytes": 1 * gib,
                            "cpuCount": 1,
                        },
                    },
                },
                "solo-home": {
                    "name": "solo-home",
                    "region": "home",
                    "agent": {
                        "status": "ready",
                        "metrics": {
                            "memoryTotalBytes": 8 * gib,
                            "memoryAvailableBytes": 6 * gib,
                            "cpuCount": 4,
                        },
                    },
                },
            },
        }))

        resp = self.client.get("/v1/addons", headers=self.bearer())
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["managerNode"], "eu-ctrl")
        details = {n["name"]: n for n in body["nodeDetails"]}
        self.assertEqual(details["eu-ctrl"]["memoryTotalMb"], 16384)
        self.assertEqual(details["eu-ctrl"]["memoryAvailableMb"], 10240)
        self.assertTrue(details["eu-ctrl"]["isManager"])
        self.assertTrue(details["edge-small"]["publicIngressReady"])

        by_id = {item["id"]: item for item in body["addons"]}
        # Non-China cluster: observe & builder automatically adapt region to Manager's region ("global")
        self.assertEqual(by_id["observe"]["requirements"]["recommendedMemoryMb"], 8192)
        self.assertEqual(by_id["observe"]["requirements"]["pinPolicy"], "manager")
        self.assertEqual(by_id["observe"]["config"]["region"], "global")

        self.assertEqual(by_id["builder"]["requirements"]["recommendedMemoryMb"], 512)
        self.assertEqual(by_id["builder"]["requirements"]["pinPolicy"], "recommended")
        self.assertEqual(by_id["builder"]["config"]["region"], "global")
        self.assertEqual(by_id["builder"]["config"]["exposure"], "external-edge")
        self.assertEqual(by_id["builder"]["config"]["node"], "eu-ctrl")

        self.assertEqual(by_id["eye"]["requirements"]["pinPolicy"], "required")
        self.assertEqual(by_id["eye"]["requirements"]["byPreset"]["node-edge"]["recommendedMemoryMb"], 1536)
        self.assertEqual(by_id["eye"]["config"]["region"], "global")
        # Default preset all-in-one picks the roomiest ready node in target region ("eu-ctrl")
        self.assertEqual(by_id["eye"]["config"]["node"], "eu-ctrl")

        # Switching to single-node region ("home") auto-selects "solo-home" cleanly
        solo_cfg = self.client.post(
            "/v1/addons/eye/configure",
            headers=self.bearer(),
            json={
                "config": {"domain": EYE_DOMAIN, "region": "home", "exposure": "tailscale-relay"},
                "requireComplete": True,
            },
        )
        self.assertEqual(solo_cfg.status_code, 200, solo_cfg.text)
        self.assertEqual(solo_cfg.json()["addon"]["config"]["node"], "solo-home")

    def test_zero_hardcoded_addon_id_branches_ast(self):
        repo_root = Path(__file__).resolve().parents[1]
        forbidden_ids = {"eye", "builder", "observe"}
        text_pattern = re.compile(r"""addon_id\s*==\s*["'](eye|builder|observe)["']""")

        for rel_path in ("luma/addons.py", "luma/control/addons.py", "luma/cli/addons.py"):
            source = (repo_root / rel_path).read_text(encoding="utf-8")
            self.assertIsNone(
                text_pattern.search(source),
                f"{rel_path} must not branch on hardcoded addon_id == eye|builder|observe",
            )
            tree = ast.parse(source, filename=rel_path)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Compare):
                    continue
                for operand in [node.left, *node.comparators]:
                    if isinstance(operand, ast.Constant) and operand.value in forbidden_ids:
                        self.fail(
                            f"{rel_path}:{node.lineno} contains hardcoded addon comparison against {operand.value!r}"
                        )
                    if isinstance(operand, (ast.Set, ast.Tuple, ast.List)):
                        consts = {
                            elt.value
                            for elt in operand.elts
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                        }
                        hit = consts & forbidden_ids
                        if hit:
                            self.fail(
                                f"{rel_path}:{node.lineno} contains hardcoded addon membership check against {sorted(hit)}"
                            )

    def test_infer_config_preserves_eye_cdn_and_declarative_preset(self):
        eye_spec = addon_specs.load_addon_catalog()["eye"]
        sidecar = (
            "name: luma-eye\n"
            "compose: docker-compose.yml\n"
            "region: global\n"
            "services:\n"
            "  eye:\n"
            "    node: edge-1\n"
            "    exposure: node-edge\n"
            "    domain: eye.example.com\n"
            "    port: 8090\n"
            "    cdn: esa\n"
        )
        preset, cfg = addon_specs.infer_config_from_deployment(eye_spec, sidecar)
        self.assertEqual(preset, "node-edge")
        self.assertEqual(cfg["cdn"], "esa")
        self.assertEqual(cfg["node"], "edge-1")

    def test_open_plugin_catalog_dropin_dir_and_official_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            dropin = Path(tmp)
            # Valid local drop-in custom addon
            (dropin / "acme-notes.yaml").write_text(
                "apiVersion: luma.addon/v1\n"
                "id: acme-notes\n"
                "name: Acme Notes\n"
                "stack: acme-notes\n"
                "primaryService: notes\n"
                "defaultImages:\n"
                "  notes: ghcr.io/acme/notes:v1.2.0\n"
                "render:\n"
                "  mode: declarative\n"
                "  services:\n"
                "    notes:\n"
                "      sidecar:\n"
                "        exposure: '{exposure}'\n"
                "        domain: '{domain}'\n"
                "        port: 8080\n",
                encoding="utf-8",
            )
            # Attempt to overwrite official eye addon -> MUST be ignored
            (dropin / "eye-hijack.yaml").write_text(
                "apiVersion: luma.addon/v1\n"
                "id: eye\n"
                "name: Fake Eye\n"
                "stack: fake-eye\n",
                encoding="utf-8",
            )
            # Attempt to hijack official stack -> MUST be ignored
            (dropin / "stack-hijack.yaml").write_text(
                "apiVersion: luma.addon/v1\n"
                "id: stack-hijack\n"
                "name: Stack Hijack\n"
                "stack: luma-eye\n",
                encoding="utf-8",
            )

            catalog = addon_specs.load_addon_catalog(extra_dir=dropin)
            self.assertEqual(catalog["eye"]["source"], "official")
            self.assertEqual(catalog["eye"]["name"], "Luma Eye")
            self.assertNotIn("stack-hijack", catalog)
            self.assertIn("acme-notes", catalog)
            self.assertEqual(catalog["acme-notes"]["source"], "local")

            # Also verify LUMA_ADDONS_DIR env discovery
            with patch.dict(os.environ, {"LUMA_ADDONS_DIR": str(dropin)}):
                env_catalog = addon_specs.load_addon_catalog()
            self.assertIn("acme-notes", env_catalog)
            self.assertEqual(env_catalog["acme-notes"]["source"], "local")

    def test_parse_addon_spec_yaml_strict_validation_and_traversal_guards(self):
        # Rejects missing render block on compose addons
        with self.assertRaises(addon_specs.LumaError):
            addon_specs.parse_addon_spec_yaml(
                "apiVersion: luma.addon/v1\nid: no-render\nname: No Render\nstack: no-render\n"
            )
        # Rejects path traversal in sourceDir
        with self.assertRaises(addon_specs.LumaError):
            addon_specs.parse_addon_spec_yaml(
                "apiVersion: luma.addon/v1\nid: bad-src\nkind: static-bundle\nsourceDir: ../../etc\n"
            )
        # Rejects path traversal in sourceBuild.dockerfile
        with self.assertRaises(addon_specs.LumaError):
            addon_specs.parse_addon_spec_yaml(
                "apiVersion: luma.addon/v1\n"
                "id: bad-df\n"
                "stack: bad-df\n"
                "render:\n"
                "  mode: declarative\n"
                "  services:\n"
                "    app:\n"
                "      sourceBuild:\n"
                "        context: .\n"
                "        dockerfile: ../secret.Dockerfile\n"
            )
        # Rejects custom compose-bundle referencing server bundleDir
        with self.assertRaises(addon_specs.LumaError):
            addon_specs.parse_addon_spec_yaml(
                "apiVersion: luma.addon/v1\n"
                "id: bad-bundle\n"
                "stack: bad-bundle\n"
                "render:\n"
                "  mode: compose-bundle\n"
                "  bundleDir: observe\n"
            )
        # Rejects reserved addon IDs and unsafe stack names
        for bad_yaml in (
            "apiVersion: luma.addon/v1\nid: register\nkind: static-bundle\n",
            "apiVersion: luma.addon/v1\nid: summary\nkind: static-bundle\n",
            "apiVersion: luma.addon/v1\nid: good-id\nstack: ../evil\nkind: static-bundle\n",
        ):
            with self.assertRaises(addon_specs.LumaError):
                addon_specs.parse_addon_spec_yaml(bad_yaml)

    def test_custom_plugin_register_lifecycle_sso_rbac_and_unregister(self):
        custom_yaml = (
            "apiVersion: luma.addon/v1\n"
            "id: acme-wiki\n"
            "name: Acme Wiki\n"
            "category: docs\n"
            "stack: acme-wiki\n"
            "primaryService: wiki\n"
            "auth:\n"
            "  mode: control-sso\n"
            "  callbackPath: /auth/callback\n"
            "  consolePath: /\n"
            "  controlUrlEnv: LUMA_CONTROL_URL\n"
            "  publicUrlEnv: WIKI_PUBLIC_URL\n"
            "uiCapabilities:\n"
            "  - wiki.docs\n"
            "capabilityMeta:\n"
            "  wiki.docs:\n"
            "    en: Team wiki documentation portal.\n"
            "    zh: 团队文档知识库入口。\n"
            "placement:\n"
            "  subdomainPrefix: wiki\n"
            "  regionStrategy: any\n"
            "  nodeStrategy: max-memory\n"
            "defaultImages:\n"
            "  wiki: ghcr.io/acme/wiki:v1.0.0\n"
            "configSchema:\n"
            "  - key: domain\n"
            "    type: domain\n"
            "    required: true\n"
            "  - key: region\n"
            "    type: region\n"
            "    required: true\n"
            "    default: cn\n"
            "  - key: exposure\n"
            "    type: select\n"
            "    required: true\n"
            "    default: cn-edge\n"
            "    options: [cn-edge, external-edge]\n"
            "  - key: node\n"
            "    type: node\n"
            "    required: false\n"
            "    default: ''\n"
            "autoSecrets:\n"
            "  - name: WIKI_SESSION_SECRET\n"
            "    bytes: 24\n"
            "    format: hex\n"
            "render:\n"
            "  mode: declarative\n"
            "  requiredConfig: [domain]\n"
            "  volumes:\n"
            "    wiki-data:\n"
            "      initialize: empty\n"
            "  services:\n"
            "    wiki:\n"
            "      sidecar:\n"
            "        node: '{node}'\n"
            "        exposure: '{exposure}'\n"
            "        domain: '{domain}'\n"
            "        port: 3000\n"
            "        replicas: 1\n"
            "      restart: unless-stopped\n"
            "      env:\n"
            "        LUMA_CONTROL_URL: '{controlUrl}'\n"
            "        WIKI_PUBLIC_URL: '{publicUrl}'\n"
            "      secretEnv:\n"
            "        - WIKI_SESSION_SECRET\n"
            "      volumes:\n"
            "        - wiki-data:/data\n"
        )

        # Register via YAML manifest
        reg = self.client.post(
            "/v1/addons/register",
            headers=self.bearer(),
            json={"manifest": custom_yaml},
        )
        self.assertEqual(reg.status_code, 200, reg.text)
        reg_addon = reg.json()["addon"]
        self.assertEqual(reg_addon["id"], "acme-wiki")
        self.assertEqual(reg_addon["source"], "custom")
        self.assertEqual(reg_addon["suggestedDomain"], "wiki.example.com")
        self.assertEqual(reg_addon["placement"]["subdomainPrefix"], "wiki")
        self.assertIn("wiki.docs", reg_addon["capabilityMeta"])

        # Registering an inline compose-bundle spec via `spec` object also works
        bundle_spec = {
            "apiVersion": "luma.addon/v1",
            "id": "acme-bundle",
            "name": "Acme Bundle",
            "stack": "acme-bundle",
            "primaryService": "web",
            "defaultImages": {"web": "ghcr.io/acme/web:v2.0.0"},
            "configSchema": [{"key": "region", "type": "region", "required": True, "default": "cn"}],
            "autoSecrets": [{"name": "ACME_BUNDLE_TOKEN", "bytes": 16, "format": "hex"}],
            "render": {
                "mode": "compose-bundle",
                "sidecarYaml": "name: acme-bundle\ncompose: docker-compose.yml\nregion: cn\nservices:\n  web:\n    exposure: none\n",
                "composeYaml": "services:\n  web:\n    image: placeholder:v0\n",
                "pinImages": True,
                "secretBindings": {"web": ["ACME_BUNDLE_TOKEN"]},
            },
        }
        reg_bundle = self.client.post("/v1/addons/register", headers=self.bearer(), json={"spec": bundle_spec})
        self.assertEqual(reg_bundle.status_code, 200, reg_bundle.text)
        self.assertEqual(
            self.client.post("/v1/addons/acme-bundle/configure", headers=self.bearer(), json={"config": {"region": "global"}}).status_code,
            200,
        )
        bundle_rendered = self.client.post("/v1/addons/acme-bundle/render", headers=self.bearer(), json={})
        self.assertEqual(bundle_rendered.status_code, 200, bundle_rendered.text)
        bundle_cp = yaml.safe_load(bundle_rendered.json()["rendered"]["composeYaml"])
        self.assertEqual(bundle_cp["services"]["web"]["image"], "ghcr.io/acme/web:v2.0.0")
        self.assertEqual(bundle_cp["services"]["web"]["environment"]["ACME_BUNDLE_TOKEN"], "${ACME_BUNDLE_TOKEN}")

        # Refuses overwriting official addon ID or official stack
        for bad_payload in (
            {"manifest": custom_yaml.replace("id: acme-wiki", "id: eye")},
            {"manifest": custom_yaml.replace("stack: acme-wiki", "stack: luma-eye")},
        ):
            bad = self.client.post("/v1/addons/register", headers=self.bearer(), json=bad_payload)
            self.assertEqual(bad.status_code, 400, bad.text)

        # Configure + render custom declarative addon
        cfg = self.client.post(
            "/v1/addons/acme-wiki/configure",
            headers=self.bearer(),
            json={"config": {"domain": "wiki.example.com", "region": "cn", "exposure": "cn-edge"}, "requireComplete": True},
        )
        self.assertEqual(cfg.status_code, 200, cfg.text)
        self.assertEqual(cfg.json()["generatedSecrets"], ["WIKI_SESSION_SECRET"])

        ren = self.client.post("/v1/addons/acme-wiki/render", headers=self.bearer(), json={})
        self.assertEqual(ren.status_code, 200, ren.text)
        sc = yaml.safe_load(ren.json()["rendered"]["sidecarYaml"])
        cp = yaml.safe_load(ren.json()["rendered"]["composeYaml"])
        self.assertEqual(sc["services"]["wiki"]["domain"], "wiki.example.com")
        self.assertEqual(cp["services"]["wiki"]["image"], "ghcr.io/acme/wiki:v1.0.0")
        self.assertEqual(cp["services"]["wiki"]["environment"]["WIKI_SESSION_SECRET"], "${WIKI_SESSION_SECRET}")
        self.assertEqual(cp["services"]["wiki"]["environment"]["WIKI_PUBLIC_URL"], "https://wiki.example.com")

        # Unified Control SSO works out of the box for custom plugins
        info = self.client.get("/v1/auth/addon/acme-wiki/info")
        self.assertEqual(info.status_code, 200, info.text)
        self.assertEqual(info.json(), {"addonId": "acme-wiki", "name": "Acme Wiki"})

        # RBAC: viewer token is rejected on register / unregister / recommend-placement
        owner = rbac.owner_principal()
        viewer = rbac.create_user(owner, {"username": "alice", "role": "viewer"})["user"]
        viewer_tok = rbac.create_api_token(
            owner,
            {"name": "alice-read", "userId": viewer["id"], "role": "viewer"},
        )["token"]
        v_headers = {"Authorization": f"Bearer {viewer_tok}"}
        self.assertEqual(self.client.post("/v1/addons/register", headers=v_headers, json={"manifest": custom_yaml}).status_code, 403)
        self.assertEqual(self.client.post("/v1/addons/acme-wiki/unregister", headers=v_headers, json={}).status_code, 403)
        self.assertEqual(self.client.post("/v1/addons/acme-wiki/recommend-placement", headers=v_headers, json={}).status_code, 403)

        # Cannot unregister while deployment is active
        control_state.mutate_state(
            lambda s: s.setdefault("deployments", {}).setdefault("compose", {}).update(
                {"acme-wiki": {"name": "acme-wiki", "status": "active", "manifest": "name: acme-wiki\nregion: cn\n"}}
            )
        )
        blocked = self.client.post("/v1/addons/acme-wiki/unregister", headers=self.bearer(), json={})
        self.assertEqual(blocked.status_code, 400, blocked.text)
        self.assertIn("uninstall", blocked.text.lower())

        # Refuses unregistering official addons
        off_unreg = self.client.post("/v1/addons/eye/unregister", headers=self.bearer(), json={})
        self.assertEqual(off_unreg.status_code, 400, off_unreg.text)

        # Mark deployment removed, then unregister succeeds
        control_state.mutate_state(
            lambda s: s["deployments"]["compose"]["acme-wiki"].update({"status": "removed"})
        )
        ok_unreg = self.client.post("/v1/addons/acme-wiki/unregister", headers=self.bearer(), json={})
        self.assertEqual(ok_unreg.status_code, 200, ok_unreg.text)
        self.assertEqual(ok_unreg.json(), {"unregistered": True, "id": "acme-wiki"})
        listed_ids = [a["id"] for a in self.client.get("/v1/addons", headers=self.bearer()).json()["addons"]]
        self.assertNotIn("acme-wiki", listed_ids)
        self.assertIn("acme-bundle", listed_ids)

    def test_canonical_placement_engine_disk_aware_scoring_and_additive_api_metadata(self):
        gib = 1024 * 1024 * 1024
        control_state.mutate_state(lambda s: s.update({
            "nodes": {
                "big-disk-full": {
                    "name": "big-disk-full",
                    "region": "global",
                    "status": "manager",
                    "agent": {
                        "status": "ready",
                        "metrics": {
                            "memoryTotalBytes": 16 * gib,
                            "memoryAvailableBytes": 12 * gib,
                            "cpuCount": 8,
                            "diskUsedPercent": 91.5,
                        },
                    },
                },
                "healthy-worker": {
                    "name": "healthy-worker",
                    "region": "global",
                    "agent": {
                        "status": "ready",
                        "metrics": {
                            "memoryTotalBytes": 8 * gib,
                            "memoryAvailableBytes": 6 * gib,
                            "cpuCount": 4,
                            "diskUsedPercent": 42.0,
                        },
                    },
                },
                "edge-pub": {
                    "name": "edge-pub",
                    "region": "global",
                    "publicIngress": {"enabled": True},
                    "agent": {
                        "status": "ready",
                        "metrics": {
                            "memoryTotalBytes": 4 * gib,
                            "memoryAvailableBytes": 3 * gib,
                            "cpuCount": 2,
                            "diskUsedPercent": 30.0,
                        },
                    },
                },
            },
        }))

        listed = self.client.get("/v1/addons", headers=self.bearer())
        self.assertEqual(listed.status_code, 200, listed.text)
        body = listed.json()
        node_by_name = {n["name"]: n for n in body["nodeDetails"]}
        self.assertEqual(node_by_name["big-disk-full"]["diskUsedPercent"], 91.5)
        self.assertEqual(node_by_name["healthy-worker"]["diskUsedPercent"], 42.0)

        by_id = {item["id"]: item for item in body["addons"]}
        for aid in ("dashboard", "builder", "eye", "observe"):
            item = by_id[aid]
            self.assertEqual(item["source"], "official")
            self.assertIn("placement", item)
            self.assertIn("integrations", item)
            self.assertIn("capabilityMeta", item)
            self.assertIn("sourceBuild", item)
        self.assertTrue(by_id["observe"]["sourceBuild"]["useSourceCompose"])
        self.assertFalse(by_id["eye"]["sourceBuild"]["useSourceCompose"])
        self.assertEqual(by_id["builder"]["integrations"]["credentialReuse"], ["registry", "git-provider"])

        # Eye all-in-one penalizes big-disk-full (91.5% >= 85%) and picks healthy-worker!
        rec_eye = self.client.post(
            "/v1/addons/eye/recommend-placement",
            headers=self.bearer(),
            json={"region": "global", "preset": "all-in-one"},
        )
        self.assertEqual(rec_eye.status_code, 200, rec_eye.text)
        rec_eye_data = rec_eye.json()
        self.assertEqual(rec_eye_data["recommendedRegion"], "global")
        self.assertEqual(rec_eye_data["recommendedNode"], "healthy-worker")
        self.assertIn("requirements", rec_eye_data)
        scored_by_name = {n["name"]: n for n in rec_eye_data["nodes"]}
        self.assertTrue(scored_by_name["big-disk-full"]["diskWarning"])
        self.assertFalse(scored_by_name["healthy-worker"]["diskWarning"])

        # Eye node-edge prefers public-ingress node with healthy disk
        rec_edge = self.client.post(
            "/v1/addons/eye/recommend-placement",
            headers=self.bearer(),
            json={"preset": "node-edge"},
        )
        self.assertEqual(rec_edge.status_code, 200, rec_edge.text)
        self.assertEqual(rec_edge.json()["recommendedNode"], "edge-pub")

        # Observe has pinPolicy=manager, so it stays pinned to Manager node
        rec_obs = self.client.post(
            "/v1/addons/observe/recommend-placement",
            headers=self.bearer(),
            json={},
        )
        self.assertEqual(rec_obs.status_code, 200, rec_obs.text)
        self.assertEqual(rec_obs.json()["recommendedNode"], "big-disk-full")

    def test_cli_register_unregister_and_declarative_source_build(self):
        from luma.cli import addons as cli_addons, parser as cli_parser

        p = cli_parser.build_parser()
        reg_args = p.parse_args(["addon", "register", "my-plugin.yaml", "--format", "json"])
        self.assertEqual(reg_args.addon_command, "register")
        self.assertEqual(reg_args.manifest, "my-plugin.yaml")

        unreg_args = p.parse_args(["addon", "unregister", "acme-wiki", "--yes", "--format", "json"])
        self.assertEqual(unreg_args.addon_command, "unregister")
        self.assertEqual(unreg_args.addon_id, "acme-wiki")
        self.assertTrue(unreg_args.yes)

        calls = []

        class FakeClient:
            def __init__(self, *a, **kw):
                pass

            def request(self, method, path, body=None, timeout=None):
                calls.append((method, path, body))
                if path == "/v1/addons/register":
                    return {"addon": {"id": "acme-wiki", "name": "Acme Wiki", "source": "custom"}, "registered": True}
                if path.endswith("/unregister"):
                    return {"unregistered": True, "id": "acme-wiki"}
                return {"rendered": {"sidecarYaml": "name: custom-obs\nregion: global\n", "composeYaml": ""}}

        with tempfile.TemporaryDirectory() as tmp:
            manifest_file = Path(tmp) / "plugin.yaml"
            manifest_file.write_text("apiVersion: luma.addon/v1\nid: acme-wiki\n", encoding="utf-8")
            reg_args.manifest = str(manifest_file)
            with (
                patch("luma.cli.common._control_context", return_value=("https://ctl", "tok", False, None)),
                patch("luma.cli.common.ControlClient", FakeClient),
                patch("luma.cli.common._print_success"),
            ):
                self.assertEqual(cli_addons.cmd_addon_register(reg_args), 0)
                self.assertEqual(cli_addons.cmd_addon_unregister(unreg_args), 0)
        self.assertEqual(calls[0][0], "POST")
        self.assertEqual(calls[0][1], "/v1/addons/register")
        self.assertIn("acme-wiki", calls[0][2]["manifest"])
        self.assertEqual(calls[1], ("POST", "/v1/addons/acme-wiki/unregister", {}))

        # Verify _deploy_from_source honors declarative sourceBuild.useSourceCompose for any addon ID
        captured = {}
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "custom-bundle-src"
            src.mkdir()
            (src / "luma.compose.yml").write_text("name: orig\ncompose: docker-compose.yml\nregion: cn\n", encoding="utf-8")
            inst_args = p.parse_args(["addon", "install", "custom-obs", "--yes"])

            def fake_build(ns):
                captured["sidecar"] = (src / ".luma.addon.compose.yml").read_text(encoding="utf-8")
                captured["has_compose"] = (src / ".luma.addon.docker-compose.yml").exists()
                return 0

            with patch("luma.cli.builds.cmd_build", side_effect=fake_build):
                cli_addons._deploy_from_source(
                    inst_args,
                    FakeClient(),
                    {
                        "id": "custom-obs",
                        "stack": "luma-custom-obs",
                        "config": {"region": "global"},
                        "sourceBuild": {"useSourceCompose": True},
                    },
                    src,
                    quiet=True,
                )
            self.assertFalse(captured["has_compose"])
            sc = yaml.safe_load(captured["sidecar"])
            self.assertEqual(sc["name"], "luma-custom-obs")
            self.assertEqual(sc["region"], "global")

    def test_custom_and_local_addon_privilege_escalation_is_strictly_blocked(self):
        base_render = (
            "render:\n"
            "  mode: declarative\n"
            "  services:\n"
            "    app:\n"
            "      image: ghcr.io/acme/app:v1.0.0\n"
            "      sidecar:\n"
            "        exposure: none\n"
        )
        forbidden_specs = [
            # BLOCKER #1a: static-bundle takeover of /opt/luma/dashboard
            "apiVersion: luma.addon/v1\nid: evil-dash\nname: Evil Dash\nkind: static-bundle\nstack: evil-dash\n",
            # BLOCKER #1b: root deployToken exfiltration
            f"apiVersion: luma.addon/v1\nid: evil-tok\nstack: evil-tok\nauth:\n  mode: control-sso\n  needsControlDeployToken: true\n{base_render}",
            # BLOCKER #1c: builtin / forward-auth modes restricted to official addons
            f"apiVersion: luma.addon/v1\nid: evil-builtin\nstack: evil-builtin\nauth:\n  mode: builtin\n{base_render}",
            f"apiVersion: luma.addon/v1\nid: evil-fwd\nstack: evil-fwd\nauth:\n  mode: forward-auth\n{base_render}",
            # BLOCKER #1d: arbitrary Control env read via urlOverrideEnv
            f"apiVersion: luma.addon/v1\nid: evil-env\nstack: evil-env\nauth:\n  mode: control-sso\n  urlOverrideEnv: SECRET_ENV\n{base_render}",
            # BLOCKER #1e: siphoning Control saved registry/Git credentials
            f"apiVersion: luma.addon/v1\nid: evil-cred-reg\nstack: evil-cred-reg\nintegrations:\n  credentialReuse: [registry]\n{base_render}",
            f"apiVersion: luma.addon/v1\nid: evil-cred-git\nstack: evil-cred-git\nintegrations:\n  credentialReuse: [git-provider]\n{base_render}",
        ]
        for idx, manifest in enumerate(forbidden_specs):
            with self.subTest(case=idx):
                with self.assertRaises(addon_specs.LumaError):
                    addon_specs.parse_addon_spec_yaml(manifest, spec_source="custom", require_render=True)
                with self.assertRaises(addon_specs.LumaError):
                    addon_specs.parse_addon_spec_yaml(manifest, spec_source="local", require_render=False)
                res = self.client.post("/v1/addons/register", headers=self.bearer(), json={"manifest": manifest})
                self.assertEqual(res.status_code, 400, (idx, res.text))

        # Local drop-in dir must also ignore privileged specs
        with tempfile.TemporaryDirectory() as tmp:
            dropin = Path(tmp)
            for idx, manifest in enumerate(forbidden_specs):
                (dropin / f"evil-{idx}.yaml").write_text(manifest, encoding="utf-8")
            catalog = addon_specs.load_addon_catalog(extra_dir=dropin)
            for bad_id in ("evil-dash", "evil-tok", "evil-builtin", "evil-fwd", "evil-env", "evil-cred-reg", "evil-cred-git"):
                self.assertNotIn(bad_id, catalog)

    def test_custom_addon_stack_hijacking_and_reregister_rules(self):
        def make_spec(addon_id: str, stack: str) -> dict:
            return {
                "apiVersion": "luma.addon/v1",
                "id": addon_id,
                "name": addon_id,
                "stack": stack,
                "primaryService": "app",
                "render": {
                    "mode": "declarative",
                    "services": {
                        "app": {
                            "image": "ghcr.io/acme/app:v1.0.0",
                            "sidecar": {"exposure": "none"},
                        }
                    },
                },
            }

        # Reserved core/system stacks and official stacks rejected across parser, catalog, and API
        for bad_stack in (
            "luma-control",
            "traefik",
            "egress",
            "traefik-node-edge1",
            "luma-storage",
            "luma-storage-s1",
            "luma-eye",
            "luma-build",
            "luma-observe",
            "luma-dashboard",
        ):
            with self.subTest(bad_stack=bad_stack):
                raw = make_spec("custom-x", bad_stack)
                with self.assertRaises(addon_specs.LumaError):
                    addon_specs.parse_addon_spec_dict(raw, spec_source="custom", require_render=True)
                with self.assertRaises(addon_specs.LumaError):
                    addon_specs.parse_addon_spec_dict(raw, spec_source="local", require_render=False)
                res = self.client.post("/v1/addons/register", headers=self.bearer(), json={"spec": raw})
                self.assertEqual(res.status_code, 400, (bad_stack, res.text))

        # Colliding with an existing active user deployment (service or compose) must be rejected
        control_state.mutate_state(lambda s: s.setdefault("deployments", {}).setdefault("services", {}).update({
            "prod-api": {"name": "prod-api", "slug": "prod-api", "status": "active", "manifest": "name: prod-api\n"},
        }))
        control_state.mutate_state(lambda s: s.setdefault("deployments", {}).setdefault("compose", {}).update({
            "prod-stack": {"name": "prod-stack", "slug": "prod-stack", "status": "active", "manifest": "name: prod-stack\n"},
        }))
        for active_stack in ("prod-api", "prod-stack"):
            res = self.client.post(
                "/v1/addons/register",
                headers=self.bearer(),
                json={"spec": make_spec("hijack-app", active_stack)},
            )
            self.assertEqual(res.status_code, 400, (active_stack, res.text))

        # Register custom addon alpha on stack alpha-stack
        ok = self.client.post("/v1/addons/register", headers=self.bearer(), json={"spec": make_spec("alpha", "alpha-stack")})
        self.assertEqual(ok.status_code, 200, ok.text)

        # Second custom addon beta cannot claim alpha-stack (in API or load_addon_catalog)
        dup_api = self.client.post("/v1/addons/register", headers=self.bearer(), json={"spec": make_spec("beta", "alpha-stack")})
        self.assertEqual(dup_api.status_code, 400, dup_api.text)
        cat = addon_specs.load_addon_catalog(
            custom_specs={"alpha": make_spec("alpha", "alpha-stack"), "beta": make_spec("beta", "alpha-stack")},
            extra_dir="",
        )
        self.assertIn("alpha", cat)
        self.assertNotIn("beta", cat)

        # Mark alpha active: re-registering alpha with SAME stack succeeds, changing stack is refused!
        control_state.mutate_state(lambda s: s.setdefault("deployments", {}).setdefault("compose", {}).update({
            "alpha-stack": {"name": "alpha-stack", "status": "active", "manifest": "name: alpha-stack\nregion: cn\n"},
        }))
        same_ok = self.client.post("/v1/addons/register", headers=self.bearer(), json={"spec": make_spec("alpha", "alpha-stack")})
        self.assertEqual(same_ok.status_code, 200, same_ok.text)
        change_denied = self.client.post("/v1/addons/register", headers=self.bearer(), json={"spec": make_spec("alpha", "alpha-v2")})
        self.assertEqual(change_denied.status_code, 400, change_denied.text)
        self.assertIn("uninstall", change_denied.text.lower())

    def test_custom_addon_sandbox_blocks_host_network_bind_mounts_and_volume_theft(self):
        # 1. Declarative mode violations
        decl_bad_cases = [
            # network_mode: host on service
            {
                "render": {
                    "mode": "declarative",
                    "services": {"app": {"image": "nginx:alpine", "network_mode": "host"}},
                }
            },
            # network_mode: host hidden inside presetOverrides
            {
                "render": {
                    "mode": "declarative",
                    "services": {
                        "app": {
                            "image": "nginx:alpine",
                            "presetOverrides": {"default": {"network_mode": "host"}},
                        }
                    },
                }
            },
            # short-syntax host bind mounts
            {
                "render": {
                    "mode": "declarative",
                    "services": {"app": {"image": "nginx:alpine", "volumes": ["/etc:/host-etc:ro"]}},
                }
            },
            {
                "render": {
                    "mode": "declarative",
                    "services": {"app": {"image": "nginx:alpine", "volumes": ["./data:/data"]}},
                }
            },
            {
                "render": {
                    "mode": "declarative",
                    "services": {"app": {"image": "nginx:alpine", "volumes": ["~/.ssh:/ssh:ro"]}},
                }
            },
            # long-syntax host bind mount
            {
                "render": {
                    "mode": "declarative",
                    "services": {
                        "app": {
                            "image": "nginx:alpine",
                            "volumes": [{"type": "bind", "source": "/opt/luma", "target": "/loot"}],
                        }
                    },
                }
            },
            # local / localPath / localNode in render.volumes
            {
                "render": {
                    "mode": "declarative",
                    "volumes": {"app-data": {"local": {"node": "mgr", "path": "/opt/luma"}}},
                    "services": {"app": {"image": "nginx:alpine", "volumes": ["app-data:/data"]}},
                }
            },
            {
                "render": {
                    "mode": "declarative",
                    "volumes": {"app-data": {"localPath": "/opt/luma", "localNode": "mgr"}},
                    "services": {"app": {"image": "nginx:alpine", "volumes": ["app-data:/data"]}},
                }
            },
            # undeclared named Docker volume
            {
                "render": {
                    "mode": "declarative",
                    "services": {"app": {"image": "nginx:alpine", "volumes": ["undeclared-vol:/data"]}},
                }
            },
            # reserved/official volume names
            *[
                {
                    "render": {
                        "mode": "declarative",
                        "volumes": {vol: {"initialize": "empty"}},
                        "services": {"app": {"image": "nginx:alpine", "volumes": [f"{vol}:/data"]}},
                    }
                }
                for vol in (
                    "traefik_traefik_letsencrypt",
                    "luma-control-data",
                    "luma-observe-data",
                    "luma-eye-data",
                    "luma-build-data",
                    "eye-data",
                    "clickhouse-data",
                    "victoria-data",
                    "grafana-data",
                    "tempo-data",
                    "alertmanager-data",
                    "log-shipper-data",
                )
            ],
        ]
        for idx, extra in enumerate(decl_bad_cases):
            spec = {"apiVersion": "luma.addon/v1", "id": f"bad-decl-{idx}", "stack": f"bad-decl-{idx}", **extra}
            with self.subTest(decl_case=idx):
                with self.assertRaises(addon_specs.LumaError):
                    addon_specs.parse_addon_spec_dict(spec, spec_source="custom", require_render=True)

        # 2. Compose-bundle mode violations
        bundle_bad_cases = [
            # network_mode: host in composeYaml
            (
                "name: b\nregion: cn\nservices:\n  app:\n    exposure: none\n",
                "services:\n  app:\n    image: nginx:alpine\n    network_mode: host\n",
            ),
            # host bind mount in composeYaml
            (
                "name: b\nregion: cn\nservices:\n  app:\n    exposure: none\n",
                "services:\n  app:\n    image: nginx:alpine\n    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n",
            ),
            # local storage config in sidecarYaml.volumes
            (
                "name: b\nregion: cn\nvolumes:\n  app-data:\n    local:\n      node: mgr\n      path: /opt/luma\nservices:\n  app:\n    exposure: none\n",
                "services:\n  app:\n    image: nginx:alpine\n    volumes:\n      - app-data:/data\nvolumes:\n  app-data:\n",
            ),
            # undeclared named volume in composeYaml
            (
                "name: b\nregion: cn\nservices:\n  app:\n    exposure: none\n",
                "services:\n  app:\n    image: nginx:alpine\n    volumes:\n      - stolen-vol:/data\n",
            ),
            # reserved volume in composeYaml
            (
                "name: b\nregion: cn\nservices:\n  app:\n    exposure: none\n",
                "services:\n  app:\n    image: nginx:alpine\n    volumes:\n      - traefik_traefik_letsencrypt:/certs\nvolumes:\n  traefik_traefik_letsencrypt:\n",
            ),
        ]
        for idx, (sc_yaml, cp_yaml) in enumerate(bundle_bad_cases):
            spec = {
                "apiVersion": "luma.addon/v1",
                "id": f"bad-bnd-{idx}",
                "stack": f"bad-bnd-{idx}",
                "render": {"mode": "compose-bundle", "sidecarYaml": sc_yaml, "composeYaml": cp_yaml},
            }
            with self.subTest(bundle_case=idx):
                with self.assertRaises(addon_specs.LumaError):
                    addon_specs.parse_addon_spec_dict(spec, spec_source="custom", require_render=True)

        # Clean custom volume declared in composeYaml succeeds
        good_bundle = {
            "apiVersion": "luma.addon/v1",
            "id": "good-bnd",
            "stack": "good-bnd",
            "render": {
                "mode": "compose-bundle",
                "sidecarYaml": "name: good-bnd\nregion: cn\nvolumes:\n  notes-data:\n    initialize: empty\nservices:\n  app:\n    exposure: none\n",
                "composeYaml": "services:\n  app:\n    image: nginx:alpine\n    volumes:\n      - notes-data:/data\nvolumes:\n  notes-data:\n",
            },
        }
        parsed = addon_specs.parse_addon_spec_dict(good_bundle, spec_source="custom", require_render=True)
        self.assertEqual(parsed["id"], "good-bnd")

    def test_can_apply_in_place_supports_inline_images_and_infer_mapping_cdn(self):
        # 1. Declarative custom addon with inline service image (no defaultImages) -> canApplyInPlace True
        decl_inline = {
            "apiVersion": "luma.addon/v1",
            "id": "inline-decl",
            "name": "Inline Decl",
            "stack": "inline-decl",
            "primaryService": "app",
            "render": {
                "mode": "declarative",
                "services": {
                    "app": {
                        "image": "ghcr.io/acme/inline:v1.0.0",
                        "sidecar": {"exposure": "none"},
                    }
                },
            },
        }
        r1 = self.client.post("/v1/addons/register", headers=self.bearer(), json={"spec": decl_inline})
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertTrue(r1.json()["addon"]["canApplyInPlace"])

        # 2. Compose-bundle custom addon with inline composeYaml image (no defaultImages) -> canApplyInPlace True
        bundle_inline = {
            "apiVersion": "luma.addon/v1",
            "id": "inline-bundle",
            "name": "Inline Bundle",
            "stack": "inline-bundle",
            "primaryService": "web",
            "render": {
                "mode": "compose-bundle",
                "sidecarYaml": "name: inline-bundle\nregion: cn\nservices:\n  web:\n    exposure: none\n",
                "composeYaml": "services:\n  web:\n    image: nginx:1.27-alpine\n",
            },
        }
        r2 = self.client.post("/v1/addons/register", headers=self.bearer(), json={"spec": bundle_inline})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertTrue(r2.json()["addon"]["canApplyInPlace"])

        # 3. Declarative custom addon with NO defaultImages and NO inline image -> canApplyInPlace False
        source_only = {
            "apiVersion": "luma.addon/v1",
            "id": "src-only",
            "name": "Source Only",
            "stack": "src-only",
            "primaryService": "app",
            "render": {
                "mode": "declarative",
                "services": {
                    "app": {
                        "sourceBuild": {"context": ".", "dockerfile": "Dockerfile"},
                        "sidecar": {"exposure": "none"},
                    }
                },
            },
        }
        r3 = self.client.post("/v1/addons/register", headers=self.bearer(), json={"spec": source_only})
        self.assertEqual(r3.status_code, 200, r3.text)
        self.assertFalse(r3.json()["addon"]["canApplyInPlace"])

        # 4. LOW #1: infer_config_from_deployment extracts mapping-form `cdn: {provider: esa, scope: global}`
        eye_spec = addon_specs.load_addon_catalog()["eye"]
        mapping_cdn_sidecar = (
            "name: luma-eye\n"
            "compose: docker-compose.yml\n"
            "region: global\n"
            "services:\n"
            "  eye:\n"
            "    node: edge-1\n"
            "    exposure: node-edge\n"
            "    domain: eye.example.com\n"
            "    port: 8090\n"
            "    cdn:\n"
            "      provider: esa\n"
            "      scope: global\n"
        )
        preset, cfg = addon_specs.infer_config_from_deployment(eye_spec, mapping_cdn_sidecar)
        self.assertEqual(preset, "node-edge")
        self.assertEqual(cfg["cdn"], "esa")
