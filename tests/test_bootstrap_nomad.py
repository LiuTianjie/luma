"""Manager bootstrap layers: Docker, Nomad, firewall, Tailscale and Control."""
import base64
import json
import unittest
from unittest.mock import Mock, patch

import yaml

from luma.config import LumaConfig
from luma.bootstrap import (
    _ensure_control_image,
    _ensure_control_image_pull_egress,
    _ensure_control_registry_direct_route,
    _resolve_control_image,
    deploy_control_stack,
    install_control_config,
    _merge_control_config,
    install_docker,
    refresh_manager_control_local,
    sync_nomad_tailscale_service_metadata,
    verify_local_nomad_node,
)
from luma.errors import LumaError


class NomadBootstrapTests(unittest.TestCase):
    def setUp(self):
        for patcher in (patch("luma.bootstrap.LocalExecutor.sudo", return_value=""), patch("luma.bootstrap.LocalExecutor.sudo_result", return_value=Mock(code=1, output="")), patch("luma.bootstrap.LocalExecutor.run_result", return_value=Mock(code=1, output="")), patch("luma.bootstrap._write_control_route", return_value="route")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_manager_config_merge_preserves_operator_providers_and_nested_defaults(self):
        existing = {
            "providers": {
                "dns": {
                    "type": "cloudflare",
                    "zone": "example.net",
                    "zoneId": "zone-id",
                    "apiTokenEnv": "CLOUDFLARE_API_TOKEN",
                }
            },
            "defaults": {"engine": "nomad", "routesRoot": "/opt/luma/routes"},
            "nodes": {"manager": {"host": "localhost", "roles": ["edge"]}},
        }
        incoming = {
            "defaults": {"engine": "nomad", "images": {"lumaControl": "example/control:new"}},
            "nodes": {"manager": {"host": "localhost"}},
        }

        merged = _merge_control_config(existing, incoming)

        self.assertEqual(merged["providers"], existing["providers"])
        self.assertEqual(merged["defaults"]["routesRoot"], "/opt/luma/routes")
        self.assertEqual(merged["defaults"]["images"]["lumaControl"], "example/control:new")
        self.assertEqual(merged["nodes"]["manager"]["roles"], ["edge"])

    def test_install_control_config_generates_config_without_local_path(self):
        config = LumaConfig({}, None)
        node = config.default_manager()
        if node is None:
            from luma.config import NodeConfig

            node = NodeConfig(
                name="manager",
                host="localhost",
                public_ip="127.0.0.1",
                region="cn",
                roles=["nomad-manager", "edge"],
            )
        remote = Mock()
        remote.write_secret.return_value = "Secret written: /opt/luma/luma.yaml"

        result = install_control_config(remote, config, node)

        self.assertEqual(result, "Secret written: /opt/luma/luma.yaml")
        content = remote.write_secret.call_args.args[0]
        data = yaml.safe_load(content)
        self.assertEqual(data["project"], "luma")
        self.assertEqual(data["nodes"]["manager"]["host"], "localhost")
        self.assertEqual(data["defaults"]["publicNetwork"], "public")

    def test_control_image_pull_failure_is_fatal(self):
        remote = Mock()
        remote.sudo.side_effect = Exception("pull failed")

        with self.assertRaisesRegex(LumaError, "failed to pull Luma Control image"):
            _ensure_control_image(remote, "ghcr.io/liutianjie/luma-control:latest")

        remote.upload.assert_not_called()
        docker_commands = [call.args[0] for call in remote.sudo.call_args_list]
        self.assertTrue(any("docker pull ghcr.io/liutianjie/luma-control:latest" in cmd for cmd in docker_commands))
        self.assertFalse(any("docker image inspect" in cmd for cmd in docker_commands))
        self.assertFalse(any("docker build" in cmd for cmd in docker_commands))

    def test_control_image_pull_retries_transient_registry_ingress_failure(self):
        remote = Mock()
        remote.sudo.side_effect = [
            Exception('Head "https://registry.example/v2/control/manifests/v1": EOF'),
            Exception("unexpected status code 502 Bad Gateway"),
            "",
        ]

        with patch("luma.bootstrap.time.sleep") as sleep:
            result = _ensure_control_image(remote, "registry.example/control:v1")

        self.assertEqual(result, "Control image pulled: registry.example/control:v1")
        self.assertEqual(remote.sudo.call_count, 3)
        self.assertEqual([item.args[0] for item in sleep.call_args_list], [2, 4])

    def test_control_image_prefetch_routes_internal_registry_direct_in_egress(self):
        remote = Mock()
        installed = yaml.safe_dump({"mixed-port": 7890, "rules": ["MATCH,EGRESS"]})
        remote.run_result.return_value = Mock(code=0, output="401")
        remote.sudo.return_value = base64.b64encode(installed.encode()).decode()
        remote.run.return_value = ""

        with patch("luma.bootstrap._docker_daemon_uses_egress_proxy", return_value=True), patch(
            "luma.bootstrap._wait_nomad_job", return_value="egress ready"
        ):
            result = _ensure_control_registry_direct_route(
                remote,
                "registry.example.net/luma-control:v1",
            )

        self.assertEqual(result, "Internal registry now bypasses external egress: registry.example.net")
        written = yaml.safe_load(remote.write_secret.call_args.args[0])
        self.assertEqual(
            written["rules"],
            ["DOMAIN,registry.example.net,DIRECT", "MATCH,EGRESS"],
        )
        self.assertTrue(any("luma.nomad_admin exec -- job restart -yes -on-error=fail egress" in call.args[0] for call in remote.sudo.call_args_list))

    def test_control_image_pulls_published_image_during_bootstrap(self):
        remote = Mock()
        remote.sudo.return_value = ""

        result = _ensure_control_image(remote, "ghcr.io/liutianjie/luma-control:latest")

        self.assertEqual(result, "Control image pulled: ghcr.io/liutianjie/luma-control:latest")
        self.assertEqual(remote.upload.call_count, 0)
        docker_commands = [call.args[0] for call in remote.sudo.call_args_list]
        self.assertTrue(any("docker pull ghcr.io/liutianjie/luma-control:latest" in cmd for cmd in docker_commands))
        self.assertFalse(any("docker build" in cmd for cmd in docker_commands))

    def test_control_image_pull_uses_ephemeral_registry_auth_and_deletes_it(self):
        remote = Mock()
        remote.sudo.return_value = ""

        result = _ensure_control_image(
            remote,
            "registry.example.net/luma-control:v1",
            registry_auth={
                "serverAddress": "registry.example.net",
                "username": "luma-pull",
                "password": "secret-value",
            },
        )

        self.assertEqual(result, "Control image pulled: registry.example.net/luma-control:v1")
        config = json.loads(remote.write_secret.call_args.args[0])
        encoded = config["auths"]["registry.example.net"]["auth"]
        self.assertEqual(base64.b64decode(encoded).decode(), "luma-pull:secret-value")
        self.assertNotIn("secret-value", " ".join(str(call.args) for call in remote.sudo.call_args_list))
        pull_command = remote.sudo.call_args_list[0].args[0]
        self.assertIn("DOCKER_CONFIG=/run/luma/control-image-auth-", pull_command)
        self.assertIn("docker pull registry.example.net/luma-control:v1", pull_command)
        self.assertIn("rm -rf /run/luma/control-image-auth-", remote.sudo.call_args_list[-1].args[0])
        self.assertFalse(remote.sudo.call_args_list[-1].kwargs["check"])

    def test_control_latest_image_resolves_to_pulled_repo_digest(self):
        remote = Mock()
        remote.run_result.return_value = Mock(code=0, output="Status = running\n")
        remote.sudo_result.return_value = Mock(code=0, output="Status = running\n")

        def sudo(command):
            if "docker info --format" in command:
                return "HTTPProxy=http://127.0.0.1:7890 HTTPSProxy=http://127.0.0.1:7890\n"
            if "docker pull" in command:
                return ""
            if "docker image inspect --format" in command:
                return '["ghcr.io/liutianjie/luma-control@sha256:abc123","mirror.local/luma-control@sha256:def456"]\n'
            return ""

        remote.sudo.side_effect = sudo

        image, result = _resolve_control_image(remote, "ghcr.io/liutianjie/luma-control:latest")

        self.assertEqual(image, "ghcr.io/liutianjie/luma-control@sha256:abc123")
        self.assertIn("Control image pulled: ghcr.io/liutianjie/luma-control:latest", result)
        self.assertIn("resolved digest: ghcr.io/liutianjie/luma-control@sha256:abc123", result)

    def test_control_pinned_image_does_not_require_repo_digest_lookup(self):
        remote = Mock()
        remote.run_result.return_value = Mock(code=0, output="Status = running\n")
        remote.sudo_result.return_value = Mock(code=0, output="Status = running\n")

        def sudo(command):
            if "docker info --format" in command:
                return "HTTPProxy=http://127.0.0.1:7890 HTTPSProxy=http://127.0.0.1:7890\n"
            return ""

        remote.sudo.side_effect = sudo

        image, result = _resolve_control_image(remote, "ghcr.io/liutianjie/luma-control@sha256:abc123")

        self.assertEqual(image, "ghcr.io/liutianjie/luma-control@sha256:abc123")
        self.assertIn("Control image pull egress ready for ghcr.io", result)
        self.assertIn("Control image pulled: ghcr.io/liutianjie/luma-control@sha256:abc123", result)
        docker_commands = [call.args[0] for call in remote.sudo.call_args_list]
        self.assertFalse(any("docker image inspect --format" in cmd for cmd in docker_commands))

    def test_control_image_pull_configures_docker_daemon_egress_proxy(self):
        remote = Mock()
        remote.run_result.return_value = Mock(code=0, output="Status = running\n")
        remote.sudo_result.return_value = Mock(code=0, output="Status = running\n")
        info_calls = 0

        def sudo(command):
            nonlocal info_calls
            if "docker info --format" in command:
                info_calls += 1
                if info_calls == 1:
                    return "HTTPProxy= HTTPSProxy=\n"
                return "HTTPProxy=http://127.0.0.1:7890 HTTPSProxy=http://127.0.0.1:7890\n"
            if "systemctl restart docker" in command:
                return ""
            return ""

        remote.sudo.side_effect = sudo

        result = _ensure_control_image_pull_egress(remote, "ghcr.io/liutianjie/luma-control:latest")

        self.assertEqual(result, "Control image pull egress configured for ghcr.io: Docker daemon proxy http://127.0.0.1:7890")
        self.assertTrue(any("luma.nomad_admin exec -- job status -short egress" in call.args[0] for call in remote.sudo_result.call_args_list))
        docker_commands = [call.args[0] for call in remote.sudo.call_args_list]
        self.assertTrue(any("HTTP_PROXY=http://127.0.0.1:7890" in cmd for cmd in docker_commands))
        self.assertTrue(any("NO_PROXY=localhost,127.0.0.1" in cmd for cmd in docker_commands))

    def test_control_image_pull_requires_running_egress_gateway(self):
        remote = Mock()
        remote.sudo_result.return_value = Mock(code=1, output="")

        with self.assertRaisesRegex(LumaError, "control image pull egress requires a running Nomad egress job"):
            _ensure_control_image_pull_egress(remote, "ghcr.io/liutianjie/luma-control:latest")

        self.assertIn("luma.nomad_admin exec -- job status -short egress", remote.sudo_result.call_args.args[0])
        remote.sudo.assert_not_called()

    def test_control_stack_deploy_uses_resolved_digest_image(self):
        digest_image = "ghcr.io/liutianjie/luma-control@sha256:abc123"
        remote = Mock()
        remote.run_result.return_value = Mock(code=0, output="Status = running\n")
        remote.sudo_result.return_value = Mock(code=0, output="Status = running\n")
        remote.sudo.return_value = ""
        submitted = {}
        progress = []

        def capture_job(_remote, job_json, job_id):
            submitted["job"] = job_json
            submitted["jobId"] = job_id
            return f"Nomad job deployed: {job_id}"

        config = LumaConfig(
            {"defaults": {"images": {"lumaControl": "ghcr.io/liutianjie/luma-control:latest"}}},
            None,
        )

        with patch(
            "luma.bootstrap._ensure_control_image_pull_egress",
            return_value="Control image pull egress ready for ghcr.io: Docker daemon proxy http://127.0.0.1:7890",
        ), patch("luma.bootstrap._ensure_control_image", return_value="Control image pulled: ghcr.io/liutianjie/luma-control:latest"), patch(
            "luma.bootstrap._control_image_repo_digest", return_value=digest_image
        ), patch(
            "luma.bootstrap._nomad_tmpfs_compat_status", return_value="Nomad tmpfs compatibility ok"
        ), patch(
            "luma.bootstrap._deploy_nomad_job", side_effect=capture_job
        ), patch(
            "luma.bootstrap._wait_nomad_job", return_value="Nomad job running: luma-control"
        ):
            result = deploy_control_stack(remote, config, "luma.example.com", emit=progress.append)

        self.assertIn("Control image pull egress ready for ghcr.io", result[0])
        self.assertEqual(result[1], "Control image pulled: ghcr.io/liutianjie/luma-control:latest")
        self.assertEqual(result[2], f"Control image digest resolved: {digest_image}")
        self.assertEqual(result[3], "Nomad tmpfs compatibility ok")
        self.assertEqual(result[4], "Nomad job deployed: luma-control")
        self.assertEqual(result[5], "Nomad job running: luma-control")
        progress_text = "\n".join(progress)
        self.assertIn("[start] Ensure control image pull egress", progress_text)
        self.assertIn("[start] Pull Luma control image", progress_text)
        self.assertIn("[start] Resolve Luma control image digest", progress_text)
        self.assertIn("[start] Check Nomad tmpfs compatibility", progress_text)
        self.assertEqual(submitted["jobId"], "luma-control")
        self.assertIn(f'"image": "{digest_image}"', submitted["job"])

    def test_control_stack_deploy_can_skip_pull_egress_precheck(self):
        from luma.bootstrap import DEFAULT_CONTROL_IMAGE

        remote = Mock()
        remote.run_result.return_value = Mock(code=0, output="Status = running\n")
        remote.sudo_result.return_value = Mock(code=0, output="Status = running\n")
        remote.sudo.return_value = ""
        submitted = {}
        progress = []

        def capture_job(_remote, job_json, job_id):
            submitted["job"] = job_json
            return f"Nomad job deployed: {job_id}"

        config = LumaConfig({}, None)

        with patch("luma.bootstrap._ensure_control_image_pull_egress") as ensure_egress, patch(
            "luma.bootstrap._ensure_control_image",
            return_value=f"Control image pulled: {DEFAULT_CONTROL_IMAGE}",
        ), patch("luma.bootstrap._control_image_repo_digest") as resolve_digest, patch(
            "luma.bootstrap._nomad_tmpfs_compat_status", return_value="Nomad tmpfs compatibility ok"
        ), patch(
            "luma.bootstrap._deploy_nomad_job", side_effect=capture_job
        ), patch(
            "luma.bootstrap._wait_nomad_job", return_value="Nomad job running: luma-control"
        ):
            result = deploy_control_stack(
                remote,
                config,
                "luma.example.com",
                emit=progress.append,
                require_pull_egress=False,
            )

        ensure_egress.assert_not_called()
        resolve_digest.assert_not_called()
        self.assertEqual(result[0], f"Control image pulled: {DEFAULT_CONTROL_IMAGE}")
        self.assertEqual(result[1], "Nomad tmpfs compatibility ok")
        self.assertNotIn("[start] Ensure control image pull egress", "\n".join(progress))
        self.assertIn(f'"image": "{DEFAULT_CONTROL_IMAGE}"', submitted["job"])


    def test_manager_control_refresh_updates_ingress_without_recreating_other_core_stacks(self):
        config = LumaConfig(
            {
                "defaults": {"engine": "nomad"},
                "nodes": {
                    "manager": {
                        "host": "localhost",
                        "publicIp": "127.0.0.1",
                        "roles": ["nomad-manager", "edge"],
                    }
                }
            },
            None,
        )
        node = config.get_node("manager")
        state = {
            "clusterId": "luma-test",
            "deployToken": "deploy",
            "joinToken": "join",
            "deployments": {
                "services": {},
                "compose": {
                    "ledger": {
                        "status": "active",
                        "tcpRelayPorts": [3306],
                    }
                },
            },
        }
        with patch("luma.bootstrap.local_host_name", return_value="manager-host"), patch(
            "luma.bootstrap.local_nomad_node_info", return_value=("manager-host", "nomad-node-id")
        ), patch(
            "luma.bootstrap.install_control_config", return_value="config"
        ) as install_config, patch("luma.bootstrap.install_control_state", return_value="state") as install_state, patch(
            "luma.bootstrap.deploy_control_stack", return_value=["control"]
        ) as deploy_control, patch(
            "luma.bootstrap._prefetch_control_image_for_manager_refresh", return_value="control image prefetched"
        ) as prefetch, patch(
            "luma.bootstrap.configure_firewall", return_value="firewall"
        ) as configure_fw, patch(
            "luma.bootstrap._deploy_nomad_job", return_value="traefik deployed"
        ) as deploy_nomad, patch(
            "luma.bootstrap._wait_nomad_job", return_value="traefik ready"
        ), patch(
            "luma.bootstrap.install_docker"
        ) as docker, patch("luma.bootstrap.setup_egress") as egress, patch(
            "luma.bootstrap._refresh_core_services"
        ) as refresh_core, patch(
            "luma.bootstrap.sync_nomad_tailscale_service_metadata", return_value="metadata"
        ) as sync_metadata, patch(
            "luma.bootstrap.configure_tailscale_watchdog", return_value="watchdog"
        ) as watchdog, patch("luma.bootstrap.configure_journald_limit", return_value="journald limited") as journald:
            result = refresh_manager_control_local(config, node, "luma.example.com", state)

        self.assertIn("firewall", result)
        self.assertIn("traefik ready", result)
        self.assertIn("metadata", result)
        self.assertIn("watchdog", result)
        self.assertIn("journald limited", result)
        journald.assert_called_once()
        self.assertIn("control image prefetched", result)
        self.assertIn("config", result)
        self.assertIn("state", result)
        self.assertIn("control", result)
        self.assertEqual(state["domain"], "luma.example.com")
        self.assertEqual(state["nodes"]["manager"]["nomadNodeId"], "nomad-node-id")
        self.assertNotIn("managerAddr", state)
        install_config.assert_called_once()
        install_state.assert_called_once()
        deploy_control.assert_called_once()
        self.assertTrue(deploy_control.call_args.kwargs["control_image_prepared"])
        prefetch.assert_called_once()
        configure_fw.assert_called_once()
        self.assertEqual(configure_fw.call_args.kwargs["tcp_ports"], [3306])
        deploy_nomad.assert_called_once()
        self.assertIn("--entrypoints.tcp-3306.address=:3306", deploy_nomad.call_args.args[1])
        watchdog.assert_called_once()
        sync_metadata.assert_called_once()
        docker.assert_not_called()
        egress.assert_not_called()
        refresh_core.assert_not_called()

    def test_nomad_manager_control_refresh_uses_luma_node_name(self):
        config = LumaConfig(
            {
                "defaults": {"engine": "nomad"},
                "nodes": {
                    "aly": {
                        "host": "iZ0jl8auywzycory05d9cuZ",
                        "publicIp": "127.0.0.1",
                        "region": "cn",
                        "roles": ["nomad-manager", "edge"],
                    }
                },
            },
            None,
        )
        node = config.get_node("aly")
        state = {
            "clusterId": "luma-test",
            "deployToken": "deploy",
            "joinToken": "join",
            "nodes": {
                "iZ0jl8auywzycory05d9cuZ": {
                    "region": "cn",
                    "aliases": ["old-manager"],
                }
            },
        }
        with patch("luma.bootstrap.local_host_name", return_value="iZ0jl8auywzycory05d9cuZ"), patch(
            "luma.bootstrap.local_nomad_node_info", return_value=("iZ0jl8auywzycory05d9cuZ", "node-id")
        ), patch("luma.bootstrap._tailscale_ip", return_value="100.64.0.125"), patch(
            "luma.bootstrap.install_control_config", return_value="config"
        ), patch("luma.bootstrap.install_control_state", return_value="state"), patch(
            "luma.bootstrap.deploy_control_stack", return_value=["control"]
        ) as deploy_control, patch(
            "luma.bootstrap._prefetch_control_image_for_manager_refresh", return_value="control image prefetched"
        ), patch("luma.bootstrap.configure_firewall", return_value="firewall"), patch(
            "luma.bootstrap._deploy_nomad_job", return_value="traefik deployed"
        ), patch("luma.bootstrap._wait_nomad_job", return_value="traefik ready"), patch(
            "luma.bootstrap.sync_nomad_tailscale_service_metadata", return_value="metadata"
        ), patch(
            "luma.bootstrap.configure_tailscale_watchdog", return_value="watchdog"
        ), patch("luma.bootstrap.configure_journald_limit", return_value="journald"
        ):
            refresh_manager_control_local(config, node, "luma.example.com", state)

        deploy_control.assert_called_once()
        self.assertEqual(deploy_control.call_args.kwargs["node_name"], "aly")
        self.assertTrue(deploy_control.call_args.kwargs["control_image_prepared"])
        self.assertIn("aly", state["nodes"])
        self.assertNotIn("iZ0jl8auywzycory05d9cuZ", state["nodes"])
        self.assertEqual(state["nodes"]["aly"]["displayName"], "aly")
        self.assertIn("iZ0jl8auywzycory05d9cuZ", state["nodes"]["aly"]["aliases"])
        self.assertIn("old-manager", state["nodes"]["aly"]["aliases"])
        self.assertNotIn("managerAddr", state)

    def test_nomad_manager_control_refresh_prefers_existing_nomad_meta_over_hostname_config(self):
        config = LumaConfig(
            {
                "defaults": {"engine": "nomad"},
                "nodes": {
                    "iZ0jl8auywzycory05d9cuZ": {
                        "host": "localhost",
                        "publicIp": "127.0.0.1",
                        "region": "cn",
                        "roles": ["nomad-manager", "edge"],
                    }
                },
            },
            None,
        )
        node = config.get_node("iZ0jl8auywzycory05d9cuZ")
        state = {
            "clusterId": "luma-test",
            "deployToken": "deploy",
            "joinToken": "join",
            "nodes": {
                "aly": {
                    "region": "cn",
                    "nodeId": "node-id",
                    "labels": {"luma.node.name": "aly", "luma.node.id": "node-id"},
                }
            },
        }
        with patch("luma.bootstrap.local_host_name", return_value="iZ0jl8auywzycory05d9cuZ"), patch(
            "luma.bootstrap.local_nomad_node_info", return_value=("aly", "node-id")
        ), patch("luma.bootstrap._tailscale_ip", return_value="100.64.0.125"), patch(
            "luma.bootstrap.install_control_config", return_value="config"
        ), patch("luma.bootstrap.install_control_state", return_value="state"), patch(
            "luma.bootstrap.deploy_control_stack", return_value=["control"]
        ) as deploy_control, patch(
            "luma.bootstrap._prefetch_control_image_for_manager_refresh", return_value="control image prefetched"
        ), patch("luma.bootstrap.configure_firewall", return_value="firewall"), patch(
            "luma.bootstrap._deploy_nomad_job", return_value="traefik deployed"
        ), patch("luma.bootstrap._wait_nomad_job", return_value="traefik ready"), patch(
            "luma.bootstrap.sync_nomad_tailscale_service_metadata", return_value="metadata"
        ), patch(
            "luma.bootstrap.configure_tailscale_watchdog", return_value="watchdog"
        ), patch("luma.bootstrap.configure_journald_limit", return_value="journald"
        ):
            refresh_manager_control_local(config, node, "luma.example.com", state)

        deploy_control.assert_called_once()
        self.assertEqual(deploy_control.call_args.kwargs["node_name"], "aly")
        self.assertTrue(deploy_control.call_args.kwargs["control_image_prepared"])
        self.assertIn("aly", state["nodes"])
        self.assertNotIn("iZ0jl8auywzycory05d9cuZ", state["nodes"])
        self.assertEqual(state["nodes"]["aly"]["displayName"], "aly")
        self.assertIn("iZ0jl8auywzycory05d9cuZ", state["nodes"]["aly"]["aliases"])
        self.assertNotIn("managerAddr", state)

    def test_manager_syncs_ready_nomad_nodes_with_tailscale_service_metadata(self):
        remote = Mock()
        remote.run_result.side_effect = [
            Mock(
                code=0,
                output=json.dumps(
                    [
                        {
                            "ID": "node-manager",
                            "Status": "ready",
                            "Address": "100.64.0.11",
                        },
                        {
                            "ID": "node-cn-2",
                            "Status": "ready",
                            "Address": "100.64.0.13",
                        },
                        {
                            "ID": "node-down",
                            "Status": "down",
                            "Address": "100.64.0.9",
                        },
                    ]
                ),
            ),
            Mock(code=0, output="Metadata updated"),
            Mock(code=0, output="Metadata updated"),
        ]

        result = sync_nomad_tailscale_service_metadata(remote)

        self.assertEqual(result, "Nomad Tailscale service metadata applied to 2 ready node(s)")
        commands = [call.args[0] for call in remote.run_result.call_args_list[1:]]
        self.assertIn(
            "nomad node meta apply -node-id node-manager luma_tailscale_ip=100.64.0.11",
            commands,
        )
        self.assertIn(
            "nomad node meta apply -node-id node-cn-2 luma_tailscale_ip=100.64.0.13",
            commands,
        )

    def test_manager_metadata_sync_defers_unreachable_nodes_during_update(self):
        remote = Mock()
        remote.run_result.side_effect = [
            Mock(
                code=0,
                output=json.dumps(
                    [
                        {
                            "ID": "node-lab",
                            "Status": "ready",
                            "Address": "100.64.0.14",
                        }
                    ]
                ),
            ),
            Mock(code=1, output="Unexpected response code: 404 (No path to node)"),
        ]

        result = sync_nomad_tailscale_service_metadata(remote, strict=False)

        self.assertIn("1 unreachable node(s) deferred", result)

    def test_verify_nomad_node_accepts_tailscale_http_address(self):
        remote = Mock()
        remote.sudo_result.return_value = Mock(code=0, output="ready\n")

        result = verify_local_nomad_node(remote, http_addrs=["100.64.0.14"])

        self.assertEqual(result, "Nomad agent ready")
        command = remote.sudo_result.call_args.args[0]
        self.assertIn("luma.nomad_admin local-info --address http://127.0.0.1:4646", command)
        self.assertIn("luma.nomad_admin local-info --address http://100.64.0.14:4646", command)

    def test_install_docker_repairs_known_bad_apt_mirror(self):
        import os

        remote = Mock()
        remote.run_result.return_value = Mock(code=0, output="Linux\n")
        remote.sudo_result.return_value = Mock(code=1, output="")
        remote.sudo.return_value = ""

        # Default behavior must NOT rewrite /etc/apt/sources.list* to Aliyun.
        with patch.dict(os.environ, {"LUMA_APT_MIRROR": ""}, clear=False):
            result = install_docker(remote)
        self.assertEqual(result, "Docker installed")
        default_cmd = remote.sudo.call_args.args[0]
        self.assertIn("command -v apt-get", default_cmd)
        self.assertNotIn("mirrors.aliyun.com/ubuntu", default_cmd)
        self.assertNotIn("sed -i", default_cmd)
        self.assertIn("apt-get install -y docker.io docker-compose-v2", default_cmd)
        self.assertNotIn("apt-get install -y docker.io docker-compose-v2 curl ca-certificates ufw python3-yaml || true", default_cmd)

        # Explicit apt_mirror="aliyun" opts in to Aliyun mirror repair.
        remote.sudo.reset_mock()
        install_docker(remote, apt_mirror="aliyun")
        optin_cmd = remote.sudo.call_args.args[0]
        self.assertIn("mirrors.ivolces.com/ubuntu", optin_cmd)
        self.assertIn("mirrors.aliyun.com/ubuntu", optin_cmd)

        # LUMA_APT_MIRROR=aliyun also opts in.
        remote.sudo.reset_mock()
        with patch.dict(os.environ, {"LUMA_APT_MIRROR": "aliyun"}, clear=False):
            install_docker(remote)
        env_cmd = remote.sudo.call_args.args[0]
        self.assertIn("mirrors.aliyun.com/ubuntu", env_cmd)

    def test_install_docker_on_macos_requires_docker_cli(self):
        remote = Mock()
        remote.run_result.side_effect = [
            Mock(code=0, output="Darwin\n"),
            Mock(code=1, output=""),
        ]

        with self.assertRaisesRegex(LumaError, "Install Docker Desktop"):
            install_docker(remote)

    def test_install_docker_on_macos_requires_running_daemon(self):
        remote = Mock()
        remote.run_result.side_effect = [
            Mock(code=0, output="Darwin\n"),
            Mock(code=0, output=""),
            Mock(code=1, output=""),
        ]

        with self.assertRaisesRegex(LumaError, "Start Docker Desktop"):
            install_docker(remote)


class BootstrapAndEgressHardeningTests(unittest.TestCase):
    def test_egress_config_sets_secret_and_loopback_dns(self):
        from luma.egress import minimal_mihomo_config_from_bytes

        subscription = yaml.safe_dump(
            {"proxies": [{"name": "p1", "type": "trojan", "server": "example.com", "port": 443, "password": "x"}]}
        ).encode("utf-8")
        generated = yaml.safe_load(minimal_mihomo_config_from_bytes(subscription))
        self.assertEqual(generated["external-controller"], "127.0.0.1:9090")
        self.assertTrue(isinstance(generated.get("secret"), str) and len(generated["secret"]) >= 32)
        self.assertEqual(generated["dns"]["listen"], "127.0.0.1:1053")

        with patch.dict("os.environ", {"LUMA_EGRESS_SECRET": "explicit-secret-token"}):
            generated_env = yaml.safe_load(minimal_mihomo_config_from_bytes(subscription))
        self.assertEqual(generated_env["secret"], "explicit-secret-token")

    def test_egress_url_config_uses_proxy_providers_with_failover_and_hardening(self):
        from unittest.mock import MagicMock
        from luma.egress import minimal_mihomo_config_from_url

        subscription = yaml.safe_dump(
            {"proxies": [{"name": "p1", "type": "trojan", "server": "example.com", "port": 443, "password": "x"}]}
        ).encode("utf-8")
        response = MagicMock()
        response.read.return_value = subscription
        cm = MagicMock()
        cm.__enter__.return_value = response
        cm.__exit__.return_value = False

        with patch("luma.egress.urllib.request.urlopen", return_value=cm):
            generated = yaml.safe_load(minimal_mihomo_config_from_url("https://sub.example.com/mihomo"))

        self.assertEqual(generated["external-controller"], "127.0.0.1:9090")
        self.assertTrue(isinstance(generated.get("secret"), str) and len(generated["secret"]) >= 32)
        self.assertEqual(generated["dns"]["listen"], "127.0.0.1:1053")
        self.assertNotIn("proxies", generated)
        provider = generated["proxy-providers"]["egress-sub"]
        self.assertEqual(provider["type"], "http")
        self.assertEqual(provider["url"], "https://sub.example.com/mihomo")
        self.assertEqual(provider["path"], "./providers/egress-sub.yaml")
        self.assertTrue(provider["health-check"]["enable"])
        groups = {group["name"]: group for group in generated["proxy-groups"]}
        self.assertEqual(groups["EGRESS-AUTO"]["type"], "url-test")
        self.assertEqual(groups["EGRESS-AUTO"]["use"], ["egress-sub"])
        self.assertEqual(groups["EGRESS"]["type"], "fallback")
        self.assertEqual(groups["EGRESS"]["proxies"], ["EGRESS-AUTO"])
        self.assertEqual(groups["EGRESS"]["use"], ["egress-sub"])
        self.assertEqual(generated["rules"], ["MATCH,EGRESS"])

    def test_write_control_route_stages_and_renames_atomically(self):
        from luma.bootstrap import _write_control_route
        from luma.config import NodeConfig

        remote = Mock()
        config = LumaConfig({}, None)
        node = NodeConfig(name="manager", host="localhost", public_ip="127.0.0.1", region="cn", roles=["nomad-manager"])
        _write_control_route(remote, config, "luma.example.com", node)
        self.assertEqual(remote.sudo.call_count, 2)
        for call in remote.sudo.call_args_list:
            cmd = call.args[0]
            self.assertIn("/opt/luma/.luma-route-staging", cmd)
            self.assertIn("mktemp", cmd)
            self.assertIn("mv -f", cmd)
            self.assertNotIn("base64 -d > /opt/luma/routes/", cmd)

    def test_wait_nomad_job_waits_for_deployment_and_fails_fast_on_failed_deployment(self):
        from luma.bootstrap import _wait_nomad_job

        remote = Mock()
        in_progress = (
            "ID = luma-control\n"
            "Status = running\n"
            "Version = 3\n\n"
            "Latest Deployment\n"
            "ID = dep-1\n"
            "Status = running\n"
            "Description = Deployment is running\n"
        )
        succeeded = (
            "ID = luma-control\n"
            "Status = running\n"
            "Version = 3\n\n"
            "Latest Deployment\n"
            "ID = dep-1\n"
            "Status = successful\n"
            "Description = Deployment completed successfully\n"
        )
        remote.sudo_result.side_effect = [
            Mock(code=0, output=in_progress),
            Mock(code=0, output=succeeded),
        ]
        with patch("luma.bootstrap.time.sleep") as sleep:
            msg = _wait_nomad_job(remote, "luma-control", timeout=30, expected_version=3)
        self.assertEqual(msg, "Nomad job running: luma-control")
        self.assertEqual(remote.sudo_result.call_count, 2)
        sleep.assert_called_once_with(4)

        failed = (
            "ID = luma-control\n"
            "Status = running\n"
            "Version = 4\n\n"
            "Latest Deployment\n"
            "ID = dep-2\n"
            "Status = failed\n"
            "Description = Failed due to unhealthy allocations - reverting to job version 3\n"
        )
        remote.sudo_result.side_effect = [Mock(code=0, output=failed)]
        with self.assertRaisesRegex(LumaError, "deployment failed"):
            _wait_nomad_job(remote, "luma-control", timeout=30)

    def test_apply_docker_mirror_and_core_image_defaults_and_precedence(self):
        import os
        from luma import __version__
        from luma.bootstrap import (
            DEFAULT_CONTROL_IMAGE,
            DEFAULT_EGRESS_IMAGE,
            DEFAULT_TRAEFIK_IMAGE,
            _apply_docker_mirror,
            _control_image,
            _core_image,
            _egress_image,
            _traefik_image,
        )

        self.assertEqual(DEFAULT_TRAEFIK_IMAGE, "traefik:v3.6")
        self.assertEqual(DEFAULT_EGRESS_IMAGE, "metacubex/mihomo:v1.19.35")
        self.assertEqual(DEFAULT_CONTROL_IMAGE, f"ghcr.io/liutianjie/luma-control:v{__version__}")

        # Empty mirror leaves upstream image unchanged.
        self.assertEqual(_apply_docker_mirror("traefik:v3.6", ""), "traefik:v3.6")
        self.assertEqual(_apply_docker_mirror("metacubex/mihomo:v1.19.35", "   "), "metacubex/mihomo:v1.19.35")

        # Scheme and trailing slash are stripped; single-segment adds library/.
        self.assertEqual(
            _apply_docker_mirror("traefik:v3.6", "https://docker.1panel.live/"),
            "docker.1panel.live/library/traefik:v3.6",
        )
        self.assertEqual(
            _apply_docker_mirror("metacubex/mihomo:v1.19.35", "http://docker.1panel.live///"),
            "docker.1panel.live/metacubex/mihomo:v1.19.35",
        )

        # Images with explicit registry hosts are untouched.
        for explicit in (
            DEFAULT_CONTROL_IMAGE,
            "localhost:5000/my-app:v1",
            "localhost/my-app:v1",
            "registry.example.com/my-app:v1",
            "docker.1panel.live/library/traefik:v3.6",
        ):
            self.assertEqual(_apply_docker_mirror(explicit, "docker.1panel.live"), explicit)

        # Invalid mirror values with whitespace or control chars are rejected.
        for bad in ("docker.1panel.live bad", "docker.1panel.live\nfoo", "docker.1panel.live\x00"):
            with self.assertRaises(LumaError):
                _apply_docker_mirror("traefik:v3.6", bad)

        clean_env = {
            "LUMA_TRAEFIK_IMAGE": "",
            "LUMA_EGRESS_IMAGE": "",
            "LUMA_CONTROL_IMAGE": "",
            "LUMA_DOCKER_MIRROR": "",
        }
        empty_cfg = LumaConfig({}, None)
        with patch.dict(os.environ, clean_env, clear=False):
            self.assertEqual(_traefik_image(empty_cfg), "traefik:v3.6")
            self.assertEqual(_egress_image(empty_cfg), "metacubex/mihomo:v1.19.35")
            self.assertEqual(_control_image(empty_cfg), DEFAULT_CONTROL_IMAGE)

        # LUMA_DOCKER_MIRROR rewrites Docker Hub defaults, leaves ghcr.io untouched.
        with patch.dict(os.environ, {**clean_env, "LUMA_DOCKER_MIRROR": "https://docker.1panel.live/"}, clear=False):
            self.assertEqual(_traefik_image(empty_cfg), "docker.1panel.live/library/traefik:v3.6")
            self.assertEqual(_egress_image(empty_cfg), "docker.1panel.live/metacubex/mihomo:v1.19.35")
            self.assertEqual(_control_image(empty_cfg), DEFAULT_CONTROL_IMAGE)

        # Precedence: config.defaults.images[key] > env_name > defaults.images.dockerMirror > LUMA_DOCKER_MIRROR.
        mirror_cfg = LumaConfig({"defaults": {"images": {"dockerMirror": "mirror.corp.local"}}}, None)
        with patch.dict(os.environ, {**clean_env, "LUMA_DOCKER_MIRROR": "docker.1panel.live"}, clear=False):
            self.assertEqual(_traefik_image(mirror_cfg), "mirror.corp.local/library/traefik:v3.6")
            self.assertEqual(_egress_image(mirror_cfg), "mirror.corp.local/metacubex/mihomo:v1.19.35")

        with patch.dict(
            os.environ,
            {**clean_env, "LUMA_DOCKER_MIRROR": "docker.1panel.live", "LUMA_TRAEFIK_IMAGE": "custom/traefik:3.7"},
            clear=False,
        ):
            self.assertEqual(_core_image(mirror_cfg, "traefik", "LUMA_TRAEFIK_IMAGE", DEFAULT_TRAEFIK_IMAGE), "custom/traefik:3.7")

        explicit_cfg = LumaConfig(
            {"defaults": {"images": {"traefik": "corp.io/traefik:pinned", "dockerMirror": "mirror.corp.local"}}},
            None,
        )
        with patch.dict(
            os.environ,
            {**clean_env, "LUMA_TRAEFIK_IMAGE": "custom/traefik:3.7", "LUMA_DOCKER_MIRROR": "docker.1panel.live"},
            clear=False,
        ):
            self.assertEqual(_traefik_image(explicit_cfg), "corp.io/traefik:pinned")

    def test_configure_dns_supports_luma_dns_servers_env_override(self):
        import os
        from luma.bootstrap import configure_dns

        remote = Mock()
        remote.run_result.return_value = Mock(code=0, output="Linux\n")
        remote.sudo.return_value = ""
        with patch.dict(os.environ, {"LUMA_DNS_SERVERS": "1.1.1.1, 8.8.8.8"}, clear=False):
            result = configure_dns(remote)
        self.assertEqual(result, "DNS resolvers configured")
        cmd = remote.sudo.call_args.args[0]
        self.assertIn("DNS=1.1.1.1 8.8.8.8", cmd)
        self.assertIn('resolvectl dns "$iface" 1.1.1.1 8.8.8.8', cmd)

        with patch.dict(os.environ, {"LUMA_DNS_SERVERS": "not-an-ip"}, clear=False):
            with self.assertRaises(LumaError):
                configure_dns(remote)

    def test_configure_firewall_allows_direct_terminal_on_tailscale_only(self):
        from luma.bootstrap import configure_firewall

        remote = Mock()
        remote.run_result.return_value = Mock(code=0, output="Linux\n")
        remote.sudo.return_value = ""
        with patch("luma.bootstrap.configure_public_port_guards", return_value="guard ok"):
            result = configure_firewall(remote, nomad_peers=["100.64.0.1"])
        self.assertIn("Firewall configured", result)
        cmd = remote.sudo.call_args.args[0]
        self.assertIn("ufw allow in on tailscale0 to any port 17443 proto tcp", cmd)
        self.assertNotIn("ufw allow 17443/tcp", cmd)

    def test_install_nomad_node_verifies_cni_sha256_before_extracting(self):
        from luma.bootstrap import install_nomad_node
        from luma.nomad_node import CNI_PLUGINS_SHA256, cni_plugins_sha256
        from luma.nomad_security import NOMAD_VERSION

        self.assertEqual(cni_plugins_sha256("amd64"), CNI_PLUGINS_SHA256["linux_amd64"])
        self.assertEqual(cni_plugins_sha256("arm64"), CNI_PLUGINS_SHA256["linux_arm64"])
        with self.assertRaises(LumaError):
            cni_plugins_sha256("mips64")

        node = LumaConfig({"nodes": {"worker": {"host": "localhost", "region": "cn"}}}, None).get_node("worker")
        remote = Mock()
        remote.sudo.side_effect = lambda command: "luma_nomad_binary_present\n" if "nomad version" in command else ""
        remote.sudo_result.return_value = Mock(code=1, output="")
        uname = Mock(machine="x86_64")
        with patch("luma.bootstrap.LocalExecutor", return_value=remote), patch(
            "luma.bootstrap.setup_tailscale", return_value=["Tailscale already logged in"]
        ), patch("luma.nomad_firewall.install_guard", return_value="guard applied"
        ), patch("luma.bootstrap._tailscale_ip", return_value="100.80.0.20"), patch(
            "luma.nomad_node.detect_os", return_value="linux"
        ), patch("luma.nomad_node.detect_cpu_total_compute", return_value=None), patch(
            "luma.bootstrap.os.uname", return_value=uname
        ), patch(
            "luma.bootstrap.verify_local_nomad_node", return_value="Nomad agent ready"
        ):
            install_nomad_node(
                node,
                role="client",
                region="cn",
                node_name="worker",
                server_addrs=["100.64.0.125:4647"],
                install_docker_first=False,
                security={
                    "schema": 1,
                    "aclRequired": True,
                    "nomadVersion": NOMAD_VERSION,
                    "agentToken": "00000000-0000-4000-8000-000000000001",
                    "introToken": "introduction",
                    "tlsBundle": {"ca": "ca", "cert": "cert", "key": "key"},
                },
            )

        cni_commands = [call.args[0] for call in remote.sudo.call_args_list if "cni.tgz" in call.args[0]]
        self.assertEqual(len(cni_commands), 1)
        cni_cmd = cni_commands[0]
        self.assertIn(CNI_PLUGINS_SHA256["linux_amd64"], cni_cmd)
        self.assertIn("sha256sum -c -", cni_cmd)
        self.assertLess(cni_cmd.index("sha256sum -c -"), cni_cmd.index("tar -C /opt/cni/bin"))



if __name__ == "__main__":
    unittest.main()
