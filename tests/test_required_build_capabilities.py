from __future__ import annotations

import contextlib
import io
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from luma.build_capabilities import REQUIRED_BUILD_CAPABILITY, normalize_build_capabilities
from luma.cli import build_parser
from luma.cli.builds import cmd_import
from luma.control.workflows import handle_workflow_check
from luma.control import server
from luma.control.client import ControlClient
from luma.deploy_workflow import comparison_fields, make_recipe, validate_recipe
from luma.errors import LumaError

CAPABILITY = "repository-build-inputs-v1"
NATIVE = "native-arm-build-v1"


def builder_state(capabilities=None):
    return {
        "build": {"defaultNode": "builder", "registryHost": "registry.internal:5000"},
        "nodes": {"builder": {"name": "builder", "region": "home", "agent": {
            "status": "ready", "os": "linux", "capabilities": capabilities if capabilities is not None else ["docker-build", CAPABILITY, NATIVE],
        }}},
    }


class BuildCapabilityClientTests(unittest.TestCase):
    def test_cli_flag_is_repeatable_and_body_is_canonical(self):
        args = build_parser().parse_args(["import", "acme/web", "--require-build-capability", CAPABILITY,
                                          "--require-build-capability", CAPABILITY])
        self.assertEqual(args.require_build_capabilities, [CAPABILITY, CAPABILITY])
        self.assertEqual(ControlClient._build_body(vars(args))["requireBuildCapabilities"], [CAPABILITY])
        self.assertNotIn("requireBuildCapabilities", ControlClient._build_body({}))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(["build", "local", ".", "--require-build-capability", CAPABILITY])

    def test_request_shape_rejects_coercion_and_unbounded_names(self):
        for raw in (CAPABILITY, {CAPABILITY: True}, [None], [True], [""], [" two"], ["Upper"], ["x" * 97], ["x"] * 33):
            with self.subTest(raw=raw), self.assertRaises(LumaError):
                normalize_build_capabilities(raw)

    def test_control_health_gate_prevents_both_request_and_stream(self):
        for operation in ("build_deploy", "build_deploy_events", "retry_build"):
            client = ControlClient("https://control.example.com", "test")
            with patch.object(client, "health", return_value={"capabilities": []}), patch.object(client, "request") as request, patch.object(client, "stream") as stream:
                with self.assertRaisesRegex(LumaError, "update the manager"):
                    getattr(client, operation)(*( ["build-1"] if operation == "retry_build" else []), require_build_capabilities=[CAPABILITY])
                request.assert_not_called()
                stream.assert_not_called()

    def test_upgraded_client_transmits_requirements_to_control(self):
        client = ControlClient("https://control.example.com", "test")
        with patch.object(client, "health", return_value={"capabilities": [REQUIRED_BUILD_CAPABILITY]}), patch.object(client, "_with_build_queue", side_effect=lambda body: body), patch.object(client, "request") as request:
            client.build_deploy(repo_url="https://github.com/acme/web.git", require_build_capabilities=[CAPABILITY])
            self.assertEqual(request.call_args.args[2]["requireBuildCapabilities"], [CAPABILITY])

    def test_external_manifest_requires_manager_support_without_an_explicit_flag(self):
        manifest = "name: web\nregion: home\nbuild:\n  target: worker\n"
        client = ControlClient("https://control.example.com", "test")
        with patch.object(client, "health", return_value={"capabilities": []}), patch.object(client, "request") as request, patch.object(client, "stream") as stream:
            for operation in (client.build_deploy, client.build_deploy_events):
                with self.assertRaisesRegex(LumaError, "update the manager"):
                    operation(repo_url="https://github.com/acme/web.git", manifest=manifest)
            request.assert_not_called()
            stream.assert_not_called()
        body = ControlClient._build_body({"manifest": manifest})
        self.assertEqual(body["requireBuildCapabilities"], [CAPABILITY])
        args = build_parser().parse_args(["--no-env", "import", "acme/web", "--manifest", "local.yml"])
        self.assertEqual(comparison_fields(make_recipe(args))["require_build_capabilities"], [CAPABILITY])

    def test_preflight_reuses_control_default_and_requires_literal_ready(self):
        client = ControlClient("https://control.example.com", "test")
        build = {"defaultNode": "builder", "nodes": [{"name": "builder", "ready": True, "storageCapabilities": [CAPABILITY]}]}
        with patch.object(client, "health", return_value={"capabilities": [REQUIRED_BUILD_CAPABILITY]}), patch.object(client, "status", return_value={"build": build}):
            self.assertEqual(client.check_build_capabilities(required=[CAPABILITY]), {"buildNode": "builder", "buildCapabilities": [CAPABILITY]})
            build["nodes"][0]["storageCapabilities"] = []
            with self.assertRaisesRegex(LumaError, CAPABILITY):
                client.check_build_capabilities(required=[CAPABILITY])
            build["nodes"][0]["ready"] = "true"
            with self.assertRaisesRegex(LumaError, "not declared and ready"):
                client.check_build_capabilities(required=[CAPABILITY])
            with self.assertRaisesRegex(LumaError, "not declared and ready"):
                client.check_build_capabilities(required=[CAPABILITY], build_node="other")

    def test_health_advertises_requirement_enforcement(self):
        client = TestClient(server.create_app())
        try:
            self.assertIn(REQUIRED_BUILD_CAPABILITY, client.get("/v1/health").json()["capabilities"])
        finally:
            client.close()

    def test_workflow_records_compares_and_retries_requirements(self):
        args = build_parser().parse_args(["--no-env", "import", "acme/web", "--require-build-capability", CAPABILITY])
        recipe = validate_recipe(make_recipe(args))
        self.assertEqual(comparison_fields(recipe)["require_build_capabilities"], [CAPABILITY])
        old = make_recipe(build_parser().parse_args(["--no-env", "import", "acme/web"]))
        self.assertNotIn("require_build_capabilities", comparison_fields(old))
        retry_args = build_parser().parse_args(["--no-env", "build", "retry", "build-1"])
        retry_args._workflow_retry_run = {"request": {"repoUrl": "https://github.com/acme/web.git", "requireBuildCapabilities": [CAPABILITY]}}
        retry = validate_recipe(make_recipe(retry_args))
        self.assertEqual(comparison_fields(retry)["require_build_capabilities"], [CAPABILITY])


    def test_workflow_dropping_requirement_needs_approval_but_first_record_does_not(self):
        before = make_recipe(build_parser().parse_args(["--no-env", "import", "acme/web", "--require-build-capability", CAPABILITY]))
        after = make_recipe(build_parser().parse_args(["--no-env", "import", "acme/web"]))
        state = {"deploymentWorkflows": {"web": {"name": "web", "recipe": before, "repoKey": "github.com/acme/web"}}}
        with patch("luma.control.workflows.load_state", return_value=state), patch("luma.control.workflows.require_token"):
            check = handle_workflow_check("test", {"recipe": after, "selector": {"name": "web"}})
            self.assertEqual(check["status"], "confirmation-required")
            self.assertIn({"field": "require_build_capabilities", "previous": [CAPABILITY], "requested": None}, check["differences"])
            state["deploymentWorkflows"] = {}
            self.assertEqual(handle_workflow_check("test", {"recipe": before})["status"], "unrecorded")

    def test_cli_import_returns_retirement_error_without_calling_control(self):
        args = build_parser().parse_args(["--no-env", "import", "acme/web", "--require-build-capability", CAPABILITY, "--format", "json"])
        with self.assertRaisesRegex(LumaError, "luma builder submit"):
            cmd_import(args)


