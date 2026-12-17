from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("cli_reference", ROOT / "scripts/generate-cli-reference.py")
REFERENCE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REFERENCE)


class SourceGateTests(unittest.TestCase):
    def test_pr_and_publish_workflows_use_same_source_gate(self):
        for name in ("ci.yml", "control-image.yml", "pypi.yml"):
            with self.subTest(workflow=name):
                workflow = yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)
                validation_jobs = []
                for job in workflow["jobs"].values():
                    steps = job.get("steps", [])
                    if any("bash scripts/check-luma.sh" in step.get("run", "") for step in steps):
                        validation_jobs.append(job)
                self.assertEqual(len(validation_jobs), 1)
        workflow = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertIn("pull_request", workflow["on"])
        self.assertEqual(workflow["permissions"], {"contents": "read"})

    def test_gate_builds_assets_before_python_tests_and_stops_on_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            trace = directory / "trace"
            for command in ("python", "npm", "node", "git"):
                stub = directory / command
                stub.write_text(
                    '#!/bin/bash\n'
                    'echo "${0##*/} $*" >> "$GATE_TEST_TRACE"\n'
                    'if [[ "$1" == "-m" && "$2" == "unittest" ]]; then exit 7; fi\n'
                )
                stub.chmod(0o755)
            result = subprocess.run(
                ["bash", str(ROOT / "scripts/check-luma.sh")],
                env={**os.environ, "PATH": f"{directory}:{os.environ['PATH']}", "GATE_TEST_TRACE": str(trace)},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 7, result.stderr)
            invoked = trace.read_text()
            self.assertIn("generate-cli-reference.py --check", invoked)
            self.assertIn("-m unittest discover -s tests -p test_*.py", invoked)
            self.assertLess(invoked.index("npm run build:dashboard"), invoked.index("python -m unittest"))
            self.assertNotIn("node ", invoked)
            self.assertNotIn("git ", invoked)

    def test_ci_includes_eye_suite_and_addon_images_gates_push(self):
        ci = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertIn("eye", ci["jobs"])
        eye_runs = "\n".join(step.get("run", "") for step in ci["jobs"]["eye"].get("steps", []))
        self.assertIn("go test -race ./...", eye_runs)
        self.assertIn("npm ci && npm run typecheck && npm test", eye_runs)
        self.assertIn("npm ci && npx tsc --noEmit && npm run build", eye_runs)
        self.assertIn("unittest discover -s sdk/python/tests", eye_runs)

        self.assertIn("eye-e2e", ci["jobs"])
        e2e_runs = "\n".join(step.get("run", "") for step in ci["jobs"]["eye-e2e"].get("steps", []))
        self.assertIn("eye/scripts/e2e-smoke.sh", e2e_runs)

        addon = yaml.load((ROOT / ".github/workflows/addon-images.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertIn("verify-addons", addon["jobs"])
        self.assertEqual(addon["jobs"]["build"].get("needs"), "verify-addons")

        check_script = (ROOT / "scripts/check-luma.sh").read_text()
        self.assertIn("python scripts/sync-contracts.py --check", check_script)
        addon_verify = "\n".join(
            step.get("run", "") for step in addon["jobs"]["verify-addons"].get("steps", [])
        )
        self.assertIn("python scripts/sync-contracts.py --check", addon_verify)

    def test_ghcr_image_workflows_have_single_owner_and_cover_all_addon_defaults(self):
        # Retired duplicate log-alerts workflow must not reappear
        self.assertFalse((ROOT / ".github/workflows/log-alerts-image.yml").exists())

        addon = yaml.load((ROOT / ".github/workflows/addon-images.yml").read_text(), Loader=yaml.BaseLoader)
        builder = yaml.load((ROOT / ".github/workflows/builder-release.yml").read_text(), Loader=yaml.BaseLoader)
        control = yaml.load((ROOT / ".github/workflows/control-image.yml").read_text(), Loader=yaml.BaseLoader)

        addon_entries = addon["jobs"]["build"]["strategy"]["matrix"]["include"]
        addon_images = {f"ghcr.io/liutianjie/{item['name']}" for item in addon_entries}
        builder_entries = builder["jobs"]["images"]["strategy"]["matrix"]["include"]
        builder_images = {f"ghcr.io/liutianjie/luma-build-{item['component']}" for item in builder_entries}
        control_images = {control["env"]["IMAGE_NAME"]}

        # Zero overlapping GHCR image names across workflows
        self.assertEqual(addon_images & builder_images, set())
        self.assertEqual(addon_images & control_images, set())
        self.assertEqual(builder_images & control_images, set())

        # Multi-arch expectations preserved without arch drift
        log_alerts_entry = next(item for item in addon_entries if item["name"] == "luma-observe-log-alerts")
        self.assertEqual(log_alerts_entry["platforms"], "linux/amd64,linux/arm64")
        builder_push = next(
            step for step in builder["jobs"]["images"]["steps"]
            if step.get("uses", "").startswith("docker/build-push-action")
        )
        self.assertEqual(builder_push["with"]["platforms"], "linux/amd64,linux/arm64")

        # workflow_dispatch on a builder-v* tag must not mutate :latest or re-run GitHub Release
        self.assertIn("github.event_name == 'push'", builder["jobs"]["release"]["if"])
        tag_step = next(
            step for step in builder["jobs"]["images"]["steps"]
            if step.get("id") == "version"
        )
        self.assertIn('"$GITHUB_EVENT_NAME" == "push" && "$GITHUB_REF_TYPE" == "tag"', tag_step["run"])
        self.assertIn('"$GITHUB_EVENT_NAME" == "workflow_dispatch" && "$GITHUB_REF_TYPE" == "tag"', tag_step["run"])

        # Every defaultImage in luma/assets/addons/*.yaml must be pinned (zero :latest)
        # and every GHCR image must be published by exactly one workflow.
        published = addon_images | builder_images | control_images
        for spec_path in sorted((ROOT / "luma/assets/addons").glob("*.yaml")):
            spec = yaml.safe_load(spec_path.read_text(encoding="utf-8")) or {}
            for svc_name, image in (spec.get("defaultImages") or {}).items():
                img_str = str(image).strip()
                self.assertTrue(img_str, f"{spec_path.name} defaultImages.{svc_name} must not be empty")
                self.assertFalse(
                    img_str.endswith(":latest"),
                    f"{spec_path.name} defaultImages.{svc_name} must be pinned, not floating :latest ({img_str!r})",
                )
                self.assertTrue(
                    ":" in img_str or "@sha256:" in img_str,
                    f"{spec_path.name} defaultImages.{svc_name} must specify an explicit tag or digest ({img_str!r})",
                )
                if not img_str.startswith("ghcr.io/liutianjie/"):
                    continue
                repo = img_str.split(":", 1)[0]
                self.assertIn(repo, published, f"{spec_path.name} references unpublished GHCR image {image!r}")

        # Bundled observe compose template must also have zero floating :latest tags
        observe_bundle = yaml.safe_load(
            (ROOT / "luma/assets/addons/observe/docker-compose.yml").read_text(encoding="utf-8")
        ) or {}
        for svc_name, svc_cfg in (observe_bundle.get("services") or {}).items():
            img_str = str((svc_cfg or {}).get("image") or "").strip()
            self.assertFalse(
                img_str.endswith(":latest"),
                f"bundled observe/docker-compose.yml service {svc_name} must not use :latest ({img_str!r})",
            )

    def test_centralized_image_versions_have_no_floating_latest(self):
        from luma import __version__, image_versions

        control_img = image_versions.default_control_image()
        self.assertEqual(control_img, f"ghcr.io/liutianjie/luma-control:v{__version__}")
        for img in (
            image_versions.DEFAULT_EGRESS_IMAGE,
            image_versions.DEFAULT_CLOUDFLARED_IMAGE,
            control_img,
        ):
            self.assertFalse(img.endswith(":latest"), f"floating :latest not allowed: {img!r}")
            self.assertIn(":", img)


class CliReferenceTests(unittest.TestCase):
    def test_reference_excludes_hidden_internal_commands(self):
        rendered = REFERENCE.render_reference()
        self.assertIn("## `luma doctor`", rendered)
        self.assertIn("## `luma app restart`", rendered)
        self.assertNotIn("node-agent", rendered)
        self.assertNotIn("==SUPPRESS==", rendered)

    def test_reference_is_independent_of_terminal_width(self):
        with patch.dict(os.environ, {"COLUMNS": "40"}):
            narrow = REFERENCE.render_reference()
        with patch.dict(os.environ, {"COLUMNS": "180"}):
            wide = REFERENCE.render_reference()
        self.assertEqual(narrow, wide)


if __name__ == "__main__":
    unittest.main()
