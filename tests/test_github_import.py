"""Repository import, git providers and build execution."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import yaml

from luma.config import LumaConfig
from luma.control.server import handle_git_provider_list, handle_git_provider_refs, handle_git_provider_remove, handle_git_provider_repositories, handle_git_provider_set
from luma.control.state import init_state, load_state, save_state
from luma.errors import LumaError
from tests.support import _restore_env, _JsonResponse, _set_env


class GithubImportTests(unittest.TestCase):
    def test_git_provider_credentials_support_multiple_accounts_without_returning_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                saved_personal = handle_git_provider_set(
                    state["deployToken"],
                    {"type": "github", "account": "personal", "username": "octo", "token": "ghp_personal"},
                )
                saved_work = handle_git_provider_set(
                    state["deployToken"],
                    {"type": "github", "account": "work", "username": "octo-work", "token": "ghp_work"},
                )
                saved_gitea = handle_git_provider_set(
                    state["deployToken"],
                    {
                        "type": "gitea",
                        "account": "lin",
                        "baseUrl": "https://git.example.com:3000",
                        "username": "lin",
                        "token": "gitea_secret",
                    },
                )

                self.assertEqual(saved_personal["id"], "github:personal")
                self.assertEqual(saved_work["id"], "github:work")
                self.assertEqual(saved_gitea["id"], "gitea:lin")
                listed = handle_git_provider_list(state["deployToken"])
                serialized = json.dumps(listed)
                self.assertIn("github:personal", serialized)
                self.assertIn("github:work", serialized)
                self.assertIn("gitea:lin", serialized)
                self.assertIn("octo-work", serialized)
                self.assertNotIn("ghp_personal", serialized)
                self.assertNotIn("ghp_work", serialized)
                self.assertNotIn("gitea_secret", serialized)
                self.assertEqual(load_state()["gitProviders"]["github:work"]["token"], "ghp_work")
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_git_provider_remove_deletes_only_selected_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                handle_git_provider_set(state["deployToken"], {"type": "github", "account": "personal", "username": "octo", "token": "ghp_personal"})
                handle_git_provider_set(state["deployToken"], {"type": "github", "account": "work", "username": "octo-work", "token": "ghp_work"})

                removed = handle_git_provider_remove(state["deployToken"], {"id": "github:personal"})

                self.assertTrue(removed["removed"])
                providers = load_state().get("gitProviders", {})
                self.assertNotIn("github:personal", providers)
                self.assertIn("github:work", providers)
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_gitea_provider_repository_list_uses_selected_account_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                handle_git_provider_set(
                    state["deployToken"],
                    {
                        "type": "gitea",
                        "account": "lin",
                        "baseUrl": "https://git.example.com:3000",
                        "username": "lin",
                        "token": "gitea_secret",
                    },
                )

                def fake_urlopen(request, **_kwargs):
                    self.assertEqual(request.full_url, "https://git.example.com:3000/api/v1/user/repos?limit=100&page=1")
                    self.assertEqual(request.headers.get("Authorization"), "token gitea_secret")
                    return _JsonResponse(
                        [
                            {
                                "full_name": "acme/price",
                                "clone_url": "https://git.example.com:3000/acme/price.git",
                                "default_branch": "main",
                                "private": True,
                            }
                        ]
                    )

                with patch("luma.control.server.urllib.request.urlopen", side_effect=fake_urlopen):
                    result = handle_git_provider_repositories(state["deployToken"], "gitea:lin")

                self.assertEqual(
                    result["repositories"],
                    [
                        {
                            "fullName": "acme/price",
                            "cloneUrl": "https://git.example.com:3000/acme/price.git",
                            "defaultBranch": "main",
                            "private": True,
                        }
                    ],
                )
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_github_provider_refs_include_branches_and_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                handle_git_provider_set(
                    state["deployToken"],
                    {"type": "github", "account": "personal", "username": "octo", "token": "ghp_personal"},
                )

                def fake_urlopen(request, **_kwargs):
                    self.assertEqual(request.headers.get("Authorization"), "Bearer ghp_personal")
                    if request.full_url == "https://api.github.com/repos/acme/app/branches?per_page=100&page=1":
                        return _JsonResponse([{"name": "main"}])
                    if request.full_url == "https://api.github.com/repos/acme/app/tags?per_page=100&page=1":
                        return _JsonResponse([{"name": "v1.2.3"}])
                    raise AssertionError(f"unexpected URL: {request.full_url}")

                with patch("luma.control.server.urllib.request.urlopen", side_effect=fake_urlopen):
                    result = handle_git_provider_refs(state["deployToken"], "github:personal", "acme/app")

                self.assertEqual(result["refs"], [{"name": "main", "type": "branch"}, {"name": "v1.2.3", "type": "tag"}])
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_clone_builds_shallow_command_with_ref(self):
        from luma import gitops

        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env")
            return Mock(returncode=0, stdout="")

        with patch("luma.gitops.subprocess.run", side_effect=fake_run):
            gitops.clone("https://github.com/acme/app", Path("/tmp/x"), ref="main")
        self.assertEqual(captured["cmd"][:4], ["git", "clone", "--depth", "1"])
        self.assertIn("--branch", captured["cmd"])
        self.assertIn("main", captured["cmd"])

    def test_clone_fetches_full_commit_without_treating_it_as_a_branch(self):
        from luma import gitops

        captured = []
        commit = "45b76e581e894f5d66ef142944c781073c35f5ef"

        def fake_run(cmd, **kwargs):
            captured.append(cmd)
            return Mock(returncode=0, stdout="")

        with patch("luma.gitops.subprocess.run", side_effect=fake_run):
            gitops.clone("https://github.com/acme/app", Path("/tmp/x"), ref=commit)

        self.assertEqual([command[1] for command in captured], ["init", "-C", "-C", "-C"])
        self.assertEqual(captured[2][-2:], ["origin", commit])
        self.assertEqual(captured[3][-2:], ["--detach", "FETCH_HEAD"])
        self.assertNotIn("--branch", [item for command in captured for item in command])

    def test_clone_accepts_uppercase_full_commit(self):
        from luma import gitops

        captured = []
        commit = "45B76E581E894F5D66EF142944C781073C35F5EF"

        def fake_run(cmd, **kwargs):
            captured.append(cmd)
            return Mock(returncode=0, stdout="")

        with patch("luma.gitops.subprocess.run", side_effect=fake_run):
            gitops.clone("https://github.com/acme/app", Path("/tmp/x"), ref=commit)

        self.assertEqual(captured[2][-2:], ["origin", commit])
        self.assertEqual(captured[3][-2:], ["--detach", "FETCH_HEAD"])

    def test_clone_injects_token_and_proxy(self):
        from luma import gitops

        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env")
            captured["username"] = Path(captured["env"]["LUMA_GIT_USERNAME_FILE"]).read_text(encoding="utf-8")
            captured["password"] = Path(captured["env"]["LUMA_GIT_PASSWORD_FILE"]).read_text(encoding="utf-8")
            return Mock(returncode=0, stdout="")

        with patch("luma.gitops.subprocess.run", side_effect=fake_run):
            gitops.clone("https://github.com/acme/app", Path("/tmp/x"), proxy="http://127.0.0.1:7890", token="ghp_secret")
        clone_url = captured["cmd"][-2]
        self.assertEqual(clone_url, "https://github.com/acme/app")
        self.assertNotIn("ghp_secret", " ".join(captured["cmd"]))
        self.assertNotIn("ghp_secret", json.dumps(captured["env"]))
        self.assertEqual(captured["username"], "x-access-token")
        self.assertEqual(captured["password"], "ghp_secret")
        self.assertEqual(captured["env"]["GIT_ASKPASS_REQUIRE"], "force")
        self.assertEqual(captured["env"]["HTTPS_PROXY"], "http://127.0.0.1:7890")

    def test_clone_redacts_token_on_failure(self):
        from luma import gitops
        from luma.errors import LumaError

        with patch("luma.gitops.subprocess.run", return_value=Mock(returncode=1, stdout="fatal: https://x-access-token:ghp_secret@github.com/acme/app not found")):
            with self.assertRaises(LumaError) as ctx:
                gitops.clone("https://github.com/acme/app", Path("/tmp/x"), token="ghp_secret")
        self.assertNotIn("ghp_secret", str(ctx.exception))
        self.assertIn("***@", str(ctx.exception))

    def test_clone_rejects_repository_urls_that_can_leak_credentials(self):
        from luma import gitops

        rejected = (
            "https://user:gitea-super-secret@gcode.example.com/acme/app.git",
            "https://gcode.example.com/acme/app.git?access_token=gitea-super-secret",
            "https://gcode.example.com/acme/app.git#token=gitea-super-secret",
            "ssh://user:password@gcode.example.com/acme/app.git",
        )
        with patch("luma.gitops.subprocess.run") as run:
            for url in rejected:
                with self.subTest(url=url), self.assertRaisesRegex(LumaError, "credentials|query parameters"):
                    gitops.clone(url, Path("/tmp/x"))
            run.assert_not_called()

    def test_clone_removes_inherited_git_trace_environment(self):
        from luma import gitops

        captured = {}

        def fake_run(_cmd, **kwargs):
            captured["env"] = kwargs.get("env") or {}
            return Mock(returncode=0, stdout="")

        trace_env = {
            "GIT_TRACE": "1",
            "GIT_TRACE2": "/tmp/git-trace",
            "GIT_TRACE_PACKET": "1",
            "GIT_TRACE_CURL": "1",
            "GIT_CURL_VERBOSE": "1",
        }
        with patch.dict(os.environ, trace_env, clear=False), patch("luma.gitops.subprocess.run", side_effect=fake_run):
            gitops.clone("https://github.com/acme/app", Path("/tmp/x"), token="gitea-super-secret")

        for name in trace_env:
            self.assertNotIn(name, captured["env"])

    def test_image_repo_from_repo_url(self):
        from luma.control.server import _image_repo_from_repo_url, normalize_import_repo_url

        self.assertEqual(_image_repo_from_repo_url("https://github.com/Acme/App"), "acme/app")
        self.assertEqual(_image_repo_from_repo_url("https://github.com/acme/app.git"), "acme/app")
        self.assertEqual(_image_repo_from_repo_url("git@github.com:acme/app.git"), "acme/app")
        self.assertEqual(_image_repo_from_repo_url("github.com/acme/My_Repo"), "acme/my_repo")
        # query string / fragment must not leak into the image name
        self.assertEqual(_image_repo_from_repo_url("https://github.com/acme/app?token=x"), "acme/app")
        self.assertEqual(_image_repo_from_repo_url("https://github.com/acme/app#readme"), "acme/app")
        self.assertEqual(_image_repo_from_repo_url("https://github.com/acme/app/"), "acme/app")
        self.assertEqual(normalize_import_repo_url("LiuTianjie/luxe-monitor"), "https://github.com/LiuTianjie/luxe-monitor.git")
        self.assertEqual(normalize_import_repo_url("LiuTianjie/luxe-monitor.git"), "https://github.com/LiuTianjie/luxe-monitor.git")
        self.assertEqual(normalize_import_repo_url("https://gcode.example.com/acme/app.git"), "https://gcode.example.com/acme/app.git")
        self.assertEqual(normalize_import_repo_url("github.com/acme"), "github.com/acme")

    def test_mirror_registry_credentials_injected_at_lease_not_stored(self):
        from luma.control.server import _agent_task_lease_payload

        state = {
            "registries": {
                "registry.example.com": {
                    "username": "lae",
                    "password": "registry-secret",
                    "serverAddress": "registry.example.com",
                }
            }
        }
        stored_payload = {
            "sourceImage": "ghcr.io/liutianjie/luma-control:v1",
            "pushImage": "registry.example.com/luma-control:v1",
        }

        leased = _agent_task_lease_payload(
            state,
            {"action": "mirror-control-image", "payload": stored_payload},
        )

        self.assertEqual(leased["registryAuth"]["password"], "registry-secret")
        self.assertNotIn("registryAuth", stored_payload)

    def test_clone_uses_configured_git_username_for_https_token(self):
        from luma import gitops

        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env") or {}
            captured["username"] = Path(captured["env"]["LUMA_GIT_USERNAME_FILE"]).read_text(encoding="utf-8")
            captured["password"] = Path(captured["env"]["LUMA_GIT_PASSWORD_FILE"]).read_text(encoding="utf-8")
            return Mock(returncode=0, stdout="")

        with patch("luma.gitops.subprocess.run", side_effect=fake_run):
            gitops.clone("https://git.example.com:3000/acme/app", Path("/tmp/x"), token="gitea_secret", username="lin")

        clone_url = captured["cmd"][-2]
        self.assertEqual(clone_url, "https://git.example.com:3000/acme/app")
        self.assertEqual(captured["username"], "lin")
        self.assertEqual(captured["password"], "gitea_secret")
        self.assertNotIn("gitea_secret", " ".join(captured["cmd"]))
        self.assertNotIn("gitea_secret", json.dumps(captured["env"]))

    def test_head_commit_full_requires_complete_object_id(self):
        from luma import gitops

        full = "0123456789abcdef0123456789abcdef01234567"
        with patch("luma.gitops.subprocess.run", return_value=Mock(returncode=0, stdout=full + "\n")) as run:
            self.assertEqual(gitops.head_commit_full(Path("/tmp/repo")), full)
        self.assertEqual(run.call_args.args[0][-1], "HEAD")

        with patch("luma.gitops.subprocess.run", return_value=Mock(returncode=0, stdout="abc123\n")):
            with self.assertRaisesRegex(LumaError, "invalid full object id"):
                gitops.head_commit_full(Path("/tmp/repo"))
        with patch("luma.gitops.subprocess.run", return_value=Mock(returncode=0, stdout=("a" * 41) + "\n")):
            with self.assertRaisesRegex(LumaError, "invalid full object id"):
                gitops.head_commit_full(Path("/tmp/repo"))

    def test_git_provider_repositories_fetch_all_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                handle_git_provider_set(
                    state["deployToken"],
                    {"type": "gitea", "account": "lin", "baseUrl": "https://git.example.com:3000", "username": "lin", "token": "gitea_secret"},
                )
                calls = []

                def fake_urlopen(request, **_kwargs):
                    calls.append(request.full_url)
                    if request.full_url.endswith("page=1"):
                        return _JsonResponse(
                            [
                                {
                                    "full_name": f"acme/repo-{index}",
                                    "clone_url": f"https://git.example.com:3000/acme/repo-{index}.git",
                                    "default_branch": "main",
                                    "private": True,
                                }
                                for index in range(100)
                            ]
                        )
                    if request.full_url.endswith("page=2"):
                        return _JsonResponse(
                            [
                                {
                                    "full_name": "acme/repo-100",
                                    "clone_url": "https://git.example.com:3000/acme/repo-100.git",
                                    "default_branch": "main",
                                    "private": True,
                                }
                            ]
                        )
                    raise AssertionError(f"unexpected URL: {request.full_url}")

                with patch("luma.control.server.urllib.request.urlopen", side_effect=fake_urlopen):
                    result = handle_git_provider_repositories(state["deployToken"], "gitea:lin")

                self.assertEqual(len(result["repositories"]), 101)
                self.assertTrue(calls[0].endswith("page=1"))
                self.assertTrue(calls[1].endswith("page=2"))
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_git_provider_refs_fetch_all_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                handle_git_provider_set(
                    state["deployToken"],
                    {"type": "github", "account": "personal", "username": "octo", "token": "ghp_personal"},
                )
                calls = []

                def fake_urlopen(request, **_kwargs):
                    calls.append(request.full_url)
                    if request.full_url == "https://api.github.com/repos/acme/app/branches?per_page=100&page=1":
                        return _JsonResponse([{"name": f"branch-{index}"} for index in range(100)])
                    if request.full_url == "https://api.github.com/repos/acme/app/branches?per_page=100&page=2":
                        return _JsonResponse([{"name": "branch-100"}])
                    if request.full_url == "https://api.github.com/repos/acme/app/tags?per_page=100&page=1":
                        return _JsonResponse([{"name": "v1"}])
                    raise AssertionError(f"unexpected URL: {request.full_url}")

                with patch("luma.control.server.urllib.request.urlopen", side_effect=fake_urlopen):
                    result = handle_git_provider_refs(state["deployToken"], "github:personal", "acme/app")

                self.assertIn("https://api.github.com/repos/acme/app/branches?per_page=100&page=2", calls)
                self.assertEqual(len([item for item in result["refs"] if item["type"] == "branch"]), 101)
                self.assertIn({"name": "v1", "type": "tag"}, result["refs"])
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_legacy_build_deploy_returns_retirement_error(self):
        from luma.control.server import handle_build_deploy
        from luma.errors import LumaError

        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                with self.assertRaisesRegex(LumaError, "Legacy built-in remote build queue has been retired"):
                    handle_build_deploy(
                        state["deployToken"],
                        {"providerId": "gitea:lin", "repository": "acme/price", "ref": "main"},
                    )
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_build_config_declares_builder_nodes(self):
        from luma.control.server import handle_build_config_set, handle_control_status

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(root / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                now = int(time.time())
                state["nodes"] = {
                    "builder": {
                        "name": "builder",
                        "region": "home",
                        "tailscaleIP": "100.64.0.70",
                        "agent": {"status": "online", "lastSeen": now, "os": "linux", "capabilities": ["native-arm-build-v1", "docker-build"]},
                    }
                }
                save_state(state)

                result = handle_build_config_set(
                    state["deployToken"],
                    {"nodes": ["builder"], "defaultNode": "builder", "registryHost": "100.64.0.70:5000", "pushHost": "localhost:5000", "directEgressNodes": ["builder"]},
                )

                self.assertEqual(result["build"]["defaultNode"], "builder")
                self.assertEqual(result["build"]["nodes"][0]["name"], "builder")
                self.assertEqual(result["build"]["directEgressNodes"], ["builder"])
                status = handle_control_status(state["deployToken"])
                self.assertEqual(status["build"]["registryHost"], "100.64.0.70:5000")
                self.assertEqual(status["build"]["directEgressNodes"], ["builder"])
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_direct_egress_builder_bypasses_manager_proxy(self):
        from luma.control.server import _egress_proxy_for_node

        state = {
            "managerAddr": "100.64.0.11",
            "build": {"directEgressNodes": ["builder"]},
            "nodes": {
                "builder": {"name": "builder", "region": "home", "aliases": ["build-1"]},
                "home-worker": {"name": "home-worker", "region": "home"},
            },
        }
        config = LumaConfig({"defaults": {"nomadServer": "100.64.0.11:4647"}}, None)

        self.assertEqual(_egress_proxy_for_node(config, state, "build-1"), "")
        self.assertEqual(_egress_proxy_for_node(config, state, "home-worker"), "http://100.64.0.11:7890")

    def test_runtime_config_marks_manager_for_local_ingress_addressing(self):
        from luma.control.server import _config_with_state_nodes

        config = LumaConfig({"nodes": {}}, None)
        state = {
            "nodes": {
                "manager": {
                    "name": "manager",
                    "status": "manager",
                    "region": "cn",
                    "tailscaleIP": "100.64.0.11",
                }
            }
        }

        runtime = _config_with_state_nodes(config, state)

        self.assertTrue(runtime.nodes["manager"].raw["lumaLocalIngress"])

    def test_build_run_event_history_is_retained_and_paginated(self):
        from luma.control.server import (
            _append_build_run_event,
            _create_build_run,
            handle_build_run_get,
        )

        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(
                    domain="luma.example.com",
                    cluster_id="luma-test",
                    overwrite=True,
                )
                run_id = _create_build_run(
                    {"repoUrl": "https://github.com/acme/app"},
                    source="https://github.com/acme/app",
                    build_node="builder",
                )
                for index in range(125):
                    _append_build_run_event(
                        run_id,
                        {
                            "name": "Build image",
                            "status": "progress",
                            "message": f"line-{index}",
                        },
                    )

                first = handle_build_run_get(state["deployToken"], run_id, {"limit": 100})
                self.assertEqual(len(first["run"]["events"]), 100)
                self.assertTrue(first["eventsPage"]["hasMore"])
                second = handle_build_run_get(state["deployToken"], run_id, {"limit": 100, "cursor": first["eventsPage"]["nextCursor"]})
                self.assertFalse(second["eventsPage"]["hasMore"])
                events = first["run"]["events"] + second["run"]["events"]
                self.assertEqual(len(events), 125)
                self.assertEqual(events[0]["message"], "line-0")
                self.assertEqual(events[-1]["message"], "line-124")
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_build_run_history_preserves_legacy_events_with_bounded_messages(self):
        from luma.control.server import (
            _prune_build_runs,
            handle_build_run_get,
            handle_build_run_list,
        )

        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(
                    domain="luma.example.com",
                    cluster_id="luma-test",
                    overwrite=True,
                )
                state["buildRuns"] = {
                    "build-legacy": {
                        "id": "build-legacy",
                        "status": "failed",
                        "message": "x" * 10_000,
                        "events": [
                            {"name": "Build image", "status": "progress", "message": f"line-{index}"}
                            for index in range(500)
                        ],
                        "createdAt": 1,
                        "updatedAt": 2,
                    }
                }
                _prune_build_runs(state)
                save_state(state)

                page = handle_build_run_get(state["deployToken"], "build-legacy", {"limit": 100})
                detail = page["run"]
                events = list(detail["events"])
                while page["eventsPage"]["hasMore"]:
                    page = handle_build_run_get(state["deployToken"], "build-legacy", {"limit": 100, "cursor": page["eventsPage"]["nextCursor"]})
                    events.extend(page["run"]["events"])
                summary = handle_build_run_list(state["deployToken"])["runs"][0]
                self.assertEqual(len(detail["events"]), 100)
                self.assertEqual(len(events), 500)
                self.assertEqual(events[0]["message"], "line-0")
                self.assertEqual(events[-1]["message"], "line-499")
                self.assertEqual(len(detail["message"]), 4000)
                self.assertEqual(len(summary["message"]), 500)
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_deployment_history_records_events_with_origin(self):
        from luma.control.server import _record_deployment_event, _deployment_origin, handle_deployment_history, handle_deployment_history_get

        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                token = state["deployToken"]

                # origin defaults to cli when unspecified, dashboard when tagged.
                self.assertEqual(_deployment_origin(None), "cli")
                self.assertEqual(_deployment_origin({}), "cli")
                self.assertEqual(_deployment_origin({"origin": "dashboard"}), "dashboard")
                self.assertEqual(_deployment_origin({"origin": "anything-else"}), "cli")

                _record_deployment_event(kind="service", name="web", slug="web", source_name="service.yaml", origin="cli", status="active", steps=[{"name": "x", "status": "ok"}])
                _record_deployment_event(kind="compose", name="stack", slug="stack", source_name="luma.compose.yml", origin="dashboard", status="failed_partial", error="boom")

                events = handle_deployment_history(token)["events"]
                self.assertEqual(len(events), 2)
                # newest first
                self.assertEqual(events[0]["name"], "stack")
                self.assertEqual(events[0]["origin"], "dashboard")
                self.assertEqual(events[0]["status"], "failed_partial")
                self.assertEqual(events[0]["error"], "boom")
                self.assertEqual(events[1]["name"], "web")
                self.assertEqual(events[1]["origin"], "cli")
                self.assertEqual(events[1]["stepCount"], 1)
                # list omits the heavy steps array; detail endpoint returns it
                self.assertNotIn("steps", events[1])
                detail = handle_deployment_history_get(token, events[1]["id"])["event"]
                self.assertEqual(detail["steps"], [{"name": "x", "status": "ok"}])
                from luma.errors import LumaError
                with self.assertRaises(LumaError):
                    handle_deployment_history_get(token, "deploy-missing")
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_legacy_build_run_retry_and_cancel_return_retirement_error(self):
        from luma.control.server import handle_build_run_cancel, handle_build_run_retry
        from luma.errors import LumaError

        with tempfile.TemporaryDirectory() as tmp:
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(Path(tmp) / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                with self.assertRaisesRegex(LumaError, "Legacy built-in remote build queue has been retired"):
                    handle_build_run_retry(state["deployToken"], "build-1")
                with self.assertRaisesRegex(LumaError, "Legacy built-in remote build queue has been retired"):
                    handle_build_run_cancel(state["deployToken"], "build-1", {})
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_application_update_routes_git_source_to_standalone_builder(self):
        from luma.control.server import (
            _load_service_manifest,
            _mark_service_deployment,
            handle_application_update,
            handle_deployment_config,
        )
        from luma.errors import LumaError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(root / "state"))
            old_config = _set_env("LUMA_CONTROL_CONFIG", str(root / "luma.yaml"))
            try:
                (root / "luma.yaml").write_text("providers: {}\n", encoding="utf-8")
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                manifest = "name: app\nimage: 100.64.0.70:5000/acme/app:first\nregion: cn\nexposure: none\n"
                service = _load_service_manifest(manifest)
                _mark_service_deployment(
                    service,
                    manifest,
                    "https://github.com/acme/app",
                    status="active",
                    steps=[],
                    git_source={
                        "repoUrl": "https://github.com/acme/app",
                        "ref": "main",
                        "buildNode": "builder",
                        "proxyMode": "direct",
                        "buildRunId": "build-1",
                    },
                )

                config = handle_deployment_config(state["deployToken"], "app")
                self.assertEqual(config["gitSource"]["repoUrl"], "https://github.com/acme/app")
                self.assertEqual(config["gitSource"]["ref"], "main")
                self.assertEqual(config["gitSource"]["buildRunId"], "build-1")

                with self.assertRaisesRegex(LumaError, "luma addon install builder"):
                    handle_application_update(state["deployToken"], {"name": "app"})

                with patch(
                    "luma.control.server.independent_builder.submit",
                    return_value={"build": {"id": "bld-99", "status": "queued"}},
                ) as submit:
                    update = handle_application_update(state["deployToken"], {"name": "app"})

                self.assertEqual(update["service"], "app")
                self.assertEqual(update["build"]["id"], "bld-99")
                self.assertEqual(submit.call_args.args[1]["repoUrl"], "https://github.com/acme/app")
                self.assertEqual(submit.call_args.args[1]["ref"], "main")
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)
                _restore_env("LUMA_CONTROL_CONFIG", old_config)

    def test_node_agent_build_progress_is_forwarded(self):
        from luma.control.server import _wait_node_agent_task

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_state = _set_env("LUMA_CONTROL_STATE_DIR", str(root / "state"))
            try:
                state = init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                state["agentTasks"] = {
                    "task-1": {
                        "id": "task-1",
                        "nodeName": "builder",
                        "action": "build-image",
                        "status": "succeeded",
                        "progressOffset": 2,
                        "progress": [
                            {"type": "output", "line": "Buildx builder is missing; recreating it"},
                            {"type": "output", "line": "final build output"},
                        ],
                        "result": {"image": "100.64.0.70:5000/acme/app:abc123"},
                    }
                }
                save_state(state)
                events: list[dict[str, str]] = []

                result = _wait_node_agent_task("task-1", "builder", "build-image", timeout=1, progress=lambda event: events.append(event))

                self.assertEqual(result["image"], "100.64.0.70:5000/acme/app:abc123")
                self.assertEqual([event["name"] for event in events], ["Agent task"] * 3)
                self.assertTrue(all(event["status"] == "progress" for event in events))
                self.assertIn("discarded", events[0]["message"])
                self.assertIn("recreating", events[1]["message"])
                self.assertEqual(events[2]["message"], "final build output")
            finally:
                _restore_env("LUMA_CONTROL_STATE_DIR", old_state)

    def test_node_agent_build_progress_continues_after_retained_window_rolls(self):
        from luma.control.server import _wait_node_agent_task

        original = [{"type": "output", "line": f"line-{index}"} for index in range(300)]
        completed = {
            "id": "task-1",
            "status": "succeeded",
            "progressOffset": 1,
            "progress": original[1:] + [{"type": "output", "line": "line-300"}],
            "result": {"image": "100.64.0.70:5000/acme/app:abc123"},
        }
        events: list[dict[str, str]] = []

        with patch(
            "luma.control.state.load_entity",
            side_effect=[{"id": "task-1", "status": "running", "progress": original}, completed],
        ), patch("luma.control.server.time.sleep"):
            result = _wait_node_agent_task(
                "task-1",
                "builder",
                "build-image",
                timeout=1,
                progress=lambda event: events.append(event),
            )

        self.assertEqual(result["image"], "100.64.0.70:5000/acme/app:abc123")
        self.assertEqual([event["message"] for event in events], [f"line-{index}" for index in range(301)])

    def test_build_image_lease_without_secrets(self):
        from luma.control.server import _agent_task_lease_payload

        leased = _agent_task_lease_payload({}, {"action": "build-image", "payload": {"repoUrl": "https://github.com/acme/app", "pushHost": "build-1:5000", "repo": "acme/app"}})
        self.assertNotIn("gitToken", leased)
        self.assertNotIn("registryAuth", leased)

    def test_safe_image_repo_rejects_bad_input(self):
        from luma.docker_build import _safe_image_repo
        from luma.errors import LumaError

        self.assertEqual(_safe_image_repo("acme/app"), "acme/app")
        for bad in ("../etc", "acme/app;rm", "UP PER"):
            with self.assertRaises(LumaError):
                _safe_image_repo(bad)

    def test_safe_registry_host(self):
        from luma.docker_build import _safe_registry_host
        from luma.errors import LumaError

        self.assertEqual(_safe_registry_host("node-1:5000"), "node-1:5000")
        self.assertEqual(_safe_registry_host("localhost:5000"), "localhost:5000")
        with self.assertRaises(LumaError):
            _safe_registry_host("bad host:5000")

    def test_safe_repo_subpath_blocks_escape(self):
        from luma.docker_build import _safe_repo_subpath
        from luma.errors import LumaError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            self.assertEqual(_safe_repo_subpath(root, "sub"), (root / "sub").resolve())
            with self.assertRaises(LumaError):
                _safe_repo_subpath(root, "../../etc/passwd")

    def test_manifest_discovery_handles_nested_root_priority_compose_and_ambiguity(self):
        from luma.docker_build import _find_luma_deployment_manifest
        from luma.errors import LumaError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "deploy").mkdir(parents=True)
            nested = root / "deploy" / "app.luma.yml"
            nested.write_text("name: nested-app\nimage: placeholder\nregion: cn\nexposure: none\n", encoding="utf-8")
            kind, path = _find_luma_deployment_manifest(root)
            self.assertEqual((kind, path), ("service", nested.resolve()))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "examples").mkdir(parents=True)
            root_manifest = root / ".luma.yml"
            root_manifest.write_text("name: root-app\nimage: placeholder\nregion: cn\nexposure: none\n", encoding="utf-8")
            (root / "examples" / "luma.compose.yml").write_text("name: example-stack\ncompose: docker-compose.yml\nregion: cn\n", encoding="utf-8")
            (root / "examples" / "docker-compose.yml").write_text("services:\n  web:\n    image: nginx:alpine\n", encoding="utf-8")
            kind, path = _find_luma_deployment_manifest(root)
            self.assertEqual((kind, path), ("service", root_manifest.resolve()))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            compose_sidecar = root / "docker-compose.luma.yml"
            compose_sidecar.write_text("name: app-stack\ncompose: docker-compose.yml\nregion: cn\nservices:\n  web:\n    exposure: none\n", encoding="utf-8")
            (root / "docker-compose.yml").write_text("services:\n  web:\n    image: nginx:alpine\n", encoding="utf-8")
            kind, path = _find_luma_deployment_manifest(root)
            self.assertEqual((kind, path), ("compose", compose_sidecar.resolve()))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".luma.yml").write_text("name: app\nregion: cn\nbuild: {}\n", encoding="utf-8")
            (root / "luma.compose.yml").write_text("name: app-stack\ncompose: docker-compose.yml\nregion: cn\n", encoding="utf-8")
            (root / "docker-compose.yml").write_text("services:\n  web:\n    image: nginx:alpine\n", encoding="utf-8")
            with self.assertRaisesRegex(LumaError, "multiple Luma deployment manifests"):
                _find_luma_deployment_manifest(root)

    def test_compose_build_rewrites_services_passes_literal_args_and_rejects_env_inherited_args(self):
        from luma.docker_build import _build_compose_images
        from luma.errors import LumaError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "web").mkdir(parents=True)
            sidecar = root / "luma.compose.yml"
            sidecar.write_text("name: app-stack\ncompose: docker-compose.yml\nregion: home\n", encoding="utf-8")
            (root / "docker-compose.yml").write_text(
                "x-app-image: &app-image registry.example/acme/app:latest\n"
                "services:\n"
                "  web:\n"
                "    image: *app-image\n"
                "    build:\n"
                "      context: ./web\n"
                "      dockerfile: Dockerfile\n"
                "      x-luma-repo: acme/app\n"
                "      args:\n"
                "        NEXT_PUBLIC_UPLOAD_ORIGIN: https://uploads.example.com\n"
                "  worker:\n"
                "    image: *app-image\n"
                "  redis:\n"
                "    image: redis:7-alpine\n",
                encoding="utf-8",
            )
            (root / "web" / "Dockerfile").write_text("FROM busybox\n", encoding="utf-8")
            completed = Mock(code=0, output="built\n")
            with patch("luma.docker_build._ensure_buildx_builder", return_value="luma-builder"), patch(
                "luma.docker_build._run_process_streaming", return_value=completed
            ) as run:
                result = _build_compose_images(
                    src=root,
                    sidecar_path=sidecar,
                    docker="docker",
                    docker_config=root / "auth",
                    registry_host="100.64.0.70:5000",
                    push_host="localhost:5000",
                    repo="acme/app",
                    sha="abc123",
                    proxy="",
                    build_timeout=600,
                    payload={"repoUrl": "https://github.com/acme/app"},
                )

            command = run.call_args.args[0]
            self.assertEqual(command[command.index("--build-arg") + 1], "NEXT_PUBLIC_UPLOAD_ORIGIN=https://uploads.example.com")
            compose = yaml.safe_load(result["composeContent"])
            expected = "100.64.0.70:5000/acme/app:abc123"
            self.assertEqual(compose["services"]["web"]["image"], expected)
            self.assertNotIn("build", compose["services"]["web"])
            self.assertEqual(compose["services"]["worker"]["image"], expected)
            self.assertEqual(compose["services"]["redis"]["image"], "redis:7-alpine")
            self.assertEqual(result["imageAliases"], {"registry.example/acme/app:latest": expected})

            (root / "docker-compose.yml").write_text(
                "services:\n  web:\n    build:\n      context: ./web\n      args:\n        PRIVATE_VALUE:\n",
                encoding="utf-8",
            )
            with patch("luma.docker_build._ensure_buildx_builder", return_value="luma-builder"):
                with self.assertRaisesRegex(LumaError, "must declare a literal value"):
                    _build_compose_images(
                        src=root,
                        sidecar_path=sidecar,
                        docker="docker",
                        docker_config=root / "auth",
                        registry_host="100.64.0.70:5000",
                        push_host="localhost:5000",
                        repo="acme/app",
                        sha="abc123",
                        proxy="",
                        build_timeout=600,
                        payload={},
                    )

    def test_buildx_detection_and_retired_agent_capability(self):
        import luma.agent as agent
        import luma.docker_build as docker_build

        docker_build._BUILDX_AVAILABLE = None
        with patch("luma.docker_build.shutil.which", return_value="/usr/bin/docker-buildx"), patch("luma.docker_build.os.path.isfile", return_value=True):
            self.assertTrue(docker_build._docker_buildx_available())
        docker_build._BUILDX_AVAILABLE = None
        with patch("luma.docker_build.shutil.which", return_value=None), patch("luma.docker_build.os.path.isfile", return_value=False):
            self.assertFalse(docker_build._docker_buildx_available())
        docker_build._BUILDX_AVAILABLE = None
        self.assertNotIn("docker-build", agent.node_agent_capabilities("linux"))

    def test_buildx_builder_quotes_no_proxy_commas_for_driver_opt(self):
        from luma.docker_build import _ensure_buildx_builder, _buildx_driver_opt

        self.assertEqual(_buildx_driver_opt("env.NO_PROXY=localhost,127.0.0.1"), '"env.NO_PROXY=localhost,127.0.0.1"')

        calls = []
        inspect_count = 0

        def fake_run(cmd, **_kwargs):
            nonlocal inspect_count
            calls.append(cmd)
            if cmd[:3] == ["docker", "buildx", "inspect"]:
                inspect_count += 1
                return Mock(returncode=1 if inspect_count == 1 else 0, stdout="")
            if cmd[:2] == ["docker", "inspect"]:
                return Mock(
                    returncode=0,
                    stdout=json.dumps(
                        [
                            "HTTP_PROXY=http://127.0.0.1:7890",
                            "HTTPS_PROXY=http://127.0.0.1:7890",
                            "NO_PROXY=localhost,127.0.0.1,100.64.0.70:5000",
                        ]
                    ),
                )
            return Mock(returncode=0, stdout="created\n")

        with patch("luma.docker_build.subprocess.run", side_effect=fake_run):
            builder = _ensure_buildx_builder(
                "docker",
                proxy="http://127.0.0.1:7890",
                no_proxy="localhost,127.0.0.1,100.64.0.70:5000",
            )

        self.assertEqual(builder, "luma-builder-egress")
        create_cmd = calls[1]
        self.assertIn('"env.NO_PROXY=localhost,127.0.0.1,100.64.0.70:5000"', create_cmd)
        self.assertNotIn("env.NO_PROXY=localhost\\,127.0.0.1\\,100.64.0.70:5000", create_cmd)
        self.assertNotIn("env.NO_PROXY=localhost,127.0.0.1,100.64.0.70:5000", create_cmd)

    def test_buildx_builder_uses_docker_config_env_for_every_step(self):
        from luma.docker_build import _ensure_buildx_builder

        calls = []
        inspect_count = 0
        buildx_env = {"DOCKER_CONFIG": "/tmp/luma-docker-config"}

        def fake_run(cmd, **kwargs):
            nonlocal inspect_count
            calls.append((cmd, kwargs))
            if cmd[:3] == ["docker", "buildx", "inspect"]:
                inspect_count += 1
                return Mock(returncode=1 if inspect_count == 1 else 0, stdout="")
            if cmd[:2] == ["docker", "inspect"]:
                return Mock(returncode=0, stdout="[]")
            return Mock(returncode=0, stdout="created\n")

        with patch("luma.docker_build.subprocess.run", side_effect=fake_run):
            builder = _ensure_buildx_builder("docker", proxy="", no_proxy="localhost", env=buildx_env)

        self.assertEqual(builder, "luma-builder")
        self.assertEqual([kwargs.get("env") for _, kwargs in calls], [buildx_env, buildx_env, buildx_env, buildx_env])

    def test_buildx_builder_configures_internal_registry_for_base_image_resolution(self):
        from luma.docker_build import _ensure_buildx_builder

        calls = []
        config_text = ""

        def fake_run(cmd, **_kwargs):
            nonlocal config_text
            calls.append(cmd)
            if cmd[:3] == ["docker", "buildx", "inspect"]:
                return Mock(returncode=1 if len(calls) == 1 else 0, stdout="")
            if cmd[:2] == ["docker", "inspect"]:
                return Mock(
                    returncode=0,
                    stdout=json.dumps(["LUMA_INSECURE_REGISTRY_HOST=100.64.0.70:5000"]),
                )
            if cmd[:3] == ["docker", "buildx", "create"]:
                config_path = Path(cmd[cmd.index("--buildkitd-config") + 1])
                config_text = config_path.read_text(encoding="utf-8")
            return Mock(returncode=0, stdout="created\n")

        with tempfile.TemporaryDirectory() as tmp, patch("luma.docker_build.subprocess.run", side_effect=fake_run):
            builder = _ensure_buildx_builder(
                "docker",
                proxy="",
                no_proxy="localhost,100.64.0.70:5000",
                registry_host="100.64.0.70:5000",
                env={"BUILDX_CONFIG": tmp},
            )

        self.assertEqual(builder, "luma-builder")
        self.assertEqual(calls[1][:3], ["docker", "rm", "-f"])
        create_cmd = calls[2]
        self.assertIn("--buildkitd-config", create_cmd)
        self.assertEqual(
            config_text,
            '[registry."100.64.0.70:5000"]\n  http = true\n  insecure = true\n',
        )

    def test_buildx_builder_recreates_when_internal_registry_config_is_missing(self):
        from luma.docker_build import _ensure_buildx_builder

        calls = []
        docker_inspect_count = 0

        def fake_run(cmd, **_kwargs):
            nonlocal docker_inspect_count
            calls.append(cmd)
            if cmd[:3] == ["docker", "buildx", "inspect"]:
                return Mock(returncode=0, stdout="Name: luma-builder\n")
            if cmd[:2] == ["docker", "inspect"]:
                docker_inspect_count += 1
                return Mock(returncode=0, stdout=json.dumps([]))
            return Mock(returncode=0, stdout="ok\n")

        with tempfile.TemporaryDirectory() as tmp, patch("luma.docker_build.subprocess.run", side_effect=fake_run):
            Path(tmp, ".luma-builder.luma-registry").write_text("old.registry:5000\n", encoding="utf-8")
            builder = _ensure_buildx_builder(
                "docker",
                proxy="",
                no_proxy="localhost,100.64.0.70:5000",
                registry_host="100.64.0.70:5000",
                env={"BUILDX_CONFIG": tmp},
            )

        self.assertEqual(builder, "luma-builder")
        self.assertEqual(calls[2], ["docker", "buildx", "rm", "-f", "luma-builder"])
        self.assertEqual(calls[3][:3], ["docker", "rm", "-f"])
        self.assertEqual(calls[4][:5], ["docker", "buildx", "create", "--name", "luma-builder"])

    def test_buildx_environment_separates_ephemeral_auth_from_persistent_state(self):
        from luma.docker_build import _buildx_environment

        with tempfile.TemporaryDirectory() as tmp:
            auth = Path(tmp, "task-auth")
            state = Path(tmp, "persistent-buildx")
            with patch.dict(os.environ, {"LUMA_BUILDX_CONFIG": str(state)}):
                env = _buildx_environment(auth)

            self.assertEqual(env["DOCKER_CONFIG"], str(auth))
            self.assertEqual(env["BUILDX_CONFIG"], str(state))
            self.assertEqual(state.stat().st_mode & 0o777, 0o700)

    def test_buildx_builder_reuses_matching_proxy_driver_options(self):
        from luma.docker_build import _ensure_buildx_builder

        def fake_run(cmd, **_kwargs):
            if cmd[:3] == ["docker", "buildx", "inspect"]:
                return Mock(returncode=0, stdout="Name: luma-builder-egress\n")
            if cmd[:2] == ["docker", "inspect"]:
                return Mock(
                    returncode=0,
                    stdout=json.dumps(
                        [
                            "HTTP_PROXY=http://manager:7890",
                            "HTTPS_PROXY=http://manager:7890",
                            "NO_PROXY=localhost,127.0.0.1,100.64.0.0/10",
                        ]
                    ),
                )
            raise AssertionError(cmd)

        with patch("luma.docker_build.subprocess.run", side_effect=fake_run) as run:
            builder = _ensure_buildx_builder(
                "docker",
                proxy="http://manager:7890",
                no_proxy="localhost,127.0.0.1,100.64.0.0/10",
            )

        self.assertEqual(builder, "luma-builder-egress")
        self.assertEqual(run.call_count, 2)

    def test_buildx_builder_proxy_match_rejects_changed_no_proxy(self):
        from luma.docker_build import _buildx_builder_proxy_matches

        container_env = json.dumps(
            [
                "HTTP_PROXY=http://manager:7890",
                "HTTPS_PROXY=http://manager:7890",
                "NO_PROXY=localhost,127.0.0.1",
            ]
        )
        with patch(
            "luma.docker_build.subprocess.run",
            return_value=Mock(returncode=0, stdout=container_env),
        ):
            matches = _buildx_builder_proxy_matches(
                "docker",
                "luma-builder-egress",
                proxy="http://manager:7890",
                no_proxy="localhost,127.0.0.1,100.64.0.0/10",
            )

        self.assertFalse(matches)

    def test_buildx_builder_recreates_when_proxy_url_changes(self):
        from luma.docker_build import _ensure_buildx_builder

        calls = []
        docker_inspect_count = 0

        def fake_run(cmd, **_kwargs):
            nonlocal docker_inspect_count
            calls.append(cmd)
            if cmd[:3] == ["docker", "buildx", "inspect"]:
                return Mock(returncode=0, stdout="Name: luma-builder-egress\n")
            if cmd[:2] == ["docker", "inspect"]:
                docker_inspect_count += 1
                proxy = "http://aly:7890" if docker_inspect_count == 1 else "http://manager:7890"
                return Mock(
                    returncode=0,
                    stdout=json.dumps(
                        [f"HTTP_PROXY={proxy}", f"HTTPS_PROXY={proxy}", "NO_PROXY=localhost,127.0.0.1"]
                    ),
                )
            return Mock(returncode=0, stdout="ok\n")

        with patch("luma.docker_build.subprocess.run", side_effect=fake_run):
            builder = _ensure_buildx_builder(
                "docker",
                proxy="http://manager:7890",
                no_proxy="localhost,127.0.0.1",
            )

        self.assertEqual(builder, "luma-builder-egress")
        self.assertEqual(calls[2], ["docker", "buildx", "rm", "-f", "luma-builder-egress"])
        self.assertEqual(calls[3][:5], ["docker", "buildx", "create", "--name", "luma-builder-egress"])

    def test_buildx_builder_recreates_no_proxy_builder_with_proxy_options(self):
        from luma.docker_build import _ensure_buildx_builder

        calls = []
        docker_inspect_count = 0

        def fake_run(cmd, **_kwargs):
            nonlocal docker_inspect_count
            calls.append(cmd)
            if cmd[:3] == ["docker", "buildx", "inspect"]:
                return Mock(returncode=0, stdout="Name: luma-builder\n")
            if cmd[:2] == ["docker", "inspect"]:
                docker_inspect_count += 1
                container_env = [
                    "HTTP_PROXY=http://aly:7890",
                    "HTTPS_PROXY=http://aly:7890",
                    "NO_PROXY=localhost",
                ] if docker_inspect_count == 1 else []
                return Mock(returncode=0, stdout=json.dumps(container_env))
            return Mock(returncode=0, stdout="ok\n")

        with patch("luma.docker_build.subprocess.run", side_effect=fake_run):
            builder = _ensure_buildx_builder("docker", proxy="", no_proxy="localhost")

        self.assertEqual(builder, "luma-builder")
        self.assertEqual(calls[2], ["docker", "buildx", "rm", "-f", "luma-builder"])
        create_cmd = calls[3]
        self.assertNotIn("env.HTTP_PROXY=", " ".join(create_cmd))

    def test_buildx_build_recreates_missing_builder_and_retries(self):
        from luma.docker_build import _docker_buildx_build
        from luma.local import LocalResult

        progress: list[dict[str, str]] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docker_config = root / "docker-config"
            docker_config.mkdir()
            context_dir = root / "src"
            context_dir.mkdir()
            dockerfile = context_dir / "Dockerfile"
            dockerfile.write_text("FROM busybox\n", encoding="utf-8")

            with patch.dict(os.environ, {"LUMA_BUILDX_CONFIG": str(root / "buildx")}), patch(
                "luma.docker_build._run_process_streaming",
                side_effect=[
                    LocalResult(code=1, output='ERROR: no builder "luma-builder-egress" found\n'),
                    LocalResult(code=0, output="pushed\n"),
                ],
            ) as run, patch("luma.docker_build._ensure_buildx_builder", return_value="luma-builder-egress") as ensure:
                image = _docker_buildx_build(
                    docker="docker",
                    builder="luma-builder-egress",
                    docker_config=docker_config,
                    push_host="localhost:5000",
                    registry_host="100.64.0.70:5000",
                    repo="acme/app",
                    sha="abc123",
                    context_dir=context_dir,
                    dockerfile_path=dockerfile,
                    platform="linux/amd64",
                    proxy="http://127.0.0.1:7890",
                    build_timeout=1800,
                    progress=lambda event: progress.append(event),
                )

        self.assertEqual(image, "100.64.0.70:5000/acme/app:abc123")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(ensure.call_args.args, ("docker",))
        self.assertEqual(ensure.call_args.kwargs["proxy"], "http://127.0.0.1:7890")
        self.assertEqual(
            ensure.call_args.kwargs["no_proxy"],
            "localhost,127.0.0.1,::1,100.64.0.0/10,localhost:5000,100.64.0.70:5000,100.64.0.70",
        )
        self.assertTrue(ensure.call_args.kwargs["recreate"])
        self.assertEqual(ensure.call_args.kwargs["env"]["DOCKER_CONFIG"], str(docker_config))
        self.assertEqual(ensure.call_args.kwargs["env"]["BUILDX_CONFIG"], str(root / "buildx"))
        self.assertIn("recreating it and retrying once", progress[0]["line"])

    def test_buildx_build_streams_output_to_progress(self):
        from luma.docker_build import _docker_buildx_build
        from luma.local import LocalResult

        progress: list[dict[str, str]] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docker_config = root / "docker-config"
            docker_config.mkdir()
            context_dir = root / "src"
            context_dir.mkdir()
            dockerfile = context_dir / "Dockerfile"
            dockerfile.write_text("FROM busybox\n", encoding="utf-8")

            captured_command = []

            def fake_stream(command, **kwargs):
                captured_command.extend(command)
                kwargs["on_line"]("#1 [internal] load build definition")
                kwargs["on_line"]("#2 pushing layers")
                return LocalResult(code=0, output="#1 [internal] load build definition\n#2 pushing layers\n")

            with patch.dict(os.environ, {"LUMA_BUILDX_CONFIG": str(root / "buildx")}), patch(
                "luma.docker_build._run_process_streaming", side_effect=fake_stream
            ) as stream:
                image = _docker_buildx_build(
                    docker="docker",
                    builder="luma-builder",
                    docker_config=docker_config,
                    push_host="localhost:5000",
                    registry_host="100.64.0.70:5000",
                    repo="acme/app",
                    sha="abc123",
                    context_dir=context_dir,
                    dockerfile_path=dockerfile,
                    platform="linux/amd64",
                    proxy="",
                    build_timeout=1800,
                    progress=lambda event: progress.append(event),
                )

        self.assertEqual(image, "100.64.0.70:5000/acme/app:abc123")
        self.assertEqual(stream.call_args.kwargs["heartbeat_interval"], 15.0)
        self.assertEqual(
            stream.call_args.kwargs["heartbeat_message"],
            "Docker image build is still running",
        )
        self.assertNotIn("--push", captured_command)
        output_index = captured_command.index("--output")
        self.assertEqual(
            captured_command[output_index + 1],
            "type=image,push=true,registry.insecure=true",
        )
        self.assertEqual([event["line"] for event in progress], ["#1 [internal] load build definition", "#2 pushing layers"])

    def test_streaming_process_emits_idle_heartbeats(self):
        import sys

        from luma.docker_build import _run_process_streaming

        progress: list[str] = []
        result = _run_process_streaming(
            [sys.executable, "-c", "import time; time.sleep(0.35)"],
            timeout=2,
            on_line=progress.append,
            heartbeat_interval=0.05,
            heartbeat_message="Long operation is still running",
        )

        self.assertEqual(result.code, 0)
        self.assertTrue(progress)
        self.assertTrue(
            all(line.startswith("Long operation is still running (") for line in progress)
        )
        self.assertLessEqual(len(progress), 4)

    def test_docker_restart_recreates_and_waits_for_affected_nomad_allocations(self):
        from luma.control.server import _reconcile_allocations_after_docker_restart

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_config = _set_env("LUMA_CONTROL_CONFIG", str(root / "luma.yaml"))
            try:
                (root / "luma.yaml").write_text("defaults:\n  nomadAddr: http://127.0.0.1:4646\n", encoding="utf-8")
                state = {
                    "clusterId": "luma-test",
                    "nomadToken": "nomad-token",
                    "nodes": {
                        "cn-2": {
                            "name": "cn-2",
                            "nomadNodeId": "node-cn-2",
                            "agent": {"status": "online", "lastSeen": int(time.time()), "capabilities": []},
                        }
                    },
                }
                job_reads = 0
                calls = []

                def request(_client, method, path, body=None):
                    nonlocal job_reads
                    calls.append((method, path, body))
                    if (method, path) == ("GET", "/v1/allocation/alloc-old"):
                        return {
                            "ID": "alloc-old",
                            "JobID": "api",
                            "TaskGroup": "api",
                            "NodeID": "node-cn-2",
                            "ClientStatus": "running",
                            "DesiredStatus": "run",
                        }
                    if (method, path) == ("GET", "/v1/job/api/allocations"):
                        job_reads += 1
                        if job_reads == 1:
                            return [{"ID": "alloc-old", "TaskGroup": "api", "ClientStatus": "running", "DesiredStatus": "run"}]
                        return [{"ID": "alloc-new", "TaskGroup": "api", "ClientStatus": "running", "DesiredStatus": "run"}]
                    if (method, path) == ("POST", "/v1/allocation/alloc-old/stop"):
                        return {}
                    raise AssertionError((method, path, body))

                with patch("luma.control.server.NomadApi.request", request):
                    result = _reconcile_allocations_after_docker_restart(state, "cn-2", {"alloc-old"}, timeout=2)

                self.assertEqual(result["recreatedAllocationIds"], ["alloc-old"])
                self.assertEqual(result["jobs"], ["api"])
                self.assertIn(("POST", "/v1/allocation/alloc-old/stop", None), calls)
                self.assertGreaterEqual(job_reads, 2)
            finally:
                _restore_env("LUMA_CONTROL_CONFIG", old_config)

    def test_docker_restart_reconcile_rejects_allocation_from_another_node(self):
        from luma.control.server import _reconcile_allocations_after_docker_restart

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_config = _set_env("LUMA_CONTROL_CONFIG", str(root / "luma.yaml"))
            try:
                (root / "luma.yaml").write_text("defaults:\n  nomadAddr: http://127.0.0.1:4646\n", encoding="utf-8")
                state = {
                    "nomadToken": "nomad-token",
                    "nodes": {
                        "cn-2": {"name": "cn-2", "nomadNodeId": "node-cn-2"},
                        "home-2": {"name": "home-2", "nomadNodeId": "node-home-2"},
                    },
                }
                allocation = {
                    "ID": "alloc-other",
                    "JobID": "api",
                    "TaskGroup": "api",
                    "NodeID": "node-home-2",
                    "ClientStatus": "running",
                    "DesiredStatus": "run",
                }
                with patch("luma.control.server.NomadApi.request", return_value=allocation), self.assertRaisesRegex(
                    LumaError, "not cn-2"
                ):
                    _reconcile_allocations_after_docker_restart(state, "cn-2", {"alloc-other"}, timeout=1)
            finally:
                _restore_env("LUMA_CONTROL_CONFIG", old_config)

    def test_configure_docker_egress_proxy_only_restarts_when_content_changes(self):
        from luma.agent import configure_docker_egress_proxy

        executor = MagicMock()
        executor.sudo.return_value = "LUMA_DOCKER_CONFIG_CHANGED=1\n"
        with patch("luma.agent.node_agent_os", return_value="linux"), patch(
            "luma.agent.LocalExecutor", return_value=executor
        ), patch("luma.agent._active_nomad_docker_alloc_ids", return_value={"alloc-b", "alloc-a"}) as active_allocs:
            result = configure_docker_egress_proxy(
                proxy="http://10.0.0.2:7890",
                no_proxy="localhost,127.0.0.1,100.64.0.0/10",
            )

        script = executor.sudo.call_args.args[0]
        self.assertIn('cmp -s "$tmp" "$f"', script)
        self.assertIn('if [ -f "$f" ] && cmp -s "$tmp" "$f"', script)
        self.assertEqual(script.count("systemctl restart docker"), 1)
        self.assertTrue(result["changed"])
        self.assertTrue(result["dockerRestarted"])
        self.assertEqual(result["affectedAllocationIds"], ["alloc-a", "alloc-b"])
        active_allocs.assert_called_once_with(executor)

    def test_configure_docker_egress_proxy_reports_no_restart_when_content_matches(self):
        from luma.agent import configure_docker_egress_proxy

        executor = MagicMock()
        executor.sudo.return_value = "LUMA_DOCKER_CONFIG_CHANGED=0\n"
        with patch("luma.agent.node_agent_os", return_value="linux"), patch(
            "luma.agent.LocalExecutor", return_value=executor
        ), patch("luma.agent._active_nomad_docker_alloc_ids", return_value={"alloc-a"}):
            result = configure_docker_egress_proxy(
                proxy="http://10.0.0.2:7890",
                no_proxy="localhost,127.0.0.1,100.64.0.0/10",
            )

        self.assertFalse(result["changed"])
        self.assertFalse(result["dockerRestarted"])
        self.assertEqual(result["affectedAllocationIds"], [])
        self.assertIn("already configured", result["message"])

    def test_egress_proxy_for_cn_build_node_uses_manager_gateway(self):
        from luma.config import LumaConfig
        from luma.control.server import _egress_proxy_for_node

        config = LumaConfig({"defaults": {"nomadServer": "100.64.0.1:4647"}}, None)
        state = {"nodes": {"build-1": {"region": "cn", "agent": {"capabilities": ["native-arm-build-v1", "docker-build"]}}}}
        self.assertEqual(_egress_proxy_for_node(config, state, "build-1"), "http://100.64.0.1:7890")

    def test_egress_proxy_for_global_build_node_is_empty(self):
        from luma.config import LumaConfig
        from luma.control.server import _egress_proxy_for_node

        config = LumaConfig({"defaults": {"nomadServer": "100.64.0.1:4647"}}, None)
        state = {"nodes": {"build-2": {"region": "global", "agent": {"capabilities": ["native-arm-build-v1", "docker-build"]}}}}
        self.assertEqual(_egress_proxy_for_node(config, state, "build-2"), "")

    def test_egress_proxy_for_unknown_node_is_empty(self):
        from luma.config import LumaConfig
        from luma.control.server import _egress_proxy_for_node

        config = LumaConfig({"defaults": {"nomadServer": "100.64.0.1:4647"}}, None)
        self.assertEqual(_egress_proxy_for_node(config, {"nodes": {}}, "missing"), "")

    def test_build_proxy_request_missing_uses_auto_policy(self):
        from luma.control.server import _build_proxy_for_request

        with patch("luma.control.server._egress_proxy_for_node", return_value="http://manager:7890") as auto:
            proxy = _build_proxy_for_request(Mock(), {}, "builder", {})

        self.assertEqual(proxy, "http://manager:7890")
        auto.assert_called_once()

    def test_build_proxy_request_explicit_empty_is_direct(self):
        from luma.control.server import _build_proxy_for_request

        with patch("luma.control.server._egress_proxy_for_node") as auto:
            proxy = _build_proxy_for_request(Mock(), {}, "builder", {"proxy": ""})

        self.assertEqual(proxy, "")
        auto.assert_not_called()

    def test_build_proxy_request_direct_mode_is_direct_and_validated(self):
        from luma.control.server import _build_proxy_for_request

        with patch("luma.control.server._egress_proxy_for_node") as auto:
            proxy = _build_proxy_for_request(Mock(), {}, "builder", {"proxyMode": "direct"})

        self.assertEqual(proxy, "")
        auto.assert_not_called()
        with self.assertRaisesRegex(LumaError, "proxyMode must be auto or direct"):
            _build_proxy_for_request(Mock(), {}, "builder", {"proxyMode": "invalid"})



if __name__ == "__main__":
    unittest.main()
