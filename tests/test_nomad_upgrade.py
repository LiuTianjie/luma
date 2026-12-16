"""Fresh-install, rolling-upgrade and credential-boundary regression coverage."""
import copy
import hashlib
import io
import json
import os
import subprocess
import time
import unittest
import zipfile
from unittest import mock

from luma import agent, nomad_acl, nomad_enrollment, nomad_migration_node as host, nomad_node, nomad_pki as pki, nomad_security as security, nomad_upgrade as upgrade
from luma.local import LocalResult
from luma.errors import LumaError
from luma.nomad_api import NomadApi
from tests.test_nomad_security import SecurityFixture, nomad_test_ports, workload


class LaunchdRestart(unittest.TestCase):
    def test_fresh_service_and_delayed_unload_both_start(self):
        from luma.launchd import restart_service

        for results in (
            [LocalResult(3, "Boot-out failed: 3: No such process"), LocalResult(0, "")],
            [LocalResult(0, ""), LocalResult(5, "Bootstrap failed: 5: Input/output error"), LocalResult(0, "")],
        ):
            with self.subTest(results=results), mock.patch("luma.launchd.time.sleep"):
                remote = mock.Mock()
                remote.sudo_result.side_effect = results
                restart_service(remote, label="io.luma.nomad", plist="/Library/LaunchDaemons/io.luma.nomad.plist")
                commands = [call.args[0] for call in remote.sudo_result.call_args_list]
                self.assertEqual(sum("bootout" in command for command in commands), 1)
                self.assertTrue(all("bootstrap" in command for command in commands[1:]))

    def test_persistent_bootstrap_failure_is_bounded_and_reported(self):
        from luma.launchd import restart_service

        remote = mock.Mock()
        remote.sudo_result.side_effect = [LocalResult(0, "")] + [LocalResult(5, "Bootstrap failed: 5: Input/output error")] * 5
        with mock.patch("luma.launchd.time.sleep") as sleep, self.assertRaisesRegex(LumaError, "could not load io.luma.nomad"):
            restart_service(remote, label="io.luma.nomad", plist="/Library/LaunchDaemons/io.luma.nomad.plist")
        self.assertEqual(remote.sudo_result.call_count, 6)
        self.assertEqual(sleep.call_count, 4)

    def test_unload_or_nontransient_bootstrap_error_stops_immediately(self):
        from luma.launchd import restart_service

        for results in (
            [LocalResult(1, "Operation not permitted")],
            [LocalResult(0, ""), LocalResult(124, "command timed out after 10s")],
        ):
            with self.subTest(results=results), mock.patch("luma.launchd.time.sleep") as sleep:
                remote = mock.Mock()
                remote.sudo_result.side_effect = results
                with self.assertRaises(LumaError):
                    restart_service(remote, label="io.luma.nomad", plist="/Library/LaunchDaemons/io.luma.nomad.plist")
                sleep.assert_not_called()


