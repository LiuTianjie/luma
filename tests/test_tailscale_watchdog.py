"""Recovery decisions use local evidence, independent of probe counts."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from luma import tailscale_watchdog as wd


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state"
        self.clock = 1_000_000
        self.unit = "LoadState=loaded\nUnitFileState=enabled\nActiveState=active\nMainPID=23"
        self.status = {"BackendState": "Running", "Self": {"Online": True},
                       "Peer": {"a": {"Online": False, "TailscaleIPs": ["100.64.0.2"]},
                                "b": {"Online": True, "TailscaleIPs": ["100.64.0.3"]}}}
        self.log = io.StringIO()
        self.action = self.mock(wd.subprocess, "run")
        self.mock(wd.sys, "platform", "linux")
        self.mock(wd.time, "time", side_effect=lambda: self.clock)
        self.mock(wd, "output", side_effect=self.query)

    def mock(self, *args, **kwargs):
        context = patch.object(*args, **kwargs)
        self.addCleanup(context.stop)
        return context.start()

    def query(self, command, action, *args, **kwargs):
        if action == "show":
            return self.unit
        if action == "print":
            return "  pid = 42\n"
        if action == "ping":
            return "pong" if args[-1] == "100.64.0.3" else None
        if self.status == "timeout":
            raise subprocess.TimeoutExpired(command, 5)
        return json.dumps(self.status) if self.status else None

    def tick(self, rounds=1):
        for _ in range(rounds):
            self.clock += 60
            with redirect_stdout(self.log):
                wd.check_local(3, self.path)

    def test_peer_offline_path_and_port_outages_do_not_build_local_failures(self):
        self.mock(wd.socket, "create_connection", side_effect=ConnectionRefusedError())
        with redirect_stdout(self.log):
            for _ in range(4):
                self.clock += 60
                status = wd.check_local(3, self.path)
                wd.probe_peers(status, "100.64.0.2,100.64.0.3,100.64.0.4", "4647")
                wd.probe_peers(status, "100.64.0.4", "4647")
        self.assertIn("reported offline", self.log.getvalue())
        self.assertIn("1 other peer(s) reachable", self.log.getvalue())
        self.assertIn("no responding peer", self.log.getvalue())
        self.assertIn("failed after successful ping", self.log.getvalue())
        self.status = "timeout"
        self.tick()
        self.action.assert_not_called()

    def test_inactive_auth_and_unknown_states_never_recover(self):
        for state in ("Stopped", "NeedsLogin", "Starting", "NeedsMachineAuth"):
            self.status = {"BackendState": state}
            self.tick(3)
        self.status = None
        self.unit = self.unit.replace("=active", "=inactive")
        self.tick(3)
        self.action.assert_not_called()

    def test_failed_unit_starts_only_after_three_rounds_and_respects_cooldown(self):
        self.unit = self.unit.replace("=active", "=failed").replace("MainPID=23", "MainPID=0")
        self.status = None
        self.tick(2)
        self.action.assert_not_called()
        self.tick(4)
        self.action.assert_called_once_with(("systemctl", "start", "tailscaled.service"), timeout=30, check=True)

    def test_stalled_daemon_requires_same_process_and_fresh_evidence(self):
        self.status = "timeout"
        self.tick(2)
        self.unit = self.unit.replace("MainPID=23", "MainPID=52")
        self.tick(2)
        self.action.assert_not_called()
        self.tick()
        self.action.assert_called_once_with(("systemctl", "try-restart", "tailscaled.service"), timeout=30, check=True)

    def test_healthy_recheck_cancels_recovery_and_resets_counter(self):
        fault = wd.Fault("daemon failed", 0, ("systemctl", "start", "tailscaled.service"))
        with patch.object(wd, "inspect_local", side_effect=[({}, fault)] * 3 + [(self.status, None), ({}, fault)]):
            self.tick(4)
        self.action.assert_not_called()

    def test_macos_recovery_targets_only_the_verified_extension(self):
        self.mock(wd.sys, "platform", "darwin")
        self.status = "timeout"
        self.tick(3)
        self.action.assert_called_once_with(
            ("launchctl", "kickstart", "-k", "system/W5364U7YZB.io.tailscale.ipn.macsys.network-extension"),
            timeout=30, check=True,
        )
