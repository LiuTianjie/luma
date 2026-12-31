"""Shared manager/worker probe. Only local service evidence can authorize recovery."""
from __future__ import annotations

import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import time
from typing import NamedTuple


RECOVERY_COOLDOWN = 15 * 60
MIN_SAMPLE_GAP = 30
MAX_SAMPLE_GAP = 180


def probe_command(role: str) -> str:
    """Ship the same standalone probe with both installed shell wrappers."""
    source = Path(__file__).read_text(encoding="utf-8")
    return (
        f'exec {shlex.quote(sys.executable)} -I - {role} "$peers" "$ports" <<\'LUMA_PROBE\'\n'
        f"{source}\nLUMA_PROBE\n"
    )


class Fault(NamedTuple):
    reason: str
    pid: int
    command: tuple[str, ...]


def output(*args: str, timeout: int = 5) -> str | None:
    """Separate command timeouts from unavailable tools and nonzero exits."""
    try:
        return subprocess.check_output(args, text=True, timeout=timeout, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        return None


def local_fault(timed_out: bool) -> Fault | None:
    # Being stopped, logged out or unable to reach the control server is not a crash.
    if sys.platform == "linux":
        info = output("systemctl", "show", "tailscaled.service",
                      "-p", "LoadState,UnitFileState,ActiveState,MainPID") or ""
        unit = dict(line.split("=", 1) for line in info.splitlines() if "=" in line)
        if unit.get("LoadState") != "loaded" or unit.get("UnitFileState") != "enabled":
            print("local: no enabled tailscaled unit verified")
            return None
        if unit.get("ActiveState") == "failed":
            return Fault("daemon failed", 0, ("systemctl", "start", "tailscaled.service"))
        if unit.get("ActiveState") != "active" or not timed_out:
            print(f"local: service={unit.get('ActiveState', 'unknown')}, check the Tailscale client")
            return None
        pid = int(unit.get("MainPID") or 0)
        command = ("systemctl", "try-restart", "tailscaled.service")
    elif sys.platform == "darwin" and timed_out:
        for prefix in ("W5364U7YZB.", ""):
            label = f"system/{prefix}io.tailscale.ipn.macsys.network-extension"
            info = output("launchctl", "print", label) or ""
            match = re.search(r"^\s*pid = (\d+)\s*$", info, re.MULTILINE)
            if match:
                pid = int(match.group(1))
                command = ("launchctl", "kickstart", "-k", label)
                break
        else:
            return None
    else:
        return None

    # Both requests go to the local daemon. Neither requires a reachable peer.
    if pid > 0:
        try:
            output("tailscale", "ip", "-4")
        except subprocess.TimeoutExpired:
            return Fault("local API unresponsive", pid, command)
    return None


def inspect_local() -> tuple[dict, Fault | None]:
    try:
        raw = output("tailscale", "status", "--json")
        timed_out = False
    except subprocess.TimeoutExpired:
        raw, timed_out = None, True
    if raw is None:
        try:
            return {}, local_fault(timed_out)
        except subprocess.TimeoutExpired:
            print("local: unable to verify service state")
            return {}, None
    try:
        status = json.loads(raw)
    except ValueError:
        status = {}
    return status if isinstance(status, dict) else {}, None


def check_local(threshold: int, state_path: Path) -> dict:
    """Count only consecutive observations of the same local failure on this host."""
    state_path.parent.mkdir(mode=0o755, exist_ok=True, parents=True)
    with state_path.open("a+") as handle:
        # Manager and node timers may run on the same host in the same minute.
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        try:
            state = json.load(handle)
        except ValueError:
            state = {}
        fields = ("seen", "count", "last_action")
        if not isinstance(state, dict) or not all(isinstance(state.get(k, 0), int) for k in fields):
            state = {}
        status, fault = inspect_local()
        now = int(time.time())
        if not fault:
            if state.get("fault"):
                handle.truncate(0)
                json.dump({"last_action": state.get("last_action", 0)}, handle)
            return status

        key = f"{fault.reason}:{fault.pid}"
        age = now - state.get("seen", 0)
        count = 1
        if state.get("fault") == key and 0 <= age < MAX_SAMPLE_GAP:
            if age < MIN_SAMPLE_GAP:
                return {}
            count += state.get("count", 0)
        print(f"local: {key}, consecutive={count}/{threshold}")
        last_action = state.get("last_action", 0)
        recover = count >= threshold and now - last_action >= RECOVERY_COOLDOWN
        if recover:
            # Recheck under the lock to avoid restarting a newly healthy daemon.
            status, current = inspect_local()
            if current != fault:
                print("local: fault changed on recheck, cancelling recovery")
                handle.truncate(0)
                json.dump({"last_action": last_action}, handle)
                return status
        handle.truncate(0)
        json.dump({"fault": key, "seen": now, "count": 0 if recover else count,
                   "last_action": now if recover else last_action}, handle)
        handle.flush()
        if recover:
            print(f"local: {fault.reason}, running {' '.join(fault.command)}", flush=True)
            subprocess.run(fault.command, timeout=30, check=True)
        elif count >= threshold:
            print("local: recovery cooldown active")
        return {}


def probe_peers(status: dict, peers: str, ports: str) -> None:
    backend = status.get("BackendState")
    if backend != "Running" or (status.get("Self") or {}).get("Online") is not True:
        print(f"local: backend={backend or 'unknown'}, online state unconfirmed, skipping peer probes")
        return
    online = {ip: peer.get("Online") for peer in (status.get("Peer") or {}).values()
              for ip in peer.get("TailscaleIPs") or []}
    local = set(status.get("TailscaleIPs") or []) | set(status["Self"].get("TailscaleIPs") or [])
    unreachable = []
    reachable = 0
    for raw in sorted(set(peers.replace(",", " ").split())):
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            continue
        host = str(addr)
        if host in local or not (addr in ipaddress.ip_network("100.64.0.0/10")
                                 or addr in ipaddress.ip_network("fd7a:115c:a1e0::/48")):
            continue
        if online.get(host) is False:
            print(f"peer: {host} reported offline by Tailscale")
            continue
        try:
            pong = output("tailscale", "ping", "--timeout=3s", "--c", "2", host, timeout=8)
        except subprocess.TimeoutExpired:
            pong = None
        if pong is None:
            unreachable.append(host)
            continue
        reachable += 1
        for port in ports.split():
            if not port.isdecimal() or not 0 < int(port) <= 65535:
                continue
            try:
                with socket.create_connection((host, int(port)), timeout=3):
                    pass
            except OSError as exc:
                print(f"tcp: {host}:{port} failed after successful ping ({exc}), check listener or policy")
    if unreachable:
        scope = f"{reachable} other peer(s) reachable" if reachable else "no responding peer, cause unknown"
        print(f"path: ping failed for {', '.join(unreachable)}, {scope}")


def main(role: str, peers: str, ports: str) -> None:
    name = "LUMA_NODE_TAILSCALE_WATCHDOG_THRESHOLD" if role == "node" else "LUMA_TAILSCALE_WATCHDOG_THRESHOLD"
    value = os.environ.get(name, "")
    threshold = max(1, int(value)) if value.isdecimal() else 3
    status = check_local(threshold, Path("/var/run/luma/tailscale-watchdog-local.json"))
    if status:
        probe_peers(status, peers, ports)
    else:
        print("local: no usable status, skipping peer probes")


if __name__ == "__main__":
    main(*sys.argv[1:])
