"""Nomad certificate maintenance and enrollment supervisor.

Normal bootstrap and updates install ``luma-nomad-security.service`` to sign
pending node enrollments and renew expiring Nomad server, client, and consumer
certificates. The historical one-time Nomad 1.9 -> 2.1 migration has been
retired; the private journal is retained for enrolled identities and renewal
continuity.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import json
import os
import re
import shlex
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping

import yaml

from .errors import LumaError, NomadUpgradePending as Pending
from .local import LocalExecutor
from .nomad_api import NomadApi
from .nomad_migration_node import CAPABILITY, snapshot
from .nomad_pki import expires_soon, prepare_manager, sign_csr, sign_enrollments
from .nomad_security import (
    ADMIN_ROOT,
    ROLES,
    authority_digest,
    job_digest,
    nomad_token,
    prepare_job,
    private_read,
    private_write,
    read_private_json,
    security_root,
    validate_application,
    workload_policy_lock,
)

JOURNAL = ADMIN_ROOT / "upgrade.json"


def _read_journal(*, optional: bool = False) -> dict[str, Any]:
    from .secret_storage import context, loads
    raw = private_read(JOURNAL, optional=optional)
    if not raw and optional:
        return {}
    value = loads(raw, context("nomad-upgrade"))
    if not isinstance(value, dict):
        raise LumaError("invalid Nomad upgrade journal")
    return value


def _write_journal(journal: Mapping[str, Any]) -> None:
    from .secret_storage import context, dumps
    private_write(JOURNAL, dumps(journal, context("nomad-upgrade")) + "\n")


@contextmanager
def _journal_lock():
    ADMIN_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(ADMIN_ROOT / "upgrade.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _state() -> dict[str, Any]:
    from .control.state import load_state
    return load_state()


def install_supervisor() -> None:
    service = ("[Unit]\nDescription=Luma Nomad certificate maintenance and enrollment\n"
               "Wants=network-online.target\nAfter=network-online.target\nStartLimitIntervalSec=0\n\n"
               "[Service]\nType=simple\nUser=root\nUMask=0077\n"
               f"ExecStart={shlex.join([sys.executable, '-m', 'luma.nomad_upgrade', 'run'])}\n"
               "Environment=LUMA_CONTROL_CONFIG=/opt/luma/luma.yaml\n"
               "Restart=always\nRestartSec=10\nKillMode=process\n\n[Install]\nWantedBy=multi-user.target\n")
    private_write(Path("/etc/systemd/system/luma-nomad-security.service"), service, mode=0o644)
    LocalExecutor().run("systemctl daemon-reload && systemctl enable luma-nomad-security && systemctl restart luma-nomad-security", timeout=60)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def control_task(state: Mapping[str, Any], name: str, key: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    # Host-local Control is deliberately bound to loopback. Using it here
    # avoids depending on public ingress while replacing its discovery token.
    data = json.dumps({"nodeName": name, "operationKey": key, "payload": payload}).encode()
    request = urllib.request.Request("http://127.0.0.1:8080/v1/security/nomad/tasks", data=data,
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + str(state["deployToken"])})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open(request, timeout=15) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        # Do not echo a task response: it can contain diagnostic data from the
        # host. The API persists the useful, sanitized terminal message.
        raise LumaError(f"Control has not accepted the security step (HTTP {exc.code}); certificate maintenance remains pending") from None
    except (OSError, ValueError, urllib.error.URLError):
        raise LumaError("Control is unavailable during certificate maintenance; the saved step will resume") from None


def registered_nodes(state: Mapping[str, Any], manager_id: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    nodes: dict[str, dict[str, Any]] = {}
    waiting: list[str] = []
    seen: set[str] = set()
    for name, record in sorted((state.get("nodes") or {}).items()):
        agent = record.get("agent") or {}
        node_id = str(record.get("nomadNodeId") or record.get("nodeId") or agent.get("nodeId") or "")
        if not node_id or node_id == manager_id:
            continue
        if node_id in seen:
            raise LumaError("multiple Luma records claim the same Nomad node; resolve the registration before certificate maintenance")
        seen.add(node_id)
        nodes[name] = {"nodeId": node_id, "address": str(record.get("tailscaleIP") or "")}
        if CAPABILITY not in (agent.get("capabilities") or []) or time.time() - int(agent.get("lastSeen") or 0) > 120:
            waiting.append(name)
    return nodes, waiting


def _source_jobs(state: Mapping[str, Any], *, only_ids: set[str] | None = None) -> dict[str, dict[str, Any]]:
    from .config import load_config
    config_path = Path(os.environ.get("LUMA_CONTROL_CONFIG") or "/opt/luma/luma.yaml")
    config = load_config(config_path)
    root = config.stack_root
    if not root.is_absolute():
        root = config_path.parent / root
    sources = {}
    records = state.get("deployments") or {}
    for kind in ("services", "compose"):
        for slug, record in (records.get(kind) or {}).items():
            if not isinstance(record, dict) or not record.get("manifest") or not re_slug(slug):
                continue
            if only_ids is not None and slug not in only_ids:
                continue
            spec = yaml.safe_load(record["manifest"]) or {}
            region = str(spec.get("region") or record.get("region") or "")
            path = root / "compose" / slug / (slug + ".nomad.json") if kind == "compose" else root / region / slug / (slug + ".nomad.json")
            custom = spec.get("stackPath")
            if custom:
                path = Path(custom)
                if not path.is_absolute():
                    path = config_path.parent / path
            if path.is_symlink() or root.resolve() not in path.resolve().parents:
                raise LumaError("recorded Nomad artifact escapes the managed stack directory")
            if path.is_file():
                job = json.loads(path.read_text()).get("Job")
                if isinstance(job, dict) and job.get("ID") == slug:
                    validate_application(job)
                    sources[slug] = job
    from .control.node_ingress import canonical_node_name
    from .nomad_render import node_traefik_job_id
    for key, record in (state.get("nodes") or {}).items():
        if not isinstance(record, Mapping):
            continue
        ingress = record.get("publicIngress")
        if not isinstance(ingress, Mapping) or not ingress.get("enabled"):
            continue
        node_name = canonical_node_name(str(key), record)
        expected_id = node_traefik_job_id(node_name)
        job_id = str(ingress.get("jobId") or expected_id)
        if only_ids is not None and job_id not in only_ids:
            continue
        if job_id != expected_id or not re_slug(job_id):
            raise LumaError("recorded node ingress identifier does not match its node")
        path = root / "node-edge" / job_id / (job_id + ".nomad.json")
        if path.is_symlink() or root.resolve() not in path.resolve().parents:
            raise LumaError("recorded Nomad artifact escapes the managed stack directory")
        if path.is_file():
            job = json.loads(path.read_text()).get("Job")
            if isinstance(job, dict) and job.get("ID") == job_id:
                validate_application(job)
                sources[job_id] = job
    return sources


def re_slug(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value))


def _matches_expected_job(job: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    if not expected or authority_digest(expected) != authority_digest(job):
        return False
    if (job.get("Meta") or {}).get("luma.secrets.version") != (expected.get("Meta") or {}).get("luma.secrets.version"):
        return False
    expected_tasks = {(g["Name"], t["Name"]): t for g in expected.get("TaskGroups") or [] for t in g.get("Tasks") or []}
    for group in job.get("TaskGroups") or []:
        for task in group.get("Tasks") or []:
            original = expected_tasks.get((group["Name"], task["Name"])) or {}
            if (original.get("Env") or {}) != (task.get("Env") or {}):
                return False
            def secret_bindings(value):
                return [{"Name": item.get("Name"), "Provider": item.get("Provider"), "Path": item.get("Path"), "Config": item.get("Config") or {}, "Env": item.get("Env") or {}} for item in value or []]
            if secret_bindings(original.get("Secrets")) != secret_bindings(task.get("Secrets")):
                return False
            if (original.get("Identity") or {}).get("Env", False) != (task.get("Identity") or {}).get("Env", False) or (original.get("Identity") or {}).get("File", False) != (task.get("Identity") or {}).get("File", False):
                return False
            for key in ("image", "command", "args", "entrypoint", "work_dir", "auth"):
                if ((original.get("Config") or {}).get(key) or None) != ((task.get("Config") or {}).get(key) or None):
                    return False
    return True


def _system_job(job: Mapping[str, Any]) -> bool:
    expected = read_private_json(ADMIN_ROOT / "system-jobs" / (str(job.get("ID")) + ".json"), optional=True).get("Job")
    if expected is None and job.get("ID") == "egress":
        # Manager refresh normally leaves egress running. Recognize its exact
        # installed renderer + configured image, not a job-name exemption.
        from .bootstrap import _egress_image
        from .config import load_config
        from .nomad_render import render_egress_job
        config = load_config(Path(os.environ.get("LUMA_CONTROL_CONFIG") or "/opt/luma/luma.yaml"))
        expected = json.loads(render_egress_job(image=_egress_image(config)))["Job"]
        if _matches_expected_job(job, expected):
            return True
        legacy = copy.deepcopy(expected)
        cfg = legacy["TaskGroups"][0]["Tasks"][0]["Config"]
        mount = cfg.pop("mount")[0]
        cfg["volumes"] = [mount["source"] + ":" + mount["target"]]
        return _matches_expected_job(job, legacy)
    return bool(expected) and _matches_expected_job(job, expected)


def inventory(
    state: Mapping[str, Any],
    nodes: Mapping[str, Any],
    *,
    consumers_only: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    client = NomadApi("http://127.0.0.1:4646", token=nomad_token())
    consumer_ids = {"traefik", "luma-observe"} if consumers_only else None
    sources = _source_jobs(state, only_ids=consumer_ids)
    allocations = client.request("GET", "/v1/allocations") or []
    mounts: dict[str, Any] = {name: {"mounts": [], "systemMounts": [], "trustedHost": node.get("role") == "server"} for name, node in nodes.items()}
    node_names = {value["nodeId"]: name for name, value in nodes.items() if value.get("nodeId")}
    jobs = []
    for stub in client.request("GET", "/v1/jobs?namespace=*") or []:
        if stub.get("Stop") or stub.get("Status") == "dead":
            continue
        namespace, job_id = str(stub.get("Namespace") or "default"), str(stub["ID"])
        if consumer_ids is not None and (namespace != "default" or job_id not in consumer_ids):
            continue
        if namespace != "default":
            raise LumaError("automatic security maintenance requires explicit policy for non-default Nomad namespaces")
        job = client.request("GET", "/v1/job/" + urllib.parse.quote(job_id, safe=""))
        system = job_id in {"luma-control", "traefik", "egress"} and _system_job(job)
        source = sources.get(job_id)
        if not system and (source is None or not _matches_expected_job(job, source)):
            raise LumaError(f"Nomad job {job_id} does not match a saved Luma deployment; automatic maintenance will not trust unknown live jobs")
        if not system:
            validate_application(job)
        job_mounts = [m for g in job.get("TaskGroups") or [] for t in g.get("Tasks") or [] for m in (t.get("Config") or {}).get("mount") or []]
        for allocation in allocations:
            if allocation.get("JobID") != job_id or allocation.get("ClientStatus") in {"complete", "failed", "lost"}:
                continue
            name = node_names.get(allocation.get("NodeID"))
            if not name:
                raise LumaError(f"Nomad job {job_id} runs on a node without an authenticated Luma registration")
            if system and name != next(n for n, v in nodes.items() if v["role"] == "server"):
                raise LumaError("system host permissions require the manager's independently verified profile")
            mounts[name]["systemMounts" if system else "mounts"].extend(job_mounts)
            mounts[name]["trustedHost"] |= bool(job_mounts)
        jobs.append({"Job": job, "system": system, "authoritySHA256": authority_digest(job)})
    return jobs, mounts


def _consumers(journal: dict[str, Any], *, consumers_only: bool = False) -> None:
    client = NomadApi("http://127.0.0.1:4646", token=nomad_token())
    with workload_policy_lock():
        policy = read_private_json(security_root() / "workloads.json")
        policy["mode"] = "enforce"
        private_write(security_root() / "workloads.json", json.dumps(policy))
    for item in journal["jobs"]:
        job_id = str(item["Job"]["ID"])
        if consumers_only and job_id not in {"traefik", "luma-observe"}:
            continue
        route = "/v1/job/" + urllib.parse.quote(job_id, safe="")
        current = client.request("GET", route)
        intent = item.get("consumerIntent")
        if intent:
            # Both documents were accepted from trusted sources and persisted
            # before submission. A lost response may leave either revision live.
            if not any(_matches_expected_job(current, intent[key]) for key in ("prior", "target")):
                raise LumaError("Nomad consumer changed outside its saved upgrade intent: " + job_id)
            target = copy.deepcopy(intent["target"])
        else:
            if authority_digest(current) != item["authoritySHA256"]:
                raise LumaError(f"Nomad job {job_id} changed during maintenance; its permissions must be inspected again")
            if item["system"]:
                if not _system_job(current):
                    raise LumaError("system consumer differs from the trusted installed renderer: " + job_id)
            else:
                validate_application(current)
            target = copy.deepcopy(current)
            prepare_job(target, enforce=True)
            if job_id in {"traefik", "luma-observe"}:
                intent = item["consumerIntent"] = {"prior": current, "target": target}
                _write_journal(journal)
        if item["system"]:
            grant = {"sha256": job_digest(target), "reason": "Verified installed Luma system renderer"}
        else:
            validate_application(target)
            grant = {"authoritySHA256": authority_digest(target), "reason": "Verified saved deployment and existing data mounts", "source": "luma-renderer"}
        with workload_policy_lock():
            policy = read_private_json(security_root() / "workloads.json")
            policy.setdefault("grants", {})["default/" + job_id] = grant
            private_write(security_root() / "workloads.json", json.dumps(policy))
        if intent:
            if not _matches_expected_job(current, target):
                response = client.request("POST", "/v1/jobs", {"Job": target, "EnforceIndex": True, "JobModifyIndex": current["JobModifyIndex"]})
                if not isinstance(response, dict) or not isinstance(response.get("JobModifyIndex"), int) or response["JobModifyIndex"] < 1:
                    raise LumaError("Nomad consumer submission did not return a verifiable revision")
                current = client.request("GET", route)
                if current.get("JobModifyIndex") != response["JobModifyIndex"] or not _matches_expected_job(current, target):
                    raise LumaError("Nomad consumer does not match its submitted security revision: " + job_id)
            item["consumerModifyIndex"] = current["JobModifyIndex"]
            item["authoritySHA256"] = authority_digest(current)
            item["Job"] = current
            _write_journal(journal)
            if item["system"]:
                private_write(ADMIN_ROOT / "system-jobs" / (job_id + ".json"), json.dumps({"Job": current}))
            item.pop("consumerIntent", None)
            _write_journal(journal)
    # Verify discovery/logging allocations correlate to the submitted revision.
    for item in journal["jobs"]:
        if not item.get("consumerModifyIndex"):
            continue
        job_id = item["Job"]["ID"]
        current = client.request("GET", "/v1/job/" + urllib.parse.quote(job_id, safe=""))
        if current.get("JobModifyIndex") != item["consumerModifyIndex"]:
            raise LumaError("Nomad consumer changed after its security update: " + job_id)
        allocs = client.request("GET", "/v1/job/" + urllib.parse.quote(job_id, safe="") + "/allocations") or []
        expected = sum(int(g.get("Count") or 0) for g in current.get("TaskGroups") or [])
        healthy = [a for a in allocs if a.get("JobVersion") == current.get("Version") and a.get("ClientStatus") == "running" and not any(s.get("Failed") for s in (a.get("TaskStates") or {}).values())]
        if len(healthy) < expected:
            raise Pending("Waiting for authenticated " + job_id + " consumers to become healthy")
        if job_id == "luma-observe":
            metrics = {"nomad-exporter": "luma_observe_nomad_up", "log-shipper": "luma_observe_log_shipper_nomad_up"}
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
            for group in current.get("TaskGroups") or []:
                for task in group.get("Tasks") or []:
                    metric = metrics.get(task.get("Name"))
                    if not metric:
                        continue
                    from .nomad_secrets import task_environment
                    environment = task_environment(client, current, group, task)
                    port = int(environment.get("LUMA_OBSERVE_PORT") or (9107 if task["Name"] == "nomad-exporter" else 9108))
                    try:
                        with opener.open(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
                            text = response.read(2 * 1024 * 1024).decode()
                        if not re.search(r"^" + re.escape(metric) + r" 1(?:\.0)?$", text, re.M):
                            raise Pending("Waiting for authenticated Nomad reads from " + task["Name"])
                    except (OSError, urllib.error.URLError):
                        raise Pending("Waiting for " + task["Name"] + " readiness") from None


def _refresh_node_traefik_consumers(state: Mapping[str, Any]) -> None:
    from .secret_storage import enabled as encrypted_storage
    if not encrypted_storage():
        return
    from .control.node_ingress import canonical_node_name
    from .nomad_render import node_traefik_job_id, render_node_traefik_job
    targets = []
    for key, record in sorted((state.get("nodes") or {}).items()):
        if not isinstance(record, Mapping):
            continue
        ingress = record.get("publicIngress")
        if not isinstance(ingress, Mapping) or not ingress.get("enabled"):
            continue
        node_name = canonical_node_name(str(key), record)
        expected_id = node_traefik_job_id(node_name)
        job_id = str(ingress.get("jobId") or expected_id)
        if job_id == expected_id and re_slug(job_id):
            targets.append((node_name, job_id))
    if not targets:
        return
    from .bootstrap import _acme_email, _traefik_image
    from .config import load_config
    from .control.resources import _registry_auth_for_image
    from .nomad_secrets import assert_protected_job, protect_job
    from .nomad_security import authorize_application

    config_path = Path(os.environ.get("LUMA_CONTROL_CONFIG") or "/opt/luma/luma.yaml")
    config = load_config(config_path)
    root = config.stack_root if config.stack_root.is_absolute() else config_path.parent / config.stack_root
    client = NomadApi("http://127.0.0.1:4646", token=nomad_token())
    for node_name, job_id in targets:
        route = "/v1/job/" + urllib.parse.quote(job_id, safe="")
        try:
            current = client.request("GET", route)
        except LumaError as exc:
            if "404" in str(exc) or "Nomad API error 404:" in str(exc):
                continue
            raise
        tasks = ((current.get("TaskGroups") or [{}])[0].get("Tasks") or [{}])
        image = str((tasks[0].get("Config") or {}).get("image") or _traefik_image(config))
        fresh = render_node_traefik_job(
            node=node_name,
            image=image,
            acme_email=_acme_email(config),
            cert_resolver=config.http_cert_resolver,
            nomad_addr="http://127.0.0.1:4646",
            registry_auth=_registry_auth_for_image(dict(state), image),
            as_json=False,
        )["Job"]
        prepare_job(fresh, enforce=True)
        protect_job(fresh, client)
        assert_protected_job(fresh)
        authorize_application(fresh)
        stack_path = root / "node-edge" / job_id / (job_id + ".nomad.json")
        if stack_path.is_symlink() or root.resolve() not in stack_path.resolve().parents:
            raise LumaError("recorded Nomad artifact escapes the managed stack directory")
        private_write(stack_path, json.dumps({"Job": fresh}, indent=2) + "\n")
        client.request("POST", "/v1/jobs", {"Job": fresh, "EnforceIndex": True, "JobModifyIndex": current["JobModifyIndex"]})


def _maintain_certificates(journal: dict[str, Any], state: Mapping[str, Any]) -> None:
    now = int(time.time())
    if now - int(journal.get("certificateCheckAt") or 0) < 3600:
        return
    manager = journal["nodes"][journal["manager"]]
    changed = expires_soon(ADMIN_ROOT / "tls") or any(expires_soon(security_root() / (role + ".d")) for role in ROLES)
    errors: list[str] = []
    pending_messages: list[str] = []
    if changed or journal.get("consumerRenewalPending"):
        if not journal.get("consumerRenewalPending"):
            # Normal application updates may have changed the saved sources
            # since migration. Revalidate only consumer specs so unrelated
            # application drift never blocks cluster PKI renewal.
            try:
                jobs, _ = inventory(state, journal["nodes"], consumers_only=True)
                journal["jobs"] = [item for item in journal["jobs"] if item["Job"]["ID"] not in {"traefik", "luma-observe"}] + [item for item in jobs if item["Job"]["ID"] in {"traefik", "luma-observe"}]
            except LumaError as exc:
                errors.append(f"consumer inventory failed: {exc}")
            journal["consumerRenewalPending"] = True
            _write_journal(journal)
        try:
            if changed:
                prepare_manager(manager["address"])
            LocalExecutor().run("systemctl reload nomad", timeout=30)
            _consumers(journal, consumers_only=True)
            _refresh_node_traefik_consumers(state)
            journal.pop("consumerRenewalPending", None)
            _write_journal(journal)
        except Pending as exc:
            pending_messages.append(str(exc))
        except LumaError as exc:
            errors.append(f"manager certificate refresh failed: {exc}")
    deferred = False
    for name, node in journal["nodes"].items():
        if name == journal["manager"]:
            continue
        agent = ((state.get("nodes") or {}).get(name) or {}).get("agent") or {}
        if CAPABILITY not in (agent.get("capabilities") or []) or now - int(agent.get("lastSeen") or 0) > 120:
            deferred = True
            continue
        try:
            # Renewal uses the node's own current CSR; private keys never leave it.
            epoch = now // 86400
            inspected = control_task(state, name, f"renew-inspect:{epoch}:{name}", {"schema": 1, "op": "certificate-request"})
            if inspected.get("status") in {"failed", "timeout", "interrupted"}:
                raise LumaError("Nomad certificate inspection failed on " + name + ": " + str(inspected.get("message") or "no valid response"))
            if inspected.get("status") != "succeeded":
                raise Pending("Checking Nomad certificate lifetime on " + name)
            facts = inspected.get("result") or {}
            if facts.get("nodeId") != node["nodeId"] or facts.get("address") != node["address"]:
                raise LumaError("certificate renewal does not match the enrolled node identity")
            if facts.get("certificateRenewalRequired"):
                renewal = journal.setdefault("renewals", {}).get(name)
                if renewal is None or renewal.get("epoch") != epoch:
                    renewal = {"epoch": epoch, "certificate": sign_csr(facts["csr"], role="client", address=node["address"])}
                    journal["renewals"][name] = renewal
                    _write_journal(journal)
                response = control_task(state, name, f"renew:{epoch}:{name}", {"schema": 1, "op": "renew", "nodeId": node["nodeId"], "address": node["address"], "certificate": renewal["certificate"]})
                if response.get("status") in {"failed", "timeout", "interrupted"}:
                    raise LumaError("Nomad certificate renewal failed on " + name + ": " + str(response.get("message") or "no valid response"))
                if response.get("status") != "succeeded":
                    raise Pending("Renewing Nomad certificate on " + name)
        except Pending as exc:
            pending_messages.append(str(exc))
        except LumaError as exc:
            errors.append(f"{name}: {exc}")
    if errors:
        raise LumaError("Nomad certificate maintenance failed: " + "; ".join(errors))
    if pending_messages:
        raise Pending("; ".join(pending_messages))
    journal["certificateCheckAt"] = now - 3540 if deferred else now
    _write_journal(journal)


def maintain_once() -> None:
    """Renew current node identities without reopening the legacy migration."""
    state = _state()
    with _journal_lock():
        local = snapshot()
        journal = _read_journal(optional=True)
        registered, _waiting = registered_nodes(state, local["nodeId"])
        previous = journal.get("nodes") or {}
        nodes = {local["node"]: local}
        for name, identity in registered.items():
            old = previous.get(name) or {}
            # Enrollment owns membership. Do not carry a renewal receipt from
            # a replaced node merely because it reused the same display name.
            if old.get("nodeId") != identity["nodeId"]:
                old = {}
                (journal.get("renewals") or {}).pop(name, None)
            nodes[name] = {**old, **identity}
        journal.update(manager=local["node"], managerId=local["nodeId"], nodes=nodes)
        journal.setdefault("jobs", [])
        _maintain_certificates(journal, state)


def run() -> None:
    # One supervisor owns the journal, including after an installer restart.
    fd = os.open(ADMIN_ROOT / "supervisor.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def enrollment_loop():
        while True:
            try:
                sign_enrollments(_state())
            except Exception:
                # Certificate requests time out explicitly at Control. Keep
                # this independent of slow downloads and node restarts.
                pass
            time.sleep(1)

    threading.Thread(target=enrollment_loop, name="nomad-enrollment", daemon=True).start()
    while True:
        try:
            maintain_once()
        except Pending:
            pass
        except Exception as exc:
            # Certificate maintenance retries independently. A transient node
            # failure must not turn a completed migration into a deploy lock.
            print("Nomad certificate maintenance deferred: " + str(exc), file=sys.stderr, flush=True)
        time.sleep(5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("install", "run"))
    args = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise LumaError("Nomad manager security supervisor requires root")
        if args.command == "install":
            install_supervisor()
            print("Nomad certificate maintenance installed")
        else:
            run()
        return 0
    except LumaError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
