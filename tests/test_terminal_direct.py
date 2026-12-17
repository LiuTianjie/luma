"""Unit tests for direct node-local TLS terminal bind defaults and config."""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from luma.terminal_direct import DIRECT_PORT, DirectTerminals, default_listen_host


class DirectTerminalHardeningTests(unittest.TestCase):
    def test_default_listen_host_prefers_tailscale_cgnat_ipv4(self):
        self.assertEqual(
            default_listen_host(["192.168.1.20", "100.88.12.34", "203.0.113.5"]),
            "100.88.12.34",
        )
        # Boundary addresses in 100.64.0.0/10
        self.assertEqual(default_listen_host(["10.0.0.2", "100.64.0.1"]), "100.64.0.1")
        self.assertEqual(default_listen_host(["10.0.0.2", "100.127.255.254"]), "100.127.255.254")
        # Just outside 100.64.0.0/10 must NOT match as Tailscale
        self.assertEqual(default_listen_host(["100.63.255.254", "100.128.0.1"]), "0.0.0.0")

    def test_default_listen_host_falls_back_to_all_interfaces_without_tailscale(self):
        self.assertEqual(default_listen_host(["192.168.1.5", "10.0.0.4", "invalid"]), "0.0.0.0")
        self.assertEqual(default_listen_host([]), "0.0.0.0")
        with patch("luma.terminal_direct._tailscale_ipv4", return_value=None), \
             patch("luma.terminal_direct.local_addresses", return_value=["10.0.0.5", "100.77.1.2"]):
            self.assertEqual(default_listen_host(), "100.77.1.2")

    def test_default_listen_host_prefers_tailscale_cli_and_interface_over_other_cgnat_nics(self):
        import json as _json

        # 1. `tailscale ip -4` wins over non-Tailscale CGNAT addresses in local_addresses().
        with patch("luma.terminal_direct.subprocess.check_output", return_value="100.99.8.7\n") as check_out, \
             patch("luma.terminal_direct.local_addresses", return_value=["100.64.1.10", "100.99.8.7"]):
            self.assertEqual(default_listen_host(), "100.99.8.7")
        self.assertEqual(check_out.call_args.args[0], ["tailscale", "ip", "-4"])
        self.assertEqual(check_out.call_args.kwargs.get("timeout"), 2)

        # 2. Linux fallback: when `tailscale ip -4` is unavailable, prefer tailscale0 over eth0 CGNAT & utun0.
        linux_ip_json = _json.dumps([
            {"ifname": "eth0", "addr_info": [{"family": "inet", "local": "100.64.1.10"}]},
            {"ifname": "utun0", "addr_info": [{"family": "inet", "local": "100.70.2.2"}]},
            {"ifname": "tailscale0", "addr_info": [{"family": "inet", "local": "100.100.2.3"}]},
        ])

        def fake_linux_cmd(cmd, **kwargs):
            if cmd == ["tailscale", "ip", "-4"]:
                raise FileNotFoundError("tailscale")
            if cmd == ["ip", "-j", "address", "show"]:
                return linux_ip_json
            raise AssertionError(f"unexpected cmd: {cmd}")

        with patch("luma.terminal_direct.platform.system", return_value="Linux"), \
             patch("luma.terminal_direct.subprocess.check_output", side_effect=fake_linux_cmd), \
             patch("luma.terminal_direct.local_addresses", return_value=["100.64.1.10"]):
            self.assertEqual(default_listen_host(), "100.100.2.3")

        # 3. macOS fallback: prefer utun* with CGNAT over en0 with CGNAT.
        darwin_ifconfig = (
            "en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500\n"
            "\tinet 100.64.1.10 netmask 0xffff0000 broadcast 100.64.255.255\n"
            "utun0: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1380\n"
            "\tinet 192.168.50.1 --> 192.168.50.1 netmask 0xffffff00\n"
            "utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280\n"
            "\tinet 100.88.4.5 --> 100.88.4.5 netmask 0xffffffff\n"
        )

        def fake_darwin_cmd(cmd, **kwargs):
            if cmd == ["tailscale", "ip", "-4"]:
                raise FileNotFoundError("tailscale")
            if cmd == ["/sbin/ifconfig"]:
                return darwin_ifconfig
            raise AssertionError(f"unexpected cmd: {cmd}")

        with patch("luma.terminal_direct.platform.system", return_value="Darwin"), \
             patch("luma.terminal_direct.subprocess.check_output", side_effect=fake_darwin_cmd), \
             patch("luma.terminal_direct.local_addresses", return_value=["100.64.1.10"]):
            self.assertEqual(default_listen_host(), "100.88.4.5")

    def test_direct_terminals_start_uses_tailscale_default_or_explicit_host(self):
        async def run_case(cfg: dict, addresses: list[str]):
            port = int(cfg.get("terminalDirect", {}).get("port", DIRECT_PORT))
            fake_sock = MagicMock()
            fake_sock.getsockname.return_value = ("0.0.0.0", port)
            fake_server = MagicMock()
            fake_server.sockets = [fake_sock]
            fake_server.close = MagicMock()
            fake_server.wait_closed = AsyncMock()
            serve_mock = AsyncMock(return_value=fake_server)
            term = DirectTerminals(cfg, outbound=asyncio.Queue(), open_terminal=AsyncMock())
            with patch("websockets.asyncio.server.serve", serve_mock), \
                 patch("luma.terminal_direct._tailscale_ipv4", return_value=None), \
                 patch("luma.terminal_direct.local_addresses", return_value=addresses), \
                 patch("luma.terminal_direct._server_tls", return_value=(MagicMock(), "deadbeef")):
                await term.start()
                await term.stop()
            return serve_mock.call_args, term.urls

        # Default (no listenHost) binds to detected Tailscale CGNAT address.
        call_args, urls = asyncio.run(run_case({}, ["192.168.1.10", "100.64.5.9"]))
        self.assertEqual(call_args.args[1], "100.64.5.9")
        self.assertEqual(call_args.args[2], DIRECT_PORT)
        self.assertEqual(urls, [f"wss://100.64.5.9:{DIRECT_PORT}/v1/terminal/direct"])

        # Explicit listenHost overrides default detection.
        call_args2, urls2 = asyncio.run(
            run_case({"terminalDirect": {"listenHost": "127.0.0.1", "port": 18443}}, ["100.64.5.9"])
        )
        self.assertEqual(call_args2.args[1], "127.0.0.1")
        self.assertEqual(call_args2.args[2], 18443)
        self.assertEqual(urls2, ["wss://127.0.0.1:18443/v1/terminal/direct"])

        # No Tailscale address -> falls back to 0.0.0.0.
        call_args3, _ = asyncio.run(run_case({}, ["192.168.1.10"]))
        self.assertEqual(call_args3.args[1], "0.0.0.0")


if __name__ == "__main__":
    unittest.main()
