from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from luma.errors import LumaError
from luma.registry_access import (
    REGISTRY_SETUP_SCRIPT,
    configure_join_registries,
    ensure_managed_registry_access,
    join_insecure_registries,
    normalize_managed_registry_hosts,
    registry_host_allows_http,
)
from luma.registry_proxy import proxy_bypasses_registry_hosts

HOST = "100.64.0.70:5000"


class RegistryPolicyTests(unittest.TestCase):
    def test_legacy_builder_is_discovered_but_not_local_push_host(self):
        state = {"build": {"registryHost": HOST, "pushHost": "localhost:5000"},
                 "nodes": {"builder": {"tailscaleIP": "100.64.0.70"}}}
        self.assertEqual(join_insecure_registries(state), [HOST])

    def test_no_downgrade_for_unknown_or_tls_registry(self):
        for host in ["registry.example.com", "10.0.0.1:5000", "100.64.0.70:5443", HOST]:
            self.assertEqual(join_insecure_registries({"build": {"registryHost": host}}), [])
        state = {"build": {"registryHost": HOST}, "nodes": {"builder": {"tailscaleIP": "100.64.0.70"}},
                 "managedRegistryTransports": {HOST: "https"}}
        self.assertEqual(join_insecure_registries(state), [])
        state.pop("managedRegistryTransports")
        state["registries"] = {HOST: {"username": "u"}}
        self.assertEqual(join_insecure_registries(state), [])

    def test_explicit_managed_http_ports(self):
        self.assertEqual(join_insecure_registries({"managedRegistryTransports": {
            "registry.internal:5050": "http", "secure.example.com": "https"}}), ["registry.internal:5050"])

    def test_configuration_failure_is_not_swallowed(self):
        executor = Mock()
        executor.sudo.side_effect = LumaError("restart failed")
        with self.assertRaisesRegex(LumaError, "node must not join"):
            configure_join_registries([HOST], executor=executor, os_name="linux")

    def test_mac_docker_nodes_reject_retired_managed_registry_setup(self):
        executor = Mock()
        with self.assertRaisesRegex(LumaError, "retired"):
            configure_join_registries([HOST], executor=executor, os_name="darwin")
        executor.sudo.assert_not_called()

    def test_existing_proxy_bypass_semantics_are_preserved(self):
        cases = [
            (HOST, "100.64.0.0/10", True), (HOST, "100.64.0.70", True),
            (HOST, HOST, True), (HOST, "100.64.0.70:5001", False),
            (HOST, "*", True), (HOST, "10.0.0.0/8", False),
            ("registry.example.com:5000", "example.com", True),
            ("registry.example.com:5000", "example.com:5000", True),
            ("registry.example.com:5000", "example.com:5001", False),
            ("registry.example.com:5000", ".example.com", True),
            ("example.com:5000", ".example.com", False),
            ("badexample.com:5000", "example.com", False),
            ("registry.example.com:5000", "*.example.com", True),
            ("[2001:db8::1]:5000", "2001:db8::/32", True),
            ("[2001:db8::1]:5000", "2001:db8::1", True),
            ("[2001:db8::1]:5000", "[2001:db8::1]:5000", True),
            ("[2001:db8::1]:5000", "[2001:db8::1]:5001", False),
            ("[2001:db8::1]:5000", "[2001:db8::1]garbage", False),
        ]
        for host, no_proxy, expected in cases:
            with self.subTest(host=host, no_proxy=no_proxy):
                self.assertEqual(proxy_bypasses_registry_hosts({"HttpProxy": "", "HttpsProxy": "http://proxy:7890", "NoProxy": no_proxy}, [host]), expected)
        self.assertFalse(proxy_bypasses_registry_hosts({"HttpProxy": "", "HttpsProxy": "http://proxy:7890", "NoProxy": HOST}, [HOST, "other.internal:5000"]))

    def test_real_docker_proxy_shape_is_required_even_without_an_active_proxy(self):
        direct = {"HttpProxy": "", "HttpsProxy": "", "NoProxy": ""}
        self.assertTrue(proxy_bypasses_registry_hosts(direct, [HOST]))
        bad = [{}, {"HTTPProxy": "http://proxy:7890", "HTTPSProxy": "", "NoProxy": ""}]
        for key in direct:
            bad.append({name: value for name, value in direct.items() if name != key})
            for value in (None, False, [], {}):
                bad.append({**direct, key: value})
        for info in bad:
            with self.subTest(info=info), self.assertRaisesRegex(RuntimeError, "invalid proxy information"):
                proxy_bypasses_registry_hosts(info, [HOST])
        self.assertFalse(proxy_bypasses_registry_hosts({**direct, "HttpProxy": "http://proxy:7890"}, [HOST]))

    def test_only_complete_literal_host_authorities_are_accepted(self):
        self.assertEqual(normalize_managed_registry_hosts([HOST, "Registry.Internal:5000", HOST, "[::1]:5000"]),
                         [HOST, "[::1]:5000", "registry.internal:5000"])
        for value in ("", " ", ":", "host:", "host:zero", "host:0", "host:65536", "host/", "http://host", "host?", "host#", "user@host", "*.internal", "10.0.0.0/8", "999.999.999.999", "[::1]garbage", "[::1]foo:80", "host\n"):
            with self.subTest(value=value), self.assertRaises(LumaError):
                normalize_managed_registry_hosts([value])

    def test_unsupported_platform_and_invalid_check_only_do_not_execute(self):
        executor = Mock()
        for args in ({"os_name": "windows"}, {"os_name": "linux", "check_only": "false"}):
            with self.subTest(args=args), self.assertRaises(LumaError):
                ensure_managed_registry_access([HOST], executor=executor, **args)
        executor.sudo.assert_not_called()

    def test_linux_owner_requires_verified_readback(self):
        executor = Mock()
        executor.sudo.return_value = 'LUMA_MANAGED_REGISTRY_RESULT=' + json.dumps({"verified": True, "registries": [HOST], "changed": False, "dockerRestarted": False})
        result = ensure_managed_registry_access([HOST], executor=executor, os_name="linux", check_only=True)
        self.assertTrue(result["verified"])
        self.assertIn("true <<'LUMA_REGISTRY_PY'", executor.sudo.call_args.args[0])
        executor.sudo.return_value = 'LUMA_MANAGED_REGISTRY_RESULT=' + json.dumps({"verified": True, "registries": ["other:5000"]})
        with self.assertRaisesRegex(LumaError, "invalid verification"):
            ensure_managed_registry_access([HOST], executor=executor, os_name="linux")


class RegistrySetupScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "daemon.json"
        self.dropin = self.root / "no-proxy.conf"
        self.calls = []
        self.containers = ""
        self.probe_status = 200
        self.check_only = False
        self.service = '{ path=/usr/bin/dockerd ; argv[]=/usr/bin/dockerd -H fd:// ; ignore_errors=no ; }'
        self.initial = {"RegistryConfig": {"IndexConfigs": {}}, "HttpProxy": "", "HttpsProxy": "", "NoProxy": "localhost,custom.internal"}
        self.current = self.initial
        self.script = REGISTRY_SETUP_SCRIPT.replace("/etc/docker/daemon.json", str(self.config)).replace(
            "/etc/systemd/system/docker.service.d/zz-luma-registry-no-proxy.conf", str(self.dropin))

    def run_script(self):
        def check_output(args, **kwargs):
            if args[0] == 'docker':
                self.assertEqual(args[1:3], ('--host', 'unix:///var/run/docker.sock'))
                self.assertFalse(any(key.startswith('DOCKER_') for key in kwargs['env']))
                args = (args[0], *args[3:])
            self.calls.append(args)
            if args[:2] == ('docker', 'info'):
                return json.dumps(self.current)
            if args[:2] == ('docker', 'ps'):
                return self.containers
            if args == ('systemctl', 'restart', 'docker'):
                config = json.loads(self.config.read_text())
                proxy = self.dropin.read_text().split('NO_PROXY=')[1].split('"')[0]
                self.current = {"RegistryConfig": {"IndexConfigs": {h: {"Secure": False} for h in config['insecure-registries']}}, "HttpProxy": self.current["HttpProxy"], "HttpsProxy": self.current["HttpsProxy"], "NoProxy": proxy}
            if args == ('systemctl', 'is-active', 'docker'):
                return 'active'
            if args == ('systemctl', 'show', 'docker', '--property=ExecStart', '--value'):
                return self.service
            return ''
        response = Mock(status=self.probe_status)
        context = Mock()
        context.__enter__ = Mock(return_value=response)
        context.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = context
        with patch('sys.argv', ['setup', json.dumps([HOST]), 'true' if self.check_only else 'false']), patch('subprocess.check_output', side_effect=check_output), patch(
            'urllib.request.build_opener', return_value=opener):
            exec(compile(self.script, '<registry-setup>', 'exec'), {})
        return opener

    def test_fresh_setup_preserves_settings_and_is_idempotent(self):
        original = {"log-driver": "local", "insecure-registries": ["old.internal:5000"]}
        self.config.write_text(json.dumps(original))
        opener = self.run_script()
        self.assertEqual(json.loads(self.config.read_text())['log-driver'], 'local')
        self.assertEqual(json.loads(self.config.read_text())['insecure-registries'], ['old.internal:5000', HOST])
        self.assertEqual(json.loads(self.config.with_name('daemon.json.luma-registry.bak').read_text()), original)
        self.assertTrue(self.dropin.read_text().startswith('[Service]\n'))
        self.assertIn('custom.internal', self.dropin.read_text())
        opener.open.assert_called_once_with('http://' + HOST + '/v2/', timeout=15)
        self.calls.clear()
        self.containers = 'existing-running-container'
        self.run_script()
        self.assertNotIn(('systemctl', 'restart', 'docker'), self.calls)

    def test_malformed_config_is_not_overwritten(self):
        self.config.write_text('not json')
        with self.assertRaises(json.JSONDecodeError):
            self.run_script()
        self.assertEqual(self.config.read_text(), 'not json')
        self.assertNotIn(('systemctl', 'restart', 'docker'), self.calls)

    def test_busy_node_is_not_restarted_or_changed(self):
        self.containers = 'container-1'
        with self.assertRaisesRegex(RuntimeError, 'drain this node'):
            self.run_script()
        self.assertFalse(self.config.exists())
        self.assertFalse(self.dropin.exists())
        self.assertNotIn(('systemctl', 'restart', 'docker'), self.calls)

    def test_daemon_proxy_settings_are_preserved(self):
        self.config.write_text(json.dumps({'proxies': {'http-proxy': 'http://proxy:7890'}}))
        self.run_script()
        config = json.loads(self.config.read_text())
        self.assertEqual(config['proxies']['http-proxy'], 'http://proxy:7890')
        self.assertIn(HOST, config['proxies']['no-proxy'])

    def test_unreachable_registry_fails_setup(self):
        self.probe_status = 503
        with self.assertRaisesRegex(RuntimeError, 'probe failed'):
            self.run_script()

    def test_ready_daemon_configured_elsewhere_is_a_noop_on_a_busy_node(self):
        self.current = {"RegistryConfig": {"IndexConfigs": {HOST: {"Secure": False}}}, "HttpProxy": "", "HttpsProxy": "", "NoProxy": ""}
        self.containers = 'production-container'
        self.run_script()
        self.assertFalse(self.config.exists())
        self.assertFalse(self.dropin.exists())
        self.assertFalse(any(call[0] == 'systemctl' for call in self.calls))

    def test_check_only_fails_without_modifying_an_unconfigured_node(self):
        self.check_only = True
        with self.assertRaisesRegex(RuntimeError, 'read-only'):
            self.run_script()
        self.assertFalse(self.config.exists())
        self.assertFalse(self.dropin.exists())
        self.assertFalse(any(call[0] == 'systemctl' for call in self.calls))

    def test_custom_owner_and_conflicting_service_flags_are_not_overwritten(self):
        for args in ('--config-file=/srv/docker.json', '--insecure-registry=old.internal:5000', '--no-proxy=localhost', '-H unix:///tmp/other.sock', '-Hunix:///tmp/other.sock'):
            with self.subTest(args=args):
                self.service = '{ path=/usr/bin/dockerd ; argv[]=/usr/bin/dockerd ' + args + ' ; ignore_errors=no ; }'
                with self.assertRaisesRegex(RuntimeError, 'maintenance window|maintenance is required'):
                    self.run_script()
                self.assertFalse(self.config.exists())
                self.assertFalse(self.dropin.exists())
                self.assertNotIn(('systemctl', 'restart', 'docker'), self.calls)

    def test_active_proxy_requires_a_real_daemon_bypass(self):
        self.check_only = True
        self.current = {"RegistryConfig": {"IndexConfigs": {HOST: {"Secure": False}}}, "HttpProxy": "", "HttpsProxy": "http://proxy:7890", "NoProxy": "localhost"}
        with self.assertRaisesRegex(RuntimeError, 'read-only'):
            self.run_script()
        self.current['NoProxy'] += ',' + HOST
        self.run_script()
        self.assertFalse(self.config.exists())

    def test_existing_proxy_bypass_variants_allow_busy_runtime_noop(self):
        self.containers = 'production-container'
        for no_proxy in ('100.64.0.0/10', '100.64.0.70', HOST, '*'):
            with self.subTest(no_proxy=no_proxy):
                self.current = {"RegistryConfig": {"IndexConfigs": {HOST: {"Secure": False}}}, "HttpProxy": "", "HttpsProxy": "http://proxy:7890", "NoProxy": no_proxy}
                self.run_script()
                self.assertFalse(self.config.exists())
                self.assertFalse(self.dropin.exists())
                self.assertFalse(any(call[0] == 'systemctl' for call in self.calls))

    def test_missing_or_wrong_cased_proxy_facts_fail_before_any_change(self):
        for proxy_fields in ({}, {"HTTPProxy": "http://proxy:7890", "HTTPSProxy": "", "NoProxy": ""},
                             {"HttpProxy": None, "HttpsProxy": "", "NoProxy": ""}):
            self.current = {"RegistryConfig": {"IndexConfigs": {HOST: {"Secure": False}}}, **proxy_fields}
            with self.subTest(proxy_fields=proxy_fields), self.assertRaisesRegex(RuntimeError, "invalid proxy information"):
                self.run_script()
            self.assertFalse(self.config.exists())
            self.assertFalse(self.dropin.exists())
        self.assertFalse(any(call[0] == 'systemctl' for call in self.calls))

    def test_non_finite_and_duplicate_json_do_not_replace_configuration(self):
        for value in ('{"value":NaN}', '{"value":Infinity}', '{"value":1,"value":2}'):
            with self.subTest(value=value):
                self.config.write_text(value)
                with self.assertRaises(ValueError):
                    self.run_script()
                self.assertEqual(self.config.read_text(), value)
        self.assertNotIn(('systemctl', 'restart', 'docker'), self.calls)