class AuthorityAndPKI(SecurityFixture):
    def test_nomad_defaults_preserve_saved_application_authority(self):
        self.enforce()
        expected = workload(mounts=[{"type": "bind", "source": "/srv/luma/data/example", "target": "/data"}])
        group = expected["TaskGroups"][0]
        group["Networks"] = [{"Mode": "bridge"}]
        group["Tasks"][0]["Services"] = [{"Provider": "nomad", "Checks": [{"Type": "http"}]}]
        group["Tasks"][0]["Secrets"] = [{"Name": "luma", "Provider": "nomad", "Path": "nomad/jobs/example/app/app"}]
        security.authorize_application(expected)
        live = copy.deepcopy(expected)
        live["TaskGroups"][0]["Constraints"] = [
            *({"LTarget": "${attr.plugins.cni.version." + name + "}", "RTarget": ">= 0.4.0", "Operand": "semver"}
              for name in ("bridge", "firewall", "host-local", "loopback", "portmap")),
            {"LTarget": "${attr.nomad.service_discovery}", "RTarget": "true", "Operand": "="},
            {"LTarget": "${attr.nomad.version}", "RTarget": ">= 1.4.0", "Operand": "semver"},
            {"LTarget": "${attr.plugins.secrets.nomad.version}", "RTarget": "", "Operand": "is_set"},
        ]
        self.assertTrue(upgrade._matches_expected_job(live, expected))
        security.admit_job(live)
        for field, value in (("image", "unreviewed/image"), ("auth", {"username": "different"})):
            changed = copy.deepcopy(live)
            changed["TaskGroups"][0]["Tasks"][0]["Config"][field] = value
            with self.subTest(field=field):
                self.assertFalse(upgrade._matches_expected_job(changed, expected))
        changed = copy.deepcopy(live)
        changed["TaskGroups"][0]["Tasks"][0]["Secrets"][0]["Path"] = "nomad/jobs/another/app/app"
        self.assertFalse(upgrade._matches_expected_job(changed, expected))

    def test_explicit_constraints_remain_pinned_to_their_scope_and_bounds(self):
        for scope, constraint in (
            ("job", {"LTarget": "${meta.luma_region}", "RTarget": "cn", "Operand": "="}),
            ("group", {"LTarget": "${meta.luma_node}", "RTarget": "owner", "Operand": "="}),
            ("group", {"LTarget": "${attr.plugins.cni.version.bridge}", "RTarget": ">= 1.0.0", "Operand": "semver"}),
            ("group", {"LTarget": "${attr.nomad.version}", "RTarget": ">= 2.1.1", "Operand": "semver"}),
            ("group", {"LTarget": "${attr.nomad.service_discovery}", "RTarget": "true", "Operand": "!="}),
            ("job", {"LTarget": "${attr.nomad.version}", "RTarget": ">= 1.4.0", "Operand": "semver"}),
            ("task", {"LTarget": "${attr.plugins.cni.version.bridge}", "RTarget": ">= 0.4.0", "Operand": "semver"}),
        ):
            expected = workload()
            group = expected["TaskGroups"][0]
            group["Networks"] = [{"Mode": "bridge"}]
            group["Services"] = [{"Provider": "nomad", "Checks": [{"Type": "http"}]}]
            target = {"job": expected, "group": group, "task": group["Tasks"][0]}[scope]
            target["Constraints"] = [constraint]
            removed = copy.deepcopy(expected)
            removed_group = removed["TaskGroups"][0]
            {"job": removed, "group": removed_group, "task": removed_group["Tasks"][0]}[scope].pop("Constraints")
            with self.subTest(scope=scope, constraint=constraint):
                self.assertFalse(upgrade._matches_expected_job(removed, expected))
                self.assertFalse(upgrade._matches_expected_job(expected, removed))

    def test_default_looking_constraints_require_the_corresponding_feature(self):
        expected = workload(network="host")
        for constraint in (
            {"LTarget": "${attr.plugins.cni.version.bridge}", "RTarget": ">= 0.4.0", "Operand": "semver"},
            {"LTarget": "${attr.nomad.service_discovery}", "RTarget": "true", "Operand": "="},
            {"LTarget": "${attr.nomad.version}", "RTarget": ">= 1.4.0", "Operand": "semver"},
            {"LTarget": "${attr.plugins.secrets.nomad.version}", "RTarget": "", "Operand": "is_set"},
        ):
            changed = copy.deepcopy(expected)
            changed["TaskGroups"][0]["Constraints"] = [constraint]
            with self.subTest(constraint=constraint):
                self.assertFalse(upgrade._matches_expected_job(changed, expected))

    def test_unary_constraint_empty_target_is_a_nomad_default(self):
        expected = workload()
        expected["Constraints"] = [{"LTarget": "${meta.luma_region}", "Operand": "is_set"}]
        live = copy.deepcopy(expected)
        live["Constraints"][0]["RTarget"] = ""
        self.assertTrue(upgrade._matches_expected_job(live, expected))
        live["Constraints"][0]["Operand"] = "is_not_set"
        self.assertFalse(upgrade._matches_expected_job(live, expected))

    def test_egress_legacy_bind_is_verified_against_installed_configuration(self):
        from luma.nomad_render import render_egress_job

        expected = render_egress_job(image="example/mihomo:1", as_json=False)["Job"]
        legacy = copy.deepcopy(expected)
        cfg = legacy["TaskGroups"][0]["Tasks"][0]["Config"]
        cfg.pop("mount")
        cfg["volumes"] = ["/opt/luma/egress-gateway:/root/.config/mihomo"]
        config = mock.Mock(defaults={"images": {"egressGateway": "example/mihomo:1"}})
        with mock.patch.object(upgrade, "ADMIN_ROOT", self.admin), mock.patch("luma.config.load_config", return_value=config):
            self.assertTrue(upgrade._system_job(expected))
            self.assertTrue(upgrade._system_job(legacy))
            for key, value in (("volumes", ["/:/host"]), ("image", "unreviewed/mihomo"), ("args", ["sh", "-c", "sleep infinity"])):
                changed = copy.deepcopy(legacy)
                changed["TaskGroups"][0]["Tasks"][0]["Config"][key] = value
                with self.subTest(field=key):
                    self.assertFalse(upgrade._system_job(changed))

    def test_application_updates_preserve_authority_but_cannot_gain_host_root(self):
        self.enforce()
        job = workload(network="host", mounts=[{"type": "bind", "source": "/srv/luma/data/app", "target": "/data"}])
        security.authorize_application(job)
        updated = copy.deepcopy(job)
        updated["TaskGroups"][0]["Tasks"][0]["Config"].update(image="example/app:2", args=["app", "serve"])
        updated["TaskGroups"][0]["Tasks"][0]["Env"] = {"MODE": "new"}
        security.admit_job(updated)
        for mutate in (
            lambda j: j["TaskGroups"][0]["Tasks"][0]["Config"]["mount"][0].update(source="/"),
            lambda j: j["TaskGroups"][0]["Tasks"][0]["Config"].update(privileged=True),
            lambda j: j["TaskGroups"][0]["Tasks"][0]["Config"].update(cap_add=["SYS_ADMIN"]),
            lambda j: j.update(Constraints=[]),
        ):
            candidate = copy.deepcopy(updated)
            mutate(candidate)
            if candidate.get("Constraints") == []:
                # Removing the extra trusted-host constraint cannot be used to
                # schedule a mount on an isolated node. Admission reapplies it.
                security.prepare_job(candidate)
                self.assertIn("trusted", str(candidate["Constraints"]))
            else:
                with self.assertRaises(LumaError):
                    security.admit_job(candidate)

    def test_protected_subdirectories_and_resolved_symlinks_are_rejected(self):
        for source in ("/etc/luma/nomad", "/opt/luma/security/nomad/control.d", "/var/lib/docker/volumes", "/Users/example/.ssh"):
            with self.subTest(source=source), self.assertRaises(LumaError):
                security.validate_application(workload(mounts=[{"type": "bind", "source": source, "target": "/data"}]))
        link = self.root / "data"
        link.symlink_to("/etc")
        with self.assertRaises(LumaError):
            host.validate_mounts([{"type": "bind", "source": str(link), "target": "/data"}])

    def test_pki_is_idempotent_and_rejects_another_nodes_key_or_ca(self):
        pki.prepare_manager("100.64.0.1", admin_root=self.admin, service_root=self.runtime)
        before = (self.admin / "ca" / "key.pem").read_bytes()
        pki.prepare_manager("100.64.0.1", admin_root=self.admin, service_root=self.runtime)
        self.assertEqual(before, (self.admin / "ca" / "key.pem").read_bytes())
        node = self.root / "node"
        bundle = pki.sign_csr(pki.create_csr(node), role="client", address="100.64.0.2", admin_root=self.admin)
        pki.install_certificate(bundle, root=node)
        other = self.root / "other"
        pki.create_csr(other)
        with self.assertRaises(LumaError):
            pki.install_certificate(bundle, root=other)
        alien = pki.sign_csr(pki.create_csr(node), role="client", address="100.64.0.2", admin_root=self.root / "alien-ca")
        with self.assertRaises(LumaError):
            pki.install_certificate(alien, root=node)
        for role in security.ROLES:
            self.assertNotEqual(before, (self.runtime / (role + ".d") / "key.pem").read_bytes())
        self.assertFalse((self.admin / "ca" / "key.pem").stat().st_mode & 0o077)

    def test_tls_endpoint_cannot_fall_back_to_plaintext_when_active(self):
        security.private_write(self.runtime / "cluster.json", '{"tlsRequired":true}')
        self.assertEqual(pki.endpoint("http://100.64.0.2:4646"), "https://100.64.0.2:4646")
        self.assertEqual(pki.endpoint("http://127.0.0.1:8080"), "http://127.0.0.1:8080")

    def test_expired_node_can_request_renewal_without_contacting_nomad(self):
        node_tls = self.admin / "tls"
        pki.create_csr(node_tls)
        security.private_write(self.runtime / "node.json", json.dumps({"nodeId": "node-id", "address": "100.64.0.2"}))
        with mock.patch.object(host.os, "geteuid", side_effect=[0, os.getuid()]), mock.patch.object(host, "snapshot", side_effect=AssertionError("must not require expired Nomad TLS")), mock.patch.object(host, "create_csr", return_value="public-csr"), mock.patch.object(host, "expires_soon", return_value=True):
            result = host.execute({"schema": 1, "op": "certificate-request"})
        self.assertTrue(result["certificateRenewalRequired"])
        self.assertEqual(result["csr"], "public-csr")
        self.assertNotIn("key", result)

    def test_mac_vm_bind_paths_are_not_approved_using_the_mac_filesystem(self):
        with mock.patch.object(host, "detect_os", return_value="darwin"), mock.patch.object(host.os.path, "realpath") as resolved:
            with self.assertRaisesRegex(LumaError, "Docker VM"):
                host.validate_mounts([{"type": "bind", "source": "/srv/data", "target": "/data"}])
            resolved.assert_not_called()
        remote = mock.Mock()
        with mock.patch.object(host, "detect_os", return_value="darwin"), mock.patch.object(host, "LocalExecutor", return_value=remote):
            remote.run_result.return_value = LocalResult(0, json.dumps([{"Driver": "local", "Options": {}}]))
            host.validate_mounts([{"type": "volume", "source": "app_data", "target": "/data"}])
            remote.run_result.return_value = LocalResult(0, json.dumps([{"Driver": "local", "Options": {"type": "none", "device": "/etc", "o": "bind"}}]))
            with self.assertRaisesRegex(LumaError, "macOS VM"):
                host.validate_mounts([{"type": "volume", "source": "app_data", "target": "/data"}])


