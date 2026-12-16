from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from luma.docker_build import TaskCanceled, _docker_buildx_build
from luma.errors import LumaError
from luma.local_build import build_and_push_local_source
from luma.service import _load_service_build, build_target


class RepositoryBuildInputsTests(unittest.TestCase):
    def setUp(self):
        native = patch("luma.docker_build._verify_native_arm_builder")
        native.start()
        self.addCleanup(native.stop)

    def write_project(self, root: Path, *, compose: bool, extra_sources: bool = True, target: object = "question-video") -> None:
        root.mkdir(parents=True, exist_ok=True)
        spec = {"context": ".", "dockerfile": "Dockerfile"}
        if target is not None:
            spec["target"] = target
        if extra_sources:
            spec["x-luma-git-contexts"] = {"teachvideo": {"lock": "deploy/teachvideo.lock.json"}}
        (root / "Dockerfile").write_text("FROM scratch AS question-video\nFROM scratch AS background\n", encoding="utf-8")
        if compose:
            (root / "luma.compose.yml").write_text("name: app\ncompose: compose.yml\nregion: home\n", encoding="utf-8")
            (root / "compose.yml").write_text(yaml.safe_dump({"services": {"worker": {"build": spec}}}), encoding="utf-8")
        else:
            (root / ".luma.yml").write_text(yaml.safe_dump({"name": "app", "region": "home", "build": spec}), encoding="utf-8")

    def test_local_source_contract_is_explicitly_rejected_before_build(self) -> None:
        for compose in (False, True):
            with self.subTest(compose=compose), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.write_project(root, compose=compose)
                with patch("luma.local_build._docker_binary", return_value="docker"), patch(
                    "luma.local_build._docker_buildx_available", return_value=True
                ), patch("luma.local_build._expose_local_docker_runtime"), patch(
                    "luma.docker_build._ensure_buildx_builder"
                ) as compose_builder, patch("luma.local_build._ensure_buildx_builder") as native_builder, patch(
                    "luma.docker_build._docker_buildx_build"
                ) as compose_build, patch("luma.local_build._docker_buildx_build") as native_build:
                    with self.assertRaisesRegex(LumaError, "use luma builder submit"):
                        build_and_push_local_source(root, registry_host="100.64.0.70:5000", repository="acme/app", tag="revision")
                for operation in (compose_builder, native_builder, compose_build, native_build):
                    operation.assert_not_called()

    def test_local_target_and_ordinary_default_stage(self) -> None:
        for compose in (False, True):
            for target in ("question-video", None):
                with self.subTest(compose=compose, target=target), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    self.write_project(root, compose=compose, extra_sources=False, target=target)
                    with patch("luma.local_build._docker_binary", return_value="docker"), patch(
                        "luma.local_build._docker_buildx_available", return_value=True
                    ), patch("luma.local_build._expose_local_docker_runtime"), patch(
                        "luma.docker_build._ensure_buildx_builder", return_value="luma-builder"
                    ), patch("luma.local_build._ensure_buildx_builder", return_value="luma-builder"), patch(
                        "luma.docker_build._run_process_streaming", return_value=SimpleNamespace(code=0, output="built")
                    ) as run:
                        build_and_push_local_source(root, registry_host="100.64.0.70:5000", repository="acme/app", tag="revision")
                    command = run.call_args.args[0]
                    if target:
                        self.assertEqual(command[command.index("--target") + 1], target)
                    else:
                        self.assertNotIn("--target", command)
                    self.assertNotIn("--build-context", command)

    def test_target_validation_and_native_schema(self) -> None:
        self.assertEqual(build_target({}), "")
        for value in (None, "", True, "--other", "${TARGET}", " stage", "a\nb", [], "a/b"):
            with self.subTest(value=value), self.assertRaisesRegex(LumaError, "Dockerfile stage"):
                build_target({"target": value})
        spec = _load_service_build({"target": "question-video", "x-luma-git-contexts": {"teachvideo": {"lock": "deploy/teachvideo.lock.json"}}}, "app")
        self.assertEqual(spec.target, "question-video")
        self.assertIn("x-luma-git-contexts", spec.raw)

    def test_cancellation_after_source_preparation_does_not_start_docker(self) -> None:
        cancel_event = threading.Event()
        cancel_event.set()
        with patch("luma.docker_build._run_process_streaming") as run, self.assertRaises(TaskCanceled):
            _docker_buildx_build(
                docker="docker", builder="luma-builder", docker_config=Path("/tmp/auth"),
                push_host="100.64.0.70:5000", registry_host="100.64.0.70:5000",
                repo="acme/app", sha="abc123", context_dir=Path("/tmp/src"),
                dockerfile_path=Path("/tmp/src/Dockerfile"), platform="linux/arm64",
                proxy="", build_timeout=60, cancel_event=cancel_event,
            )
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
