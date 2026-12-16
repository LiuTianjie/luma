from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from luma import docker_build
from luma.cli import build_parser
from luma.build_capabilities import NATIVE_ARM_BUILD_CAPABILITY as NATIVE, native_arm_build_platform
from luma.control import server as srv
from luma.control.state import init_state, load_state, save_state
from luma.errors import LumaError
from luma.deploy_workflow import comparison_fields, make_recipe, validate_recipe


class NativeBuildDockerTests(unittest.TestCase):
    def test_native_check_uses_docker_engine_not_emulated_buildx_platforms(self):
        with patch.object(docker_build.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="linux/aarch64\n")):
            docker_build._verify_native_build_platform("docker", "linux/arm64")
        with patch.object(docker_build.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="linux/x86_64\n")):
            with self.assertRaisesRegex(LumaError, "requires Docker engine linux/arm64"):
                docker_build._verify_native_build_platform("docker", "linux/arm64")

    def test_arm_build_cannot_start_on_an_emulating_builder_even_without_a_native_hint(self):
        for platform in ("linux/arm64", "linux/amd64,linux/arm64", "linux/arm64/v8"):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                responses = [
                    SimpleNamespace(returncode=0, stdout="Driver: docker-container\nEndpoint: amd64-context\nPlatforms: linux/arm64, linux/amd64\n"),
                    SimpleNamespace(returncode=0, stdout="linux/x86_64\n"),
                ]
                with patch.object(docker_build.subprocess, "run", side_effect=responses) as run, patch.object(docker_build, "_run_process_streaming") as build:
                    with self.assertRaisesRegex(LumaError, "ARM builds cannot use emulation"):
                        docker_build._docker_buildx_build(docker="docker", builder="custom", docker_config=root,
                            push_host="registry:5000", registry_host="registry:5000", repo="test/app", sha="test",
                            context_dir=root, dockerfile_path=root / "Dockerfile", platform=platform, proxy="", build_timeout=60)
                    self.assertEqual(run.call_args.args[0][:3], ["docker", "--context", "amd64-context"])
                    build.assert_not_called()

    def test_native_worker_allows_mixed_build_and_unknown_or_emulating_workers_are_rejected(self):
        for driver, endpoints, rejected in (("docker-container", ["arm"], False),
                                            ("docker-container", ["arm", "amd"], True),
                                            ("remote", ["arm"], True)):
            with self.subTest(driver=driver, endpoints=endpoints):
                def run(command, **_kwargs):
                    if "inspect" in command:
                        text = f"Driver: {driver}\n" + "".join(f"Endpoint: {endpoint}\n" for endpoint in endpoints)
                    else:
                        text = "linux/aarch64" if command[2] == "arm" else "linux/x86_64"
                    return SimpleNamespace(returncode=0, stdout=text)
                with patch.object(docker_build.subprocess, "run", side_effect=run):
                    if rejected:
                        with self.assertRaises(LumaError):
                            docker_build._verify_native_arm_builder("docker", "custom", "linux/arm64")
                    else:
                        docker_build._verify_native_arm_builder("docker", "custom", "linux/arm64")

    def test_multiple_arm_architectures_cannot_fall_back_to_emulation(self):
        self.assertEqual(native_arm_build_platform(["linux/amd64", "linux/arm64/v8"]), "linux/arm64")
        self.assertEqual(native_arm_build_platform(["linux/arm/v7"]), "linux/arm/v7")
        with self.assertRaisesRegex(LumaError, "must be submitted separately"):
            native_arm_build_platform(["linux/arm/v7", "linux/arm64"])

    def test_orbstack_plugin_is_available_to_root_and_isolated_docker_config(self):
        directory = "/Applications/OrbStack.app/Contents/MacOS/xbin"
        with tempfile.TemporaryDirectory() as temp, patch.object(docker_build, "_BUILDX_AVAILABLE", None), patch.object(
            docker_build.shutil, "which", return_value=None
        ), patch.object(docker_build.os.path, "isfile", side_effect=lambda path: path == directory + "/docker-buildx"):
            self.assertTrue(docker_build._docker_buildx_available())
            config_dir = Path(temp) / "docker"
            docker_build._write_docker_auth_config(config_dir, None)
            config = json.loads((config_dir / "config.json").read_text())
            self.assertEqual(config, {"cliPluginsExtraDirs": [directory]})
            self.assertEqual((config_dir / "config.json").stat().st_mode & 0o777, 0o600)


class NativeBuildRoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        env = patch.dict(os.environ, LUMA_CONTROL_STATE_DIR=str(root / "state"), LUMA_CONTROL_CONFIG=str(root / "luma.yaml"))
        env.start()
        self.addCleanup(env.stop)
        (root / "luma.yaml").write_text("providers: {}\n")
        state = init_state(domain="luma.example.com", cluster_id="native-test", overwrite=True)
        state["build"] = {"nodes": ["builder", "arm-3"], "defaultNode": "builder",
                          "registryHost": "100.64.0.70:5000", "pushHost": "100.64.0.70:5000"}
        state["nodes"] = {
            name: {"name": name, "region": region, "nomadStatus": "ready",
                   "agent": {"status": "ready", "os": os_name, "arch": arch, "capabilities": ["control-image-mirror-v1"]}}
            for name, region, os_name, arch in (("builder", "home", "linux", "amd64"), ("arm-3", "render", "darwin", "arm64"))
        }
        save_state(state)
        self.token = state["deployToken"]

    def test_old_local_cli_is_blocked_before_arm_build_and_result_must_confirm_enforcement(self):
        body = {"repoUrl": "https://git.example.com/acme/local.git", "targetNode": "arm-3"}
        with self.assertRaisesRegex(LumaError, "update it before building ARM"):
            srv.handle_local_build_prepare(self.token, body)
        self.assertFalse(load_state().get("buildRuns"))
        prepared = srv.handle_local_build_prepare(self.token, {**body, "buildCapabilities": [NATIVE]})
        self.assertEqual(prepared["upload"]["platform"], "linux/arm64")
        run = load_state()["buildRuns"][prepared["run"]["id"]]
        result = {"kind": "service", "image": prepared["upload"]["image"]}
        with self.assertRaisesRegex(LumaError, "Local builder did not confirm"):
            srv._validate_local_build_result(run, result)
        srv._validate_local_build_result(run, {**result, "buildCapabilities": [NATIVE]})

    def test_legacy_remote_build_deploy_is_retired(self):
        with self.assertRaisesRegex(LumaError, "Legacy built-in remote build queue has been retired"):
            srv.handle_build_deploy(self.token, {"repoUrl": "https://git.example.com/acme/app.git", "ref": "main", "queue": True})
        self.assertFalse(load_state().get("buildRuns"))

    def test_retry_workflow_keeps_auto_selection_and_explicit_pins_distinct(self):
        for mode in ("auto", "pinned"):
            with self.subTest(mode=mode):
                args = build_parser().parse_args(["--no-env", "build", "retry", "build-1"])
                args._workflow_retry_run = {"request": {"repoUrl": "https://git.example.com/acme/app.git",
                                                       "buildNode": "arm-3", "buildNodeMode": mode}}
                fields = comparison_fields(validate_recipe(make_recipe(args)))
                self.assertEqual(fields.get("build_node"), None if mode == "auto" else "arm-3")