class RegistryJoinIntegrationTests(unittest.TestCase):
    def test_register_ignores_legacy_managed_registry_state_for_local_join(self):
        from luma.control.state import init_state, save_state
        from luma.control.server import handle_node_register
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'LUMA_CONTROL_STATE_DIR': tmp + '/state', 'LUMA_CONTROL_CONFIG': tmp + '/luma.yaml'}):
            Path(tmp, 'luma.yaml').write_text('defaults:\n  engine: nomad\n')
            state = init_state(domain='luma.example.com', cluster_id='test', overwrite=True)
            state['nomadRpcAddr'] = '100.64.0.1:4647'
            state['managedRegistryTransports'] = {HOST: 'http'}
            save_state(state)
            result = handle_node_register(state['joinToken'], {'nodeName': 'ppt', 'region': 'cn'})
            self.assertEqual(result['insecureRegistries'], [])

    def test_control_joins_without_managed_registry_capability(self):
        from luma.control.state import init_state, save_state
        from luma.control.server import handle_node_nomad_join
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'LUMA_CONTROL_STATE_DIR': tmp + '/state', 'LUMA_CONTROL_CONFIG': tmp + '/luma.yaml'}):
            Path(tmp, 'luma.yaml').write_text('defaults:\n  engine: nomad\n')
            state = init_state(domain='luma.example.com', cluster_id='test', overwrite=True)
            state['nomadRpcAddr'] = '100.64.0.1:4647'
            state['managedRegistryTransports'] = {HOST: 'http'}
            state['nodes'] = {'ppt': {'region': 'cn', 'nodeId': 'agent-id', 'agent': {'status': 'ready', 'capabilities': ['nomad-security-v1']}}}
            save_state(state)
            with patch('luma.control.server._run_node_agent_task', return_value={
                'nodeName': 'ppt', 'nodeId': 'nomad-id', 'tailscaleIP': '100.64.0.2'}) as task:
                handle_node_nomad_join(state['deployToken'], {'nodeName': 'ppt'})
            self.assertEqual(task.call_count, 1)
            self.assertEqual(task.call_args.args[2], 'join-nomad')
            self.assertNotIn('insecureRegistries', task.call_args.args[3])
            self.assertEqual(task.call_args.kwargs['required_capability'], 'nomad-security-v1')

    def test_agent_join_forwards_registry_policy(self):
        from luma.agent import execute_agent_task, node_agent_capabilities
        with patch('luma.bootstrap.install_nomad_node', return_value=[] ) as install, patch(
            'luma.bootstrap.local_nomad_node_info', return_value=('ppt', 'node-id')), patch(
            'luma.bootstrap._tailscale_ip', return_value='100.64.0.2'):
            execute_agent_task({'action': 'join-nomad', 'payload': {
                'nodeName': 'ppt', 'region': 'cn', 'serverAddr': '100.64.0.1:4647', 'insecureRegistries': [HOST]}})
        self.assertEqual(install.call_args.kwargs['insecure_registries'], [HOST])
        self.assertIn('nomad-join-registry-v1', node_agent_capabilities('linux'))

    def test_setup_failure_prevents_nomad_install(self):
        from luma.bootstrap import install_nomad_node
        from luma.config import NodeConfig
        from luma.nomad_security import NOMAD_VERSION
        node = NodeConfig(name='ppt', host='ppt', region='cn', roles=['cn'], raw={})
        with patch('luma.bootstrap.LocalExecutor') as executor, patch('luma.bootstrap.install_docker'), patch(
            'luma.bootstrap.setup_tailscale'), patch('luma.nomad_node.detect_os', return_value='linux'), patch(
            'luma.registry_access.configure_join_registries', side_effect=LumaError('registry unreachable')):
            executor.return_value.sudo_result.return_value = Mock(code=1, output='')
            with self.assertRaisesRegex(LumaError, 'registry unreachable'):
                install_nomad_node(node, role='client', region='cn', node_name='ppt', insecure_registries=[HOST], security={'schema': 1, 'aclRequired': True, 'nomadVersion': NOMAD_VERSION})
        executor.return_value.sudo.assert_not_called()

    def test_json_progress_is_flushed(self):
        from luma.cli.common import _print_json
        stream = Mock()
        _print_json({'type': 'event'}, file=stream)
        stream.flush.assert_called_once()


class RegistryHttpFallbackTests(unittest.TestCase):
    def test_recorded_transport_wins(self):
        state = {"managedRegistryTransports": {"registry.example.com": "http", HOST: "https"}}
        self.assertTrue(registry_host_allows_http(state, "registry.example.com"))
        self.assertFalse(registry_host_allows_http(state, HOST))

    def test_private_mesh_and_loopback_registries_allow_http(self):
        for host in (HOST, "127.0.0.1:5000", "localhost:5000", "10.0.0.5:5000"):
            with self.subTest(host=host):
                self.assertTrue(registry_host_allows_http({}, host))

    def test_public_hostnames_require_tls(self):
        for host in ("ghcr.io", "registry.example.com:5000", "8.8.8.8:5000"):
            with self.subTest(host=host):
                self.assertFalse(registry_host_allows_http({}, host))