class BuildCapabilityControlTests(unittest.TestCase):
    def setUp(self):
        self.state = builder_state()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name, kwargs in {
            "load_state": {"return_value": self.state},
            "load_auth_state": {"return_value": self.state},
            "load_entity": {"side_effect": lambda kind, identifier: self.state.get(kind, {}).get(identifier)},
            "require_token": {}, "_reject_control_maintenance": {}, "_apply_state_secrets": {},
            "load_config": {}, "_build_proxy_for_request": {"return_value": ""},
            "_target_build_platform_inventory": {"return_value": {"byNode": {}, "byRegion": {}}},
            "_create_build_run": {"return_value": "build-test"},
            "_build_run_cancel_requested": {"return_value": False}, "_append_build_run_event": {},
            "_complete_build_run": {},
        }.items():
            self.stack.enter_context(patch.object(server, name, **kwargs))
        self.body = {"repoUrl": "https://github.com/acme/web.git", "requireBuildCapabilities": [CAPABILITY]}

    def test_legacy_remote_build_and_retry_return_retirement_error(self):
        with self.assertRaisesRegex(LumaError, "Legacy built-in remote build queue has been retired"):
            server.handle_build_deploy("test", self.body)
        with self.assertRaisesRegex(LumaError, "Legacy built-in remote build queue has been retired"):
            server.handle_build_run_retry("test", "build-1", {"requireBuildCapabilities": []})

    def test_local_request_does_not_silently_accept_remote_requirement(self):
        with self.assertRaisesRegex(LumaError, "only for remote"):
            server.handle_local_build_prepare("test", self.body)


if __name__ == "__main__":
    unittest.main()