class AgentControlTrust(SecurityFixture):
    def test_legacy_agent_config_is_migrated_only_after_verified_https_succeeds(self):
        config = {"endpoint": "https://control.example", "token": "agent-only", "nodeName": "worker", "insecure": True, "resolveIp": "192.0.2.4"}
        path = self.root / "agent.json"
        security.private_write(path, json.dumps(config))
        client = mock.Mock()
        with mock.patch("luma.control.client.ControlClient", return_value=client) as factory:
            client.health.side_effect = LumaError("certificate verification failed")
            with self.assertRaisesRegex(LumaError, "verified Control HTTPS"):
                agent._verified_agent_control_client(config, path)
            self.assertTrue(security.read_private_json(path)["insecure"])
            client.lease_agent_task.assert_not_called()
            client.health.side_effect = None
            agent._verified_agent_control_client(config, path)
            self.assertFalse(security.read_private_json(path)["insecure"])
            self.assertEqual(security.read_private_json(path)["resolveIp"], "")
            for call in factory.call_args_list:
                self.assertIs(call.kwargs["insecure"], False)
                self.assertIsNone(call.kwargs["resolve_ip"])

    def test_old_agent_does_not_receive_staged_nomad_credentials(self):
        self.prepare()
        self.assertEqual(nomad_enrollment.agent_credential(capabilities=["docker-build"]), {})
        self.assertTrue(nomad_enrollment.agent_credential(capabilities=[host.CAPABILITY])["agentToken"])


class SimulatedCrash(BaseException):
    pass


class NomadDownloadCache(SecurityFixture):
    def setUp(self):
        super().setUp()
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("nomad", b"verified-next-nomad")
        self.content = bundle.getvalue()
        self.opener = mock.Mock()
        self.opener.open.side_effect = lambda *args, **kwargs: io.BytesIO(self.content)
        for patch in (mock.patch.object(host, "ADMIN_ROOT", self.admin),
                      mock.patch.object(host, "detect_os", return_value="linux"),
                      mock.patch.object(host, "_nomad_arch", return_value="amd64"),
                      mock.patch.object(host, "NOMAD_RELEASES", {"1.10.5": {"linux_amd64": hashlib.sha256(self.content).hexdigest()}}),
                      mock.patch.object(host.urllib.request, "build_opener", return_value=self.opener)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_prefetch_is_reused_and_corrupt_cache_is_reverified_before_install(self):
        archive = host._download_archive("1.10.5")
        destination = self.root / "extract"
        destination.mkdir()
        self.assertEqual(host._download("1.10.5", destination).read_bytes(), b"verified-next-nomad")
        self.assertEqual(self.opener.open.call_count, 1)
        archive.write_bytes(b"corrupt cache")
        self.assertEqual(host._download("1.10.5", destination).read_bytes(), b"verified-next-nomad")
        self.assertEqual(self.opener.open.call_count, 2)

    def test_invalid_proxy_download_falls_back_to_a_verified_direct_download(self):
        self.opener.open.side_effect = [io.BytesIO(b"truncated proxy response"), io.BytesIO(self.content)]
        archive = host._download_archive("1.10.5", proxy="http://127.0.0.1:7890")
        self.assertEqual(archive.read_bytes(), self.content)
        self.assertEqual(self.opener.open.call_count, 2)

    def test_invalid_or_interrupted_transfer_never_becomes_a_cache_entry(self):
        class Interrupted(io.BytesIO):
            def read(self, *args):
                raise OSError("connection reset")

        for stream, message in ((io.BytesIO(b"wrong release"), "checksum mismatch"),
                                (Interrupted(), "download failed")):
            self.opener.open.side_effect = lambda *args, **kwargs: stream
            with self.subTest(message=message), self.assertRaisesRegex(LumaError, message):
                host._download_archive("1.10.5")
            self.assertFalse(list(self.admin.glob("downloads/**/*.zip")))
            self.assertFalse(list(self.admin.glob("downloads/**/*.pending")))


class HostOperationRecovery(SecurityFixture):
    def setUp(self):
        super().setUp()
        self.config, self.binary = self.root / "nomad.hcl", self.root / "nomad"
        self.config.write_text('client { enabled = true }\n')
        self.binary.write_bytes(b"old-verified-binary")
        self.facts = {"nodeId": "node-client", "node": "worker", "address": "100.64.0.2", "os": "linux", "role": "client",
                      "region": "cn", "extraMeta": {}, "cpu": None, "version": security.NOMAD_VERSION,
                      "baselineSHA256": hashlib.sha256(self.config.read_bytes()).hexdigest(), "acl": False, "tlsHTTP": False,
                      "tlsRPC": False, "nodeStatus": "ready"}
        self.payload = {"schema": 1, "op": "configure", "nodeId": self.facts["nodeId"], "address": self.facts["address"],
                        "managerAddress": "100.64.0.1", "version": security.NOMAD_VERSION,
                        "baselineSHA256": self.facts["baselineSHA256"], "acl": True, "tlsHTTP": True,
                        "trustedHost": False, "certificate": {"ca": "public", "cert": "public"}}
        security.private_write(self.admin / "agent.token", "reader-only")
        host_os = mock.Mock(wraps=os)
        host_os.geteuid.return_value = 0
        patches = [mock.patch.object(host, "ADMIN_ROOT", self.admin), mock.patch.object(host, "CONFIG", self.config),
                   mock.patch.object(host, "BINARY", self.binary), mock.patch.object(host, "os", host_os),
                   mock.patch.object(host, "install_guard"), mock.patch.object(host, "install_certificate"),
                   mock.patch.object(host, "LocalExecutor", return_value=mock.Mock()),
                   mock.patch.object(host, "snapshot", return_value=self.facts),
                   mock.patch.object(host, "_wait", side_effect=lambda version, node_id: {**self.facts, "version": version, "nodeId": node_id, "acl": True, "tlsHTTP": True}),
                   mock.patch.object(host, "_restart")]
        self.mocks = {}
        for patch in patches:
            value = patch.start()
            self.addCleanup(patch.stop)
            self.mocks[patch.attribute] = value

    def test_config_and_transport_written_before_crash_resume_without_old_api(self):
        self.mocks["_restart"].side_effect = SimulatedCrash()
        with self.assertRaises(SimulatedCrash):
            host.execute(self.payload)
        self.assertTrue(security.read_private_json(self.runtime / "transport.json")["http"])
        self.mocks["snapshot"].side_effect = AssertionError("recovery must not query the unavailable old API")
        self.mocks["_restart"].side_effect = None
        result = host.execute(self.payload)
        self.assertTrue(result["tlsHTTP"])
        self.assertEqual(security.read_private_json(self.admin / "operation.json")["phase"], "completed")
        restart_count = self.mocks["_restart"].call_count
        self.assertEqual(host.execute(self.payload), result)
        self.assertEqual(self.mocks["_restart"].call_count, restart_count)

    def test_crash_after_intent_before_config_write_recovers_and_preserves_drift_guard(self):
        write = host.private_write
        def crash_before_config(path, content, **kwargs):
            if path == self.config:
                raise SimulatedCrash()
            return write(path, content, **kwargs)
        with mock.patch.object(host, "private_write", side_effect=crash_before_config), self.assertRaises(SimulatedCrash):
            host.execute(self.payload)
        self.assertEqual(hashlib.sha256(self.config.read_bytes()).hexdigest(), self.facts["baselineSHA256"])
        self.config.write_text("operator changed this config\n")
        self.mocks["snapshot"].side_effect = AssertionError("saved operation must check local state first")
        with self.assertRaisesRegex(LumaError, "configuration changed"):
            host.execute(self.payload)
        self.mocks["_restart"].assert_not_called()
        self.config.write_text('client { enabled = true }\n')
        host.execute(self.payload)
        self.mocks["_restart"].assert_called_once()

    def test_binary_replacement_before_crash_resumes_without_redownload_or_snapshot(self):
        self.facts["version"] = "1.9.7"
        payload = {**self.payload, "op": "version", "version": "1.10.5"}
        def download(version, directory, **kwargs):
            binary = directory / "nomad"
            binary.write_bytes(b"pinned-next-minor")
            return binary
        self.mocks["_restart"].side_effect = SimulatedCrash()
        with mock.patch.object(host, "_download", side_effect=download) as fetch:
            with self.assertRaises(SimulatedCrash):
                host.execute(payload)
            self.assertEqual(self.binary.read_bytes(), b"pinned-next-minor")
            self.mocks["snapshot"].side_effect = AssertionError("new process must recover before API inspection")
            self.mocks["_restart"].side_effect = None
            self.assertEqual(host.execute(payload)["version"], "1.10.5")
            fetch.assert_called_once()


    def test_download_preflight_never_resumes_or_mutates_a_pending_host_operation(self):
        self.facts["version"] = "1.9.7"
        security.private_write(self.admin / "operation.json", '{"phase":"prepared"}')
        original = (self.admin / "operation.json").read_bytes()
        payload = {"schema": 1, "op": "preflight", "nodeId": self.facts["nodeId"], "address": self.facts["address"], "downloadVersion": "1.11.3"}
        with mock.patch.object(host, "resume_operation", side_effect=AssertionError("download resumed a restart")), mock.patch.object(host, "_download_archive") as fetch:
            self.assertEqual(host.execute(payload)["downloadedVersion"], "1.11.3")
            fetch.assert_called_once_with("1.11.3", proxy="")
            with self.assertRaisesRegex(LumaError, "registered identity"):
                host.execute({**payload, "nodeId": "another-node"})
            with self.assertRaisesRegex(LumaError, "supported upgrade path"):
                host.execute({**payload, "downloadVersion": "2.2.0"})
        self.assertEqual((self.admin / "operation.json").read_bytes(), original)
        self.assertEqual(self.binary.read_bytes(), b"old-verified-binary")
        self.mocks["_restart"].assert_not_called()
        self.mocks["install_guard"].assert_not_called()
        self.mocks["install_certificate"].assert_not_called()


class InventoryAndVersionChecks(SecurityFixture):
    def test_unknown_live_workload_is_not_approved_by_name_or_metadata(self):
        bad = workload(name="hostshell", mounts=[{"type": "bind", "source": "/", "target": "/host"}])
        bad["Meta"] = {"luma.managed": "true"}
        client = mock.Mock()
        client.request.side_effect = lambda method, path: [] if path == "/v1/allocations" else [{"ID": "hostshell", "Status": "running"}] if path == "/v1/jobs?namespace=*" else bad
        models = {"manager": {"nodeId": "node-1", "node": "manager", "address": "100.64.0.1", "role": "server"}}
        with mock.patch.object(upgrade, "_source_jobs", return_value={}), mock.patch.object(upgrade, "NomadApi", return_value=client), mock.patch.object(upgrade, "nomad_token", return_value="reader"):
            with self.assertRaisesRegex(LumaError, "does not match a saved Luma deployment"):
                upgrade.inventory({"nodes": {}}, models)
        with self.assertRaises(LumaError):
            host.version_path("2.2.0")


class ConsumerRecovery(SecurityFixture):
    def setUp(self):
        super().setUp()
        self.prepare()
        pki.prepare_manager("100.64.0.1", admin_root=self.admin, service_root=self.runtime)
        security.private_write(self.runtime / "transport.json", '{"http":true}')
        job = workload(name="traefik", image="traefik:v3.6", network="host",
                       mounts=[{"type": "bind", "source": "/opt/luma/routes", "target": "/dynamic", "readonly": True}])
        task = job["TaskGroups"][0]["Tasks"][0]
        task["Name"] = "traefik"
        task["Config"]["args"] = ["--providers.nomad.endpoint.address=http://127.0.0.1:4646"]
        job.update(JobModifyIndex=10, Version=1)
        self.live = copy.deepcopy(job)
        self.path = self.admin / "upgrade.json"
        self.journal = {"jobs": [{"Job": job, "system": True, "authoritySHA256": security.authority_digest(job)}]}
        security.private_write(self.path, json.dumps(self.journal))
        security.private_write(self.admin / "system-jobs" / "traefik.json", json.dumps({"Job": job}))
        self.submissions = 0
        self.lose_response = False
        self.healthy = True
        client = mock.Mock()
        client.request.side_effect = self.request
        for patch in (mock.patch.object(upgrade, "JOURNAL", self.path), mock.patch.object(upgrade, "ADMIN_ROOT", self.admin),
                      mock.patch.object(upgrade, "NomadApi", return_value=client)):
            patch.start()
            self.addCleanup(patch.stop)

    def request(self, method, path, body=None):
        if method == "POST":
            self.assertTrue(body["EnforceIndex"])
            self.assertEqual(body["JobModifyIndex"], self.live["JobModifyIndex"])
            self.submissions += 1
            self.live = {**copy.deepcopy(body["Job"]), "JobModifyIndex": self.live["JobModifyIndex"] + 1, "Version": self.live["Version"] + 1}
            if self.lose_response:
                self.lose_response = False
                raise LumaError("Nomad API unavailable: response lost after commit")
            return {"JobModifyIndex": self.live["JobModifyIndex"]}
        if path.endswith("/allocations"):
            return [{"JobVersion": self.live["Version"], "ClientStatus": "running", "TaskStates": {"traefik": {"Failed": False}}}] if self.healthy else []
        return copy.deepcopy(self.live)

    def test_lost_submission_response_recovers_from_persisted_prior_and_target(self):
        self.lose_response = True
        with self.assertRaisesRegex(LumaError, "response lost"):
            upgrade._consumers(self.journal)
        saved = security.read_private_json(self.path)
        self.assertIn("consumerIntent", saved["jobs"][0])
        self.assertFalse(upgrade._system_job(self.live), "trusted installed spec must not move before verifying the new revision")
        upgrade._consumers(saved)
        self.assertEqual(self.submissions, 1)
        self.assertTrue(upgrade._system_job(self.live))
        self.assertNotIn("consumerIntent", security.read_private_json(self.path)["jobs"][0])

    def test_pending_health_does_not_repeatedly_restart_a_secured_consumer(self):
        self.healthy = False
        with self.assertRaises(upgrade.Pending):
            upgrade._consumers(self.journal)
        self.healthy = True
        upgrade._consumers(security.read_private_json(self.path))
        self.assertEqual(self.submissions, 1)

    def test_resume_rejects_live_command_changes_outside_both_saved_revisions(self):
        self.lose_response = True
        with self.assertRaises(LumaError):
            upgrade._consumers(self.journal)
        self.live["TaskGroups"][0]["Tasks"][0]["Config"]["image"] = "unexpected/image"
        with self.assertRaisesRegex(LumaError, "outside its saved upgrade intent"):
            upgrade._consumers(security.read_private_json(self.path))
        self.assertEqual(self.submissions, 1)

    def test_empty_cluster_still_activates_job_admission(self):
        candidate = workload(network="host")
        security.admit_job(candidate)
        upgrade._consumers({"jobs": []})
        with self.assertRaisesRegex(LumaError, "requires a reviewed security grant"):
            security.admit_job(candidate)


class UpgradeTopology(SecurityFixture):
    def test_certificate_refresh_keeps_consumer_validation_pending_after_new_files_exist(self):
        journal = {"nodes": {"manager": {"address": "100.64.0.1"}}, "manager": "manager", "jobs": []}
        path = self.admin / "upgrade.json"
        with mock.patch.object(upgrade, "JOURNAL", path), mock.patch.object(upgrade, "expires_soon", return_value=True) as expiry, \
                mock.patch.object(upgrade, "prepare_manager"), mock.patch.object(upgrade, "LocalExecutor"), \
                mock.patch.object(upgrade, "inventory", return_value=([], {})), \
                mock.patch.object(upgrade, "_consumers", side_effect=[upgrade.Pending("waiting for new allocations"), None]) as consumers:
            with self.assertRaises(upgrade.Pending):
                upgrade._maintain_certificates(journal, {})
            self.assertTrue(security.read_private_json(path)["consumerRenewalPending"])
            expiry.return_value = False
            upgrade._maintain_certificates(security.read_private_json(path), {})
            self.assertEqual(consumers.call_count, 2)
            self.assertNotIn("consumerRenewalPending", security.read_private_json(path))

    def test_maintain_certificates_ignores_unrelated_app_drift(self):
        from unittest.mock import Mock

        journal = {
            "nodes": {"manager": {"nodeId": "mgr-1", "address": "100.64.0.1", "role": "server"}},
            "manager": "manager",
            "jobs": [],
        }
        path = self.admin / "upgrade.json"
        client = Mock()
        client.request.side_effect = [
            [],  # /v1/allocations
            [
                {"ID": "drifted-user-app", "Namespace": "default", "Status": "running"},
                {"ID": "other-ns-app", "Namespace": "team-a", "Status": "running"},
            ],
        ]
        config_path = self.root / "luma.yaml"
        config_path.write_text("defaults:\n  stackRoot: stacks\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"LUMA_CONTROL_CONFIG": str(config_path)}), \
                mock.patch.object(upgrade, "JOURNAL", path), \
                mock.patch.object(upgrade, "expires_soon", side_effect=[True, False, False, False, False, False]), \
                mock.patch.object(upgrade, "NomadApi", return_value=client), \
                mock.patch.object(upgrade, "nomad_token", return_value="tok"), \
                mock.patch.object(upgrade, "prepare_manager") as prep, \
                mock.patch.object(upgrade, "LocalExecutor"), \
                mock.patch.object(upgrade, "_consumers") as consumers, \
                mock.patch.object(upgrade, "_refresh_node_traefik_consumers"):
            upgrade._maintain_certificates(journal, {"deployments": {"services": {}, "compose": {}}})
        prep.assert_called_once_with("100.64.0.1")
        consumers.assert_called_once()

    def test_maintain_certificates_continues_healthy_workers_when_one_worker_fails(self):
        now = int(time.time())
        journal = {
            "nodes": {
                "manager": {"nodeId": "mgr-1", "address": "100.64.0.1", "role": "server"},
                "worker-bad": {"nodeId": "w-bad", "address": "100.64.0.2", "role": "client"},
                "worker-good": {"nodeId": "w-good", "address": "100.64.0.3", "role": "client"},
            },
            "manager": "manager",
            "jobs": [],
        }
        state = {
            "nodes": {
                "worker-bad": {"agent": {"capabilities": [upgrade.CAPABILITY], "lastSeen": now}},
                "worker-good": {"agent": {"capabilities": [upgrade.CAPABILITY], "lastSeen": now}},
            }
        }
        path = self.admin / "upgrade.json"
        calls = []

        def fake_control_task(_state, name, key, payload):
            calls.append((name, payload["op"]))
            if name == "worker-bad":
                return {"status": "failed", "message": "agent unreachable"}
            if payload["op"] == "certificate-request":
                return {
                    "status": "succeeded",
                    "result": {
                        "nodeId": "w-good",
                        "address": "100.64.0.3",
                        "certificateRenewalRequired": True,
                        "csr": "CSR-GOOD",
                    },
                }
            return {"status": "succeeded"}

        with mock.patch.object(upgrade, "JOURNAL", path), \
                mock.patch.object(upgrade, "expires_soon", return_value=False), \
                mock.patch.object(upgrade, "control_task", side_effect=fake_control_task), \
                mock.patch.object(upgrade, "sign_csr", return_value="CERT-GOOD") as sign:
            with self.assertRaisesRegex(LumaError, "worker-bad"):
                upgrade._maintain_certificates(journal, state)

        self.assertIn(("worker-bad", "certificate-request"), calls)
        self.assertIn(("worker-good", "certificate-request"), calls)
        self.assertIn(("worker-good", "renew"), calls)
        sign.assert_called_once_with("CSR-GOOD", role="client", address="100.64.0.3")
        saved = security.read_private_json(path)
        self.assertEqual(saved["renewals"]["worker-good"]["certificate"], "CERT-GOOD")


@unittest.skipUnless(os.environ.get("LUMA_TEST_NOMAD_BINARY"), "set LUMA_TEST_NOMAD_BINARY for the isolated real Nomad TLS protocol test")
class NomadTLSProtocol(SecurityFixture):
    def setUp(self):
        super().setUp()
        self.prepare()
        pki.prepare_manager("100.64.0.1", admin_root=self.admin, service_root=self.runtime)
        self.tls = pki.tls_paths(self.runtime / "control.d")
        ports = nomad_test_ports()
        config = self.root / "nomad.hcl"
        paths = pki.tls_paths(self.admin / "tls")
        rendered = nomad_node.render_agent_config(os_name="linux", role="server", tailscale_ip="100.64.0.1", region="cn", node_name="isolated-test-server", client_enabled=False, tls=paths)
        rendered = rendered.replace('"/opt/nomad/data"', json.dumps(str(self.root / "data"))).replace('"127.0.0.1 100.64.0.1"', '"127.0.0.1"').replace('"100.64.0.1"', '"127.0.0.1"')
        config.write_text(rendered + f'\nports {{ http = {ports[0]} rpc = {ports[1]} serf = {ports[2]} }}\n')
        log = open(self.root / "nomad.log", "w")
        process = subprocess.Popen([os.environ["LUMA_TEST_NOMAD_BINARY"], "agent", "-config", str(config)], stdout=log, stderr=subprocess.STDOUT,
                                   env={key: value for key, value in os.environ.items() if not key.startswith("NOMAD_")})
        def close():
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            log.close()
        self.addCleanup(close)
        self.address = f"https://127.0.0.1:{ports[0]}"
        self.factory = lambda address, token="": NomadApi(address, token=token, tls=self.tls, managed_transport=False)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            try:
                if self.factory(self.address).request("GET", "/v1/status/leader"):
                    break
            except LumaError:
                pass
            time.sleep(0.2)
        if process.poll() is not None:
            self.fail("isolated TLS Nomad server failed: " + (self.root / "nomad.log").read_text()[-2000:])

    def test_first_install_requires_both_client_certificate_and_scoped_acl_token(self):
        result = nomad_acl.activate_acl(address=self.address, admin_root=self.admin, service_root=self.runtime, api_factory=self.factory)
        self.assertTrue(result["verification"]["ok"])
        token = security.private_read(security.service_token_path(self.runtime, "control")).strip()
        self.factory(self.address, token).request("GET", "/v1/jobs")
        live = self.factory(self.address, token).request("GET", "/v1/agent/self")["config"]
        self.assertEqual(live["Addresses"]["HTTP"], "127.0.0.1")
        self.assertEqual(live["Client"]["Options"]["driver.allowlist"], "docker")
        self.assertEqual(live["Server"]["ClientIntroduction"]["Enforcement"], "strict")
        self.assertTrue(live["TLSConfig"]["VerifyHTTPSClient"])
        self.assertTrue(live["TLSConfig"]["VerifyServerHostname"])
        plugin = next(item["Config"] for item in live["Plugins"] if item["Name"] == "docker")
        self.assertIs(plugin["allow_privileged"], False)
        volumes = plugin["volumes"]
        self.assertFalse((volumes[0] if isinstance(volumes, list) else volumes)["enabled"])
        with self.assertRaises(LumaError):
            NomadApi(self.address, token=token, tls={"ca_file": self.tls["ca_file"]}, managed_transport=False).request("GET", "/v1/jobs")
        with self.assertRaisesRegex(LumaError, "403"):
            self.factory(self.address).request("GET", "/v1/jobs")
        # Count zero stores a real job revision without running any allocation.
        # Verify anonymous denial of both current and historical runtime Env.
        job = workload(name="private-environment")
        job["TaskGroups"][0]["Count"] = 0
        job["TaskGroups"][0]["Tasks"][0]["Env"] = {"LUMA_PROTOCOL_TEST_SECRET": "nonproduction-test-value"}
        self.factory(self.address, token).request("POST", "/v1/jobs", {"Job": job})
        detail = self.factory(self.address, token).request("GET", "/v1/job/private-environment")
        self.assertEqual(detail["TaskGroups"][0]["Tasks"][0]["Env"], job["TaskGroups"][0]["Tasks"][0]["Env"])
        for path in ("/v1/job/private-environment", "/v1/job/private-environment/versions"):
            with self.subTest(path=path), self.assertRaisesRegex(LumaError, "403"):
                self.factory(self.address).request("GET", path)
        identity = self.factory(self.address, token).request("PUT", "/v1/acl/identity/client-introduction-token", {"NodeName": "new-worker", "NodePool": "default", "TTL": 600_000_000_000})
        self.assertTrue(identity.get("JWT"))
        readonly = security.private_read(security.service_token_path(self.runtime, "agent")).strip()
        with self.assertRaisesRegex(LumaError, "403"):
            self.factory(self.address, readonly).request("PUT", "/v1/acl/identity/client-introduction-token", {"NodeName": "other-worker", "NodePool": "default", "TTL": 600_000_000_000})
        self.assertTrue(nomad_acl.activate_acl(address=self.address, admin_root=self.admin, service_root=self.runtime, api_factory=self.factory)["verification"]["ok"])


if __name__ == "__main__":
    unittest.main()
