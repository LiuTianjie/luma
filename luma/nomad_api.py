from __future__ import annotations

"""Nomad HTTP API client for the Luma control plane.

Control talks to the Nomad server over its HTTP API (default :4646). Job ID ==
service slug, so create/update/remove operations are idempotent and easy to
correlate with deployment records. Uses only the standard library.

Nomad keeps every job version, so revert_job() restores any prior version in one
call, and rendered jobs carry Update.AutoRevert so a failed deploy rolls back on
its own.
"""

import copy
import hashlib
import http.client
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Mapping

from .config import LumaConfig
from .errors import LumaError
from .nomad_security import admit_job, job_digest, nomad_token, prepare_job, read_private_json, security_root
from . import security_audit


# Application jobs allow a 30-minute cold-pull health window and a 40-minute
# progress deadline.  Control must remain attached beyond both or it can report
# a false timeout while Nomad is still converging a valid rollout.
NOMAD_ROLLOUT_TIMEOUT_SECONDS = 2700.0
NOMAD_ROLLOUT_POLL_INTERVAL_SECONDS = 1.0

# Specs are immutable at a JobModifyIndex; running state and allocations are
# deliberately never cached. Keep both the lifetime and memory cost bounded.
NOMAD_SUMMARY_READ_TIMEOUT_SECONDS = 5.0
NOMAD_SUMMARY_ENRICH_TIMEOUT_SECONDS = 10.0
NOMAD_JOB_SPEC_CACHE_TTL_SECONDS = 300.0
NOMAD_JOB_SPEC_CACHE_MAX_ENTRIES = 256
NOMAD_JOB_SPEC_CACHE_MAX_ENTRY_BYTES = 128 * 1024
_job_spec_cache: OrderedDict[tuple[str, str, str, str], tuple[tuple[str, int], float, Dict[str, Any]]] = OrderedDict()
_job_spec_cache_lock = threading.Lock()


class NomadRolloutError(LumaError):
    """A submitted rollout reached a terminal failure for this revision.

    This is distinct from transport and correlation failures: callers may
    safely stop retrying the same immutable deployment while still treating a
    Nomad API outage as transient.
    """


class NomadCancellationError(LumaError):
    """Cancellation could not be confirmed by Nomad; never report canceled."""


def _cancel_rollout(client: "NomadApi", *, job_id: str, target_modify_index: int, noop: bool) -> str:
    job = client.request("GET", f"/v1/job/{_q(job_id)}")
    if isinstance(job, dict) and job.get("ID") != job_id:
        raise LumaError("Nomad cancellation returned a different job")
    if not isinstance(job, dict) or _positive_index(job.get("JobModifyIndex")) != target_modify_index:
        return "submitted revision is no longer current"
    version = _nonnegative_int(job.get("Version"))
    if version is None:
        raise LumaError("Nomad cancellation cannot verify the submitted job version")
    deployment = _target_deployment(client, job_id=job_id, target_modify_index=target_modify_index, target_version=version)
    if deployment:
        deployment_id = str(deployment.get("ID") or "")
        if not deployment_id:
            raise LumaError("Nomad cancellation found a deployment without an ID")
        if deployment.get("Status") not in {"successful", "failed", "cancelled", "canceled"}:
            # Nomad stops placing this rollout and honors its AutoRevert policy.
            # An exact deployment ID cannot cancel a later job version.
            try:
                client.request("POST", f"/v1/deployment/fail/{_q(deployment_id)}", {"DeploymentID": deployment_id})
            except LumaError:
                current = client.request("GET", f"/v1/deployment/{_q(deployment_id)}")
                if not isinstance(current, dict) or current.get("Status") not in {"successful", "failed", "cancelled", "canceled"}:
                    raise
        return f"deployment {deployment_id} stopped"
    if not noop and not job.get("Stop"):
        # Cancellation can arrive before the scheduler creates a deployment.
        # CAS prevents stopping a newer revision submitted in the meantime.
        client.request("POST", "/v1/jobs", {
            "Job": {**job, "Stop": True},
            "EnforceIndex": True,
            "JobModifyIndex": target_modify_index,
        })
    return "no active deployment"


def nomad_addr(config: LumaConfig, state: Dict[str, Any]) -> str:
    """Resolve the Nomad HTTP endpoint.

    Control is colocated with the Nomad server on the manager, so the default
    targets the local agent. Overridable via state['nomadAddr'] or
    defaults.nomadAddr for non-colocated control planes.
    """
    addr = str(
        state.get("nomadAddr")
        or config.defaults.get("nomadAddr")
        or "http://127.0.0.1:4646"
    ).rstrip("/")
    return addr


def deploy_to_nomad(
    config: LumaConfig,
    job_json: str,
    state: Dict[str, Any],
    *,
    slug: str,
    rollout_timeout_seconds: float | None = None,
    cancel_requested: Callable[[], bool] | None = None,
) -> str:
    """Register a job and wait for this exact Nomad rollout to be healthy.

    job_json is the {"Job": {...}} document produced by render_nomad_job.
    Registering an existing job ID updates it in place — same idempotency the
    deploy path relies on.  Success is deliberately correlated through the
    registration's JobModifyIndex, evaluation, deployment, JobVersion, and
    allocations.  A still-running allocation from the previous job version can
    therefore never make a new rollout look healthy.

    Nomad may return either an empty EvalID or a no-op evaluation with
    JobModifyIndex 0 for an unchanged registration.  Nomad 2.1.x also returns
    existingJob.ModifyIndex as JobRegisterResponse.JobModifyIndex on an
    unchanged registration, which can be higher than Job.JobModifyIndex after
    status/stability updates.  Both paths still verify the live job's exact
    JobModifyIndex, spec identity, and allocations for its exact current
    JobVersion before returning success.
    """
    client = NomadApi(nomad_addr(config, state), token=_token(state))
    try:
        parsed = json.loads(job_json)
    except json.JSONDecodeError as exc:
        raise LumaError(f"invalid Nomad job JSON for {slug}: {exc}") from exc
    job = parsed.get("Job") if isinstance(parsed, dict) else None
    if not isinstance(job, dict):
        raise LumaError(f"rendered Nomad job for {slug} missing top-level Job object")
    job_id = str(job.get("ID") or slug).strip()
    if not job_id:
        raise LumaError(f"rendered Nomad job for {slug} missing Job.ID")

    _ensure_memory_oversubscription(client, job, slug=slug)

    timeout_seconds = _rollout_timeout_seconds(
        config,
        rollout_timeout_seconds,
    )
    deadline = time.monotonic() + timeout_seconds
    if cancel_requested and cancel_requested():
        raise NomadRolloutError(f"Nomad rollout canceled for {slug} before registration")
    resp = client.request("POST", "/v1/jobs", {"Job": job})
    if not isinstance(resp, dict):
        raise LumaError(
            f"Nomad registration response for {slug} is invalid; rollout cannot be verified"
        )
    eval_id = resp.get("EvalID") if isinstance(resp, dict) else None
    eval_id = str(eval_id or "").strip()
    target_modify_index = _positive_index(resp.get("JobModifyIndex"))
    if target_modify_index is None:
        raise LumaError(
            f"Nomad registration response for {slug} missing JobModifyIndex; "
            "rollout cannot be correlated safely"
        )

    effective_modify_index = target_modify_index
    noop_registration = not bool(eval_id)

    def check_cancel() -> None:
        if cancel_requested and cancel_requested():
            try:
                detail = _cancel_rollout(
                    client,
                    job_id=job_id,
                    target_modify_index=effective_modify_index,
                    noop=noop_registration,
                )
            except LumaError as exc:
                raise NomadCancellationError(f"Could not confirm Nomad cancellation for {slug}: {exc}") from exc
            raise NomadRolloutError(f"Nomad rollout canceled for {slug}: {detail}")

    deployment_id = ""
    evaluation: Dict[str, Any] | None = None
    if eval_id:
        evaluation = _wait_for_evaluation(
            client,
            job_id=job_id,
            slug=slug,
            eval_id=eval_id,
            target_modify_index=effective_modify_index,
            deadline=deadline,
            timeout_seconds=timeout_seconds,
            check_cancel=check_cancel,
        )
        deployment_id = str(evaluation.get("DeploymentID") or "").strip()

    eval_modify_index = (
        _positive_index(evaluation.get("JobModifyIndex"))
        if isinstance(evaluation, dict)
        else None
    )
    target_job = _read_target_job(
        client,
        job_id=job_id,
        slug=slug,
        target_modify_index=effective_modify_index,
        submitted_job=job if eval_modify_index is None else None,
    )
    resolved_modify_index = _positive_index(target_job.get("JobModifyIndex"))
    if resolved_modify_index is not None and resolved_modify_index != effective_modify_index:
        effective_modify_index = resolved_modify_index
        noop_registration = True
    target_version = _nonnegative_int(target_job.get("Version"))
    if target_version is None:
        raise LumaError(
            f"Nomad job {slug} is missing Version for JobModifyIndex {effective_modify_index}"
        )
    expected_groups = _desired_group_counts_from_job(target_job, slug=slug)

    deployment: Dict[str, Any] | None = None
    if deployment_id:
        deployment = _wait_for_deployment(
            client,
            job_id=job_id,
            slug=slug,
            deployment_id=deployment_id,
            target_modify_index=effective_modify_index,
            target_version=target_version,
            deadline=deadline,
            timeout_seconds=timeout_seconds,
            check_cancel=check_cancel,
        )
    else:
        # Empty EvalID or an unchanged no-op registration did not create a new
        # deployment, but a matching deployment may still be converging from an
        # earlier identical registration; monitor it rather than trusting old
        # allocations.
        matching = _target_deployment(
            client,
            job_id=job_id,
            target_modify_index=effective_modify_index,
            target_version=target_version,
        )
        if matching is not None:
            deployment_id = str(matching.get("ID") or "").strip()
            matching_status = str(matching.get("Status") or "").strip().lower()
            if deployment_id and matching_status not in {
                "successful",
                "failed",
                "cancelled",
                "canceled",
            }:
                deployment = _wait_for_deployment(
                    client,
                    job_id=job_id,
                    slug=slug,
                    deployment_id=deployment_id,
                    target_modify_index=effective_modify_index,
                    target_version=target_version,
                    deadline=deadline,
                    timeout_seconds=timeout_seconds,
                    initial=matching,
                    check_cancel=check_cancel,
                )
            elif matching_status != "successful":
                # A no-op registration did not create this historical terminal
                # deployment. Its exact current-version allocations are the
                # source of truth; a later reschedule may already have healed
                # them without creating a new deployment record.
                deployment_id = ""
            else:
                # Successful history proves nothing beyond what the allocation
                # barrier below verifies and is not a deployment created by
                # this no-op submission.
                deployment_id = ""

    if deployment is not None:
        deployment_groups = _desired_group_counts_from_deployment(deployment)
        if deployment_groups and deployment_groups != expected_groups:
            raise LumaError(
                f"Nomad rollout correlation failed for {slug}: deployment {deployment_id} "
                f"desired groups {deployment_groups} do not match job v{target_version} "
                f"groups {expected_groups}"
            )

    healthy_allocations = _wait_for_healthy_allocations(
        client,
        job_id=job_id,
        slug=slug,
        target_modify_index=effective_modify_index,
        target_version=target_version,
        expected_groups=expected_groups,
        deadline=deadline,
        timeout_seconds=timeout_seconds,
        check_cancel=check_cancel,
    )

    from .secret_storage import enabled as encrypted_storage
    if encrypted_storage():
        from .nomad_secrets import prune_job_variables
        prune_job_variables(client, target_job)

    if noop_registration:
        parts = [f"no-op, v{target_version}", f"{healthy_allocations} allocations"]
        if eval_id:
            parts.append(f"eval {eval_id}")
        if deployment_id:
            parts.append(f"deployment {deployment_id}")
        return f"Nomad job {slug} already healthy ({', '.join(parts)})"
    suffix = f", deployment {deployment_id}" if deployment_id else ""
    return (
        f"Nomad job {slug} rollout healthy "
        f"(v{target_version}, {healthy_allocations} allocations, eval {eval_id}{suffix})"
    )


def _ensure_memory_oversubscription(
    client: "NomadApi",
    job: Mapping[str, Any],
    *,
    slug: str,
) -> None:
    """Enable the scheduler feature required for Nomad ``memory_max``.

    Compose exposes reservations and limits as separate values. Nomad silently
    treats the reservation as the Docker hard limit when cluster memory
    oversubscription is disabled, so a rendered 512 MiB reservation plus 2 GiB
    limit otherwise becomes a real 512 MiB container. Keep deployments that do
    not use ``MemoryMaxMB`` untouched and make the cluster capability explicit
    before registering jobs that do.
    """
    if not _job_uses_memory_max(job):
        return

    raw = client.request("GET", "/v1/operator/scheduler/configuration")
    scheduler = raw.get("SchedulerConfig") if isinstance(raw, dict) else None
    if not isinstance(scheduler, dict):
        raise LumaError(
            f"Nomad scheduler configuration for {slug} is invalid; "
            "cannot safely apply memory limits"
        )
    if scheduler.get("MemoryOversubscriptionEnabled") is True:
        return

    if read_private_json(security_root() / "cluster.json", optional=True).get("aclRequired"):
        raise LumaError("Nomad memory oversubscription must be configured by the host administrator with luma security activate-acl; Control has operator:read only")

    updated = dict(scheduler)
    updated["MemoryOversubscriptionEnabled"] = True
    response = client.request(
        "PUT",
        "/v1/operator/scheduler/configuration",
        updated,
    )
    if isinstance(response, dict) and response.get("Updated") is True:
        return

    current = client.request("GET", "/v1/operator/scheduler/configuration")
    current_scheduler = (
        current.get("SchedulerConfig") if isinstance(current, dict) else None
    )
    if (
        not isinstance(current_scheduler, dict)
        or current_scheduler.get("MemoryOversubscriptionEnabled") is not True
    ):
        raise LumaError(
            f"Nomad did not enable memory oversubscription for {slug}; "
            "refusing to deploy misleading reservation/limit values"
        )


def _job_uses_memory_max(job: Mapping[str, Any]) -> bool:
    for group in job.get("TaskGroups") or []:
        if not isinstance(group, Mapping):
            continue
        for task in group.get("Tasks") or []:
            if not isinstance(task, Mapping):
                continue
            resources = task.get("Resources")
            if not isinstance(resources, Mapping):
                continue
            value = resources.get("MemoryMaxMB")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                return True
    return False


def _rollout_timeout_seconds(
    config: LumaConfig,
    override: float | None,
) -> float:
    raw: Any = override
    if raw is None:
        raw = config.defaults.get(
            "nomadRolloutTimeoutSeconds",
            NOMAD_ROLLOUT_TIMEOUT_SECONDS,
        )
    try:
        timeout = float(raw)
    except (TypeError, ValueError):
        raise LumaError("defaults.nomadRolloutTimeoutSeconds must be a positive number") from None
    if not 0 < timeout <= 3600:
        raise LumaError(
            "defaults.nomadRolloutTimeoutSeconds must be greater than 0 and at most 3600 seconds"
        )
    return timeout


def _positive_index(value: Any) -> int | None:
    parsed = _nonnegative_int(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _nonnegative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _deadline_expired(deadline: float) -> bool:
    return time.monotonic() >= deadline


def _poll(deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return
    time.sleep(min(NOMAD_ROLLOUT_POLL_INTERVAL_SECONDS, remaining))


def _rollout_timeout(
    slug: str,
    timeout_seconds: float,
    waiting_for: str,
    last_status: str,
) -> NomadRolloutError:
    detail = f"; last status: {last_status}" if last_status else ""
    return NomadRolloutError(
        f"Nomad rollout timed out for {slug} after {timeout_seconds:g}s "
        f"while waiting for {waiting_for}{detail}"
    )


def _wait_for_evaluation(
    client: "NomadApi",
    *,
    job_id: str,
    slug: str,
    eval_id: str,
    target_modify_index: int,
    deadline: float,
    timeout_seconds: float,
    check_cancel: Callable[[], None] | None = None,
) -> Dict[str, Any]:
    current_eval_id = eval_id
    last_status = ""
    visited: set[str] = set()
    while True:
        if check_cancel:
            check_cancel()
        if _deadline_expired(deadline):
            raise _rollout_timeout(
                slug,
                timeout_seconds,
                f"evaluation {current_eval_id}",
                last_status,
            )
        if current_eval_id in visited:
            raise LumaError(
                f"Nomad rollout correlation failed for {slug}: evaluation chain loops at "
                f"{current_eval_id}"
            )
        visited.add(current_eval_id)
        evaluation = client.request(
            "GET",
            f"/v1/evaluation/{_q(current_eval_id)}",
        )
        if not isinstance(evaluation, dict):
            raise LumaError(
                f"Nomad returned no evaluation {current_eval_id} for {slug}"
            )
        # Nomad sets JobModifyIndex=0 (or omits it) on evaluations that do not
        # mutate the job spec — including unchanged/no-op re-registrations and
        # follow-up evaluations.  Still enforce JobID and reject any mismatched
        # positive JobModifyIndex here; _read_target_job, _wait_for_deployment,
        # and _wait_for_healthy_allocations enforce the exact target_modify_index
        # and JobVersion correlation.
        _require_rollout_identity(
            evaluation,
            kind="evaluation",
            object_id=current_eval_id,
            job_id=job_id,
            slug=slug,
            target_modify_index=target_modify_index,
            require_modify_index=False,
        )
        status = str(evaluation.get("Status") or "").strip().lower()
        last_status = status or "unknown"
        if status in {"failed", "cancelled", "canceled"}:
            raise _rollout_terminal_error(
                slug,
                kind="evaluation",
                object_id=current_eval_id,
                status=status,
                description=_evaluation_description(evaluation),
            )
        blocked_eval = str(evaluation.get("BlockedEval") or "").strip()
        if status == "blocked" or blocked_eval:
            blocked_id = blocked_eval or current_eval_id
            raise _rollout_terminal_error(
                slug,
                kind="evaluation",
                object_id=blocked_id,
                status="blocked",
                description=_evaluation_description(evaluation),
            )
        if status == "complete":
            next_eval = str(evaluation.get("NextEval") or "").strip()
            if evaluation.get("DeploymentID") or not next_eval:
                if evaluation.get("FailedTGAllocs") and not evaluation.get("DeploymentID"):
                    raise _rollout_terminal_error(
                        slug,
                        kind="evaluation",
                        object_id=current_eval_id,
                        status="blocked",
                        description=_evaluation_description(evaluation),
                    )
                return evaluation
            current_eval_id = next_eval
            # The next evaluation may not have committed by the time its ID is
            # visible on the current one.
            _poll(deadline)
            continue
        # Pending evaluations retain the same ID.  It must be removed from the
        # cycle guard before the next poll.
        visited.remove(current_eval_id)
        _poll(deadline)


def _require_rollout_identity(
    record: Mapping[str, Any],
    *,
    kind: str,
    object_id: str,
    job_id: str,
    slug: str,
    target_modify_index: int,
    require_modify_index: bool = True,
) -> None:
    record_job_id = str(record.get("JobID") or "").strip()
    if not record_job_id:
        raise LumaError(
            f"Nomad rollout correlation failed for {slug}: {kind} {object_id} "
            "is missing JobID"
        )
    if record_job_id != job_id:
        raise LumaError(
            f"Nomad rollout correlation failed for {slug}: {kind} {object_id} "
            f"belongs to job {record_job_id}, not {job_id}"
        )
    record_index = _positive_index(record.get("JobModifyIndex"))
    if record_index is None:
        if require_modify_index:
            raise LumaError(
                f"Nomad rollout correlation failed for {slug}: {kind} {object_id} "
                "is missing JobModifyIndex"
            )
        return
    if record_index != target_modify_index:
        raise LumaError(
            f"Nomad rollout correlation failed for {slug}: {kind} {object_id} "
            f"has JobModifyIndex {record_index}, expected {target_modify_index}"
        )


def _evaluation_description(evaluation: Mapping[str, Any]) -> str:
    parts: List[str] = []
    description = str(evaluation.get("StatusDescription") or "").strip()
    if description:
        parts.append(description)
    failures = evaluation.get("FailedTGAllocs")
    if isinstance(failures, dict) and failures:
        groups = ", ".join(sorted(str(group) for group in failures))
        parts.append(f"placement failures in task groups: {groups}")
        for group, metrics in sorted(failures.items(), key=lambda item: str(item[0])):
            if not isinstance(metrics, dict):
                continue
            details: List[str] = []
            for field, label in (("NodesEvaluated", "nodes evaluated"),
                                 ("NodesFiltered", "nodes filtered"),
                                 ("NodesExhausted", "nodes exhausted")):
                count = metrics.get(field)
                if isinstance(count, int) and not isinstance(count, bool):
                    details.append(f"{label}={count}")
            for field, label in (("DimensionExhausted", "insufficient"),
                                 ("ConstraintFiltered", "constraint")):
                values = metrics.get(field)
                if isinstance(values, dict):
                    for key, count in sorted(values.items(), key=lambda item: str(item[0])):
                        details.append(f"{label} {key} ({count} node(s))")
            resources = metrics.get("ResourcesExhausted")
            if isinstance(resources, dict):
                for task, resource in sorted(resources.items(), key=lambda item: str(item[0])):
                    if not isinstance(resource, dict):
                        continue
                    requested = []
                    for field, unit in (("MemoryMB", "MiB memory"), ("CPU", "MHz CPU"),
                                        ("Cores", "CPU cores"), ("DiskMB", "MiB disk")):
                        value = resource.get(field)
                        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                            requested.append(f"{value} {unit}")
                    if requested:
                        details.append(f"task {task} requested " + ", ".join(requested))
            if metrics.get("QuotaExhausted"):
                details.append(f"quota exhausted: {metrics['QuotaExhausted']}")
            if details:
                parts.append(f"group {group}: " + ", ".join(details))
        parts.append("check task resource requests and node constraints; "
                     "free capacity, resize the node, or select a suitable node before retrying")
    return "; ".join(parts)


def _rollout_terminal_error(
    slug: str,
    *,
    kind: str,
    object_id: str,
    status: str,
    description: str,
) -> NomadRolloutError:
    detail = f": {description}" if description else ""
    return NomadRolloutError(
        f"Nomad rollout {status} for {slug}: {kind} {object_id}{detail}"
    )


def _normalized_task_spec(task: Mapping[str, Any]) -> Dict[str, Any]:
    config = task.get("Config") if isinstance(task.get("Config"), Mapping) else {}
    env = task.get("Env") if isinstance(task.get("Env"), Mapping) else {}
    meta = task.get("Meta") if isinstance(task.get("Meta"), Mapping) else {}
    return {
        "driver": str(task.get("Driver") or ""),
        "config": {
            key: config.get(key) or None
            for key in ("image", "command", "args", "entrypoint", "work_dir")
        },
        "env": {str(k): str(v) for k, v in env.items()},
        "meta": {str(k): str(v) for k, v in meta.items()},
    }


def _live_job_matches_submitted_spec(
    live_job: Mapping[str, Any],
    submitted_job: Mapping[str, Any],
) -> bool:
    if bool(live_job.get("Stop")) != bool(submitted_job.get("Stop")):
        return False
    submitted_meta = submitted_job.get("Meta") if isinstance(submitted_job.get("Meta"), Mapping) else {}
    live_meta = live_job.get("Meta") if isinstance(live_job.get("Meta"), Mapping) else {}
    if {str(k): str(v) for k, v in submitted_meta.items()} != {str(k): str(v) for k, v in live_meta.items()}:
        return False
    submitted_groups = submitted_job.get("TaskGroups")
    live_groups = live_job.get("TaskGroups")
    if not isinstance(submitted_groups, list) or not isinstance(live_groups, list):
        return False

    def group_map(groups: List[Any]) -> Dict[str, Dict[str, Any]] | None:
        result: Dict[str, Dict[str, Any]] = {}
        for group in groups:
            if not isinstance(group, Mapping):
                return None
            name = str(group.get("Name") or "").strip()
            raw_count = group.get("Count")
            count = _nonnegative_int(1 if raw_count is None else raw_count)
            if not name or count is None or name in result:
                return None
            tasks: Dict[str, Dict[str, Any]] = {}
            for task in group.get("Tasks") or []:
                if not isinstance(task, Mapping):
                    return None
                task_name = str(task.get("Name") or "").strip()
                if not task_name or task_name in tasks:
                    return None
                tasks[task_name] = _normalized_task_spec(task)
            result[name] = {"count": count, "tasks": tasks}
        return result

    submitted_map = group_map(submitted_groups)
    live_map = group_map(live_groups)
    return bool(submitted_map) and submitted_map == live_map


def _is_unchanged_registration_job(
    live_job: Mapping[str, Any],
    *,
    submitted_job: Mapping[str, Any],
    target_modify_index: int,
) -> bool:
    # Nomad 2.1.x returns existingJob.ModifyIndex as JobRegisterResponse.JobModifyIndex
    # when !specChanged.  ModifyIndex advances on status/stability updates while
    # Job.JobModifyIndex stays at the last spec change, so GET /v1/job/{id} reports
    # JobModifyIndex < target_modify_index <= ModifyIndex.  A real spec change at
    # target_modify_index would have JobModifyIndex >= target_modify_index for every
    # snapshot with ModifyIndex >= target_modify_index, and a superseded rollout has
    # JobModifyIndex > target_modify_index.
    actual_index = _positive_index(live_job.get("JobModifyIndex"))
    modify_index = _positive_index(live_job.get("ModifyIndex"))
    if actual_index is None or modify_index is None:
        return False
    if not (actual_index < target_modify_index <= modify_index):
        return False
    return _live_job_matches_submitted_spec(live_job, submitted_job)


def _read_target_job(
    client: "NomadApi",
    *,
    job_id: str,
    slug: str,
    target_modify_index: int,
    submitted_job: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    job = client.request("GET", f"/v1/job/{_q(job_id)}")
    if not isinstance(job, dict):
        raise LumaError(f"Nomad returned no job for {slug} after registration")
    actual_job_id = str(job.get("ID") or "").strip()
    if actual_job_id and actual_job_id != job_id:
        raise LumaError(
            f"Nomad rollout correlation failed for {slug}: expected job {job_id}, "
            f"got {actual_job_id}"
        )
    actual_index = _positive_index(job.get("JobModifyIndex"))
    if actual_index != target_modify_index:
        if (
            submitted_job is not None
            and _is_unchanged_registration_job(
                job,
                submitted_job=submitted_job,
                target_modify_index=target_modify_index,
            )
        ):
            return job
        rendered = str(actual_index) if actual_index is not None else "missing"
        raise LumaError(
            f"Nomad rollout superseded for {slug}: current JobModifyIndex {rendered}, "
            f"submitted {target_modify_index}"
        )
    return job


def _desired_group_counts_from_job(
    job: Mapping[str, Any],
    *,
    slug: str,
) -> Dict[str, int]:
    groups = job.get("TaskGroups")
    if not isinstance(groups, list) or not groups:
        raise LumaError(f"Nomad job {slug} has no task groups to verify")
    result: Dict[str, int] = {}
    for raw_group in groups:
        if not isinstance(raw_group, dict):
            continue
        name = str(raw_group.get("Name") or "").strip()
        count = _nonnegative_int(raw_group.get("Count", 1))
        if not name or count is None:
            raise LumaError(f"Nomad job {slug} has an invalid task group")
        result[name] = count
    if not result:
        raise LumaError(f"Nomad job {slug} has no task groups to verify")
    return result


def _desired_group_counts_from_deployment(
    deployment: Mapping[str, Any],
) -> Dict[str, int]:
    groups = deployment.get("TaskGroups")
    if not isinstance(groups, dict):
        return {}
    result: Dict[str, int] = {}
    for name, raw_group in groups.items():
        if not isinstance(raw_group, dict):
            continue
        count = _nonnegative_int(raw_group.get("DesiredTotal"))
        if count is not None:
            result[str(name)] = count
    return result


def _target_deployment(
    client: "NomadApi",
    *,
    job_id: str,
    target_modify_index: int,
    target_version: int,
) -> Dict[str, Any] | None:
    deployments = client.request(
        "GET",
        f"/v1/job/{_q(job_id)}/deployments",
    )
    if not isinstance(deployments, list):
        return None
    matches: List[Dict[str, Any]] = []
    for deployment in deployments:
        if not isinstance(deployment, dict):
            continue
        if str(deployment.get("JobID") or job_id) != job_id:
            continue
        if _positive_index(deployment.get("JobModifyIndex")) != target_modify_index:
            continue
        if _nonnegative_int(deployment.get("JobVersion")) != target_version:
            continue
        matches.append(deployment)
    if not matches:
        return None
    return max(
        matches,
        key=lambda item: _nonnegative_int(item.get("CreateIndex")) or 0,
    )


def _deployment_has_unhealthy_allocs(deployment: Mapping[str, Any]) -> bool:
    groups = deployment.get("TaskGroups")
    if not isinstance(groups, Mapping):
        return False
    return any(
        isinstance(raw_group, Mapping)
        and (_nonnegative_int(raw_group.get("UnhealthyAllocs")) or 0) > 0
        for raw_group in groups.values()
    )


def _unrecoverable_task_failure(allocation: Mapping[str, Any]) -> str:
    task_states = allocation.get("TaskStates")
    if not isinstance(task_states, Mapping):
        return ""
    priority_types = {
        "Driver Failure",
        "Setup Failure",
        "Task hook failed",
        "Template",
        "Vault",
        "Terminated",
    }
    alloc_prefix = str(allocation.get("ID") or "")[:8]
    for task_name, task in task_states.items():
        if not isinstance(task, Mapping) or task.get("Failed") is not True:
            continue
        events = [e for e in (task.get("Events") or []) if isinstance(e, Mapping)]
        terminal_events = [
            e
            for e in events
            if str(e.get("Type") or "").strip().lower() == "not restarting"
            or e.get("FailsTask") is True
        ]
        if not terminal_events:
            continue
        detail = ""
        for event in reversed(events):
            if str(event.get("Type") or "").strip() in priority_types:
                for key in ("DisplayMessage", "DriverMessage", "SetupError", "Message"):
                    val = str(event.get(key) or "").strip()
                    if val:
                        detail = val
                        break
            if detail:
                break
        if not detail:
            for event in reversed(terminal_events):
                for key in ("DisplayMessage", "Message"):
                    val = str(event.get(key) or "").strip()
                    if val:
                        detail = val
                        break
                if detail:
                    break
        if not detail:
            detail = "unrecoverable task failure"
        return f"allocation {alloc_prefix} task {task_name} failed unrecoverably: {detail}"
    return ""


def _unrecoverable_deployment_failure(
    client: "NomadApi",
    *,
    job_id: str,
    deployment_id: str,
    target_version: int,
    deployment: Mapping[str, Any],
) -> str:
    try:
        allocations = client.request("GET", f"/v1/job/{_q(job_id)}/allocations")
    except LumaError:
        return ""
    if not isinstance(allocations, list):
        return ""
    groups = deployment.get("TaskGroups")
    if not isinstance(groups, Mapping):
        return ""
    for group_name, raw_group in groups.items():
        if not isinstance(raw_group, Mapping) or (_nonnegative_int(raw_group.get("UnhealthyAllocs")) or 0) <= 0:
            continue
        group_allocs = [
            a
            for a in allocations
            if isinstance(a, Mapping)
            and _nonnegative_int(a.get("JobVersion")) == target_version
            and str(a.get("TaskGroup") or "") == str(group_name)
            and (not a.get("DeploymentID") or str(a.get("DeploymentID")) == deployment_id)
        ]
        if not group_allocs:
            continue
        if any(
            str(a.get("DesiredStatus") or "run").strip().lower() in {"run", "running"}
            and str(a.get("ClientStatus") or "").strip().lower() in {"pending", "running"}
            for a in group_allocs
        ):
            continue
        if any(str(a.get("NextAllocation") or "").strip() for a in group_allocs):
            continue
        if all(
            str(a.get("ClientStatus") or "").strip().lower() in {"failed", "dead"}
            for a in group_allocs
        ):
            for alloc in group_allocs:
                reason = _unrecoverable_task_failure(alloc)
                if reason:
                    return reason
    return ""


def _wait_for_deployment(
    client: "NomadApi",
    *,
    job_id: str,
    slug: str,
    deployment_id: str,
    target_modify_index: int,
    target_version: int,
    deadline: float,
    timeout_seconds: float,
    initial: Mapping[str, Any] | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> Dict[str, Any]:
    last_status = ""
    current: Mapping[str, Any] | None = initial
    while True:
        if check_cancel:
            check_cancel()
        if _deadline_expired(deadline):
            raise _rollout_timeout(
                slug,
                timeout_seconds,
                f"deployment {deployment_id}",
                last_status,
            )
        if current is None:
            current = client.request(
                "GET",
                f"/v1/deployment/{_q(deployment_id)}",
            )
        if not isinstance(current, dict):
            raise LumaError(
                f"Nomad returned no deployment {deployment_id} for {slug}"
            )
        _require_rollout_identity(
            current,
            kind="deployment",
            object_id=deployment_id,
            job_id=job_id,
            slug=slug,
            target_modify_index=target_modify_index,
        )
        deployment_version = _nonnegative_int(current.get("JobVersion"))
        if deployment_version != target_version:
            rendered = str(deployment_version) if deployment_version is not None else "missing"
            raise LumaError(
                f"Nomad rollout correlation failed for {slug}: deployment {deployment_id} "
                f"has JobVersion {rendered}, expected {target_version}"
            )
        status = str(current.get("Status") or "").strip().lower()
        last_status = status or "unknown"
        if status == "successful":
            return dict(current)
        if status in {"failed", "cancelled", "canceled", "blocked", "paused"}:
            raise _rollout_terminal_error(
                slug,
                kind="deployment",
                object_id=deployment_id,
                status=status,
                description=str(current.get("StatusDescription") or "").strip(),
            )
        if status == "running" and _deployment_has_unhealthy_allocs(current):
            failure = _unrecoverable_deployment_failure(
                client,
                job_id=job_id,
                deployment_id=deployment_id,
                target_version=target_version,
                deployment=current,
            )
            if failure:
                try:
                    client.request(
                        "POST",
                        f"/v1/deployment/fail/{_q(deployment_id)}",
                        {"DeploymentID": deployment_id},
                    )
                except LumaError:
                    pass
                raise _rollout_terminal_error(
                    slug,
                    kind="deployment",
                    object_id=deployment_id,
                    status="failed",
                    description=failure,
                )
        current = None
        _poll(deadline)


def _allocation_is_healthy(
    allocation: Mapping[str, Any], *, task_lifecycles: Mapping[str, Any] | None = None,
    require_deployment_health: bool = True,
) -> bool:
    if str(allocation.get("DesiredStatus") or "run").strip().lower() not in {
        "run",
        "running",
    }:
        return False
    if str(allocation.get("ClientStatus") or "").strip().lower() != "running":
        return False
    task_states = allocation.get("TaskStates")

    def task_ready(name: str, task: Any) -> bool:
        if not isinstance(task, dict) or task.get("Failed") is True:
            return False
        lifecycle = (task_lifecycles or {}).get(name) or {}
        state = str(task.get("State") or "").strip().lower()
        if lifecycle.get("Hook") == "poststop":
            return state == "pending"
        if lifecycle.get("Hook") in {"prestart", "poststart"} and not lifecycle.get("Sidecar"):
            return state == "dead"
        return state == "running"

    tasks_are_running = isinstance(task_states, dict) and bool(task_states) and all(
        task_ready(name, task) for name, task in task_states.items()
    )
    if isinstance(task_states, dict) and task_states and not tasks_are_running:
        return False
    deployment_status = allocation.get("DeploymentStatus")
    if require_deployment_health and isinstance(deployment_status, dict) and "Healthy" in deployment_status:
        return deployment_status.get("Healthy") is True
    return tasks_are_running


def _allocation_health(
    allocations: List[Any],
    *,
    target_version: int,
    expected_groups: Mapping[str, int],
    task_lifecycles: Mapping[str, Any] | None = None,
    require_deployment_health: bool = True,
) -> tuple[bool, int, str]:
    active_by_group: Dict[str, List[Mapping[str, Any]]] = {
        name: [] for name in expected_groups
    }
    for allocation in allocations:
        if not isinstance(allocation, dict):
            continue
        if _nonnegative_int(allocation.get("JobVersion")) != target_version:
            continue
        if str(allocation.get("DesiredStatus") or "run").strip().lower() not in {
            "run",
            "running",
        }:
            continue
        # Failed/complete allocations may retain DesiredStatus=run until Nomad
        # garbage-collects them, including after a successful reschedule.  They
        # are history, not an extra active replica; the live replacement still
        # has to satisfy the exact desired count below.
        if str(allocation.get("ClientStatus") or "").strip().lower() in {
            "complete",
            "dead",
            "failed",
            "lost",
        }:
            continue
        group = str(allocation.get("TaskGroup") or "").strip()
        if group in active_by_group:
            active_by_group[group].append(allocation)

    ready = True
    healthy_total = 0
    parts: List[str] = []
    for group, desired in expected_groups.items():
        active = active_by_group.get(group, [])
        healthy = [
            allocation for allocation in active
            if _allocation_is_healthy(allocation, task_lifecycles=(task_lifecycles or {}).get(group),
                                      require_deployment_health=require_deployment_health)
        ]
        healthy_total += len(healthy)
        if len(active) != desired or len(healthy) != desired:
            ready = False
        states = sorted(
            {
                str(allocation.get("ClientStatus") or "unknown").strip().lower()
                for allocation in active
            }
        )
        parts.append(
            f"{group}: desired={desired}, active={len(active)}, healthy={len(healthy)}, "
            f"states={','.join(states) or 'none'}"
        )
    return ready, healthy_total, "; ".join(parts)


def _wait_for_healthy_allocations(
    client: "NomadApi",
    *,
    job_id: str,
    slug: str,
    target_modify_index: int,
    target_version: int,
    expected_groups: Mapping[str, int],
    deadline: float,
    timeout_seconds: float,
    check_cancel: Callable[[], None] | None = None,
) -> int:
    last_status = ""
    while True:
        if check_cancel:
            check_cancel()
        if _deadline_expired(deadline):
            raise _rollout_timeout(
                slug,
                timeout_seconds,
                f"healthy allocations for job v{target_version}",
                last_status,
            )
        target_job = _read_target_job(
            client,
            job_id=job_id,
            slug=slug,
            target_modify_index=target_modify_index,
        )
        allocations = client.request(
            "GET",
            f"/v1/job/{_q(job_id)}/allocations",
        )
        if not isinstance(allocations, list):
            allocations = []
        ready, healthy_total, last_status = _allocation_health(
            allocations,
            target_version=target_version,
            expected_groups=expected_groups,
            task_lifecycles={
                group["Name"]: {task["Name"]: task["Lifecycle"] for task in group.get("Tasks") or [] if task.get("Lifecycle")}
                for group in target_job.get("TaskGroups") or []
            },
        )
        if ready:
            return healthy_total
        _poll(deadline)


def remove_from_nomad(config: LumaConfig, state: Dict[str, Any], *, slug: str) -> str:
    client = NomadApi(nomad_addr(config, state), token=_token(state))
    started = time.time_ns()
    client.request("DELETE", f"/v1/job/{_q(slug)}?purge=true")
    from .secret_storage import enabled as encrypted_storage
    if encrypted_storage():
        from .nomad_secrets import remove_job_variables
        remove_job_variables(client, slug, before=started)
    return f"Nomad job removed: {slug}"


def nomad_job_status(config: LumaConfig, state: Dict[str, Any], *, slug: str) -> Dict[str, Any]:
    client = NomadApi(nomad_addr(config, state), token=_token(state))
    job = client.request("GET", f"/v1/job/{_q(slug)}")
    if not isinstance(job, dict):
        raise LumaError(f"Nomad returned no job for {slug}")
    return job


def job_versions(config: LumaConfig, state: Dict[str, Any], *, slug: str) -> List[Dict[str, Any]]:
    """Return the version history of a job (newest first), for `luma app versions`."""
    client = NomadApi(nomad_addr(config, state), token=_token(state))
    resp = client.request("GET", f"/v1/job/{_q(slug)}/versions")
    versions = resp.get("Versions") if isinstance(resp, dict) else None
    if not isinstance(versions, list):
        raise LumaError(f"Nomad returned no versions for {slug}")
    out: List[Dict[str, Any]] = []
    for v in versions:
        if not isinstance(v, dict):
            continue
        out.append(
            {
                "version": v.get("Version"),
                "stable": v.get("Stable"),
                "submitTime": v.get("SubmitTime"),
                "image": _first_image(v),
            }
        )
    return out


def nomad_status_summary(config: LumaConfig, state: Dict[str, Any]) -> Dict[str, Any]:
    """Cluster + node summary from Nomad for status/dashboard consumers.

    Uses the node list stub only. Per-node GETs used to run in series for Meta
    (region / luma_node_name); the dashboard merges those from Control's
    registered-node records by hostname instead.
    """
    client = _summary_client(config, state)
    try:
        leader = client.request("GET", "/v1/status/leader")
        nodes = client.request("GET", "/v1/nodes")
    except LumaError as exc:
        return {"available": False, "error": str(exc), "leader": "", "nodes": []}
    if not isinstance(nodes, list):
        return {"available": False, "error": "Nomad returned invalid node list", "leader": "", "nodes": []}
    leader_addr = str(leader or "")
    items: List[Dict[str, Any]] = []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        node_addr = str(n.get("Address") or "")
        hostname = str(n.get("Name") or "")
        items.append({
            "name": hostname,
            "lumaNode": "",
            "hostname": hostname,
            "id": str(n.get("ID") or ""),
            "region": "",
            # `state` is kept as a display alias; `status` is the canonical key.
            "state": str(n.get("Status") or ""),
            "status": str(n.get("Status") or ""),
            "role": "client",
            "availability": str(n.get("SchedulingEligibility") or ""),
            "drain": bool(n.get("Drain")),
            "address": node_addr,
            "leader": bool(leader_addr and node_addr and node_addr in leader_addr),
        })
    items.sort(key=lambda i: i.get("name") or i.get("hostname") or "")
    return {"available": True, "leader": leader_addr, "nodes": items}


def _summary_client(config: LumaConfig, state: Dict[str, Any]) -> "NomadApi":
    client = NomadApi(nomad_addr(config, state), token=_token(state))
    client.READ_TIMEOUT = NOMAD_SUMMARY_READ_TIMEOUT_SECONDS
    return client


def _service_jobs(client: "NomadApi", job_ids: set[str] | None = None) -> List[Dict[str, Any]]:
    path = "/v1/jobs?meta=true"
    if job_ids is not None:
        if not job_ids:
            return []
        if len(job_ids) == 1:
            path += "&prefix=" + _q(next(iter(job_ids)))
    try:
        jobs = client.request("GET", path)
    except LumaError:
        return []
    if not isinstance(jobs, list):
        return []
    service_jobs = [
        job for job in jobs
        if isinstance(job, dict)
        and str(job.get("Type") or "") in {"service", ""}
        and str(job.get("ID") or job.get("Name") or "")
        and (job_ids is None or str(job.get("ID") or job.get("Name") or "") in job_ids)
    ]
    context = _job_cache_context(client)
    if context:
        present = {(str(job.get("Namespace") or "default"), str(job.get("ID") or job.get("Name") or "")) for job in service_jobs}
        with _job_spec_cache_lock:
            for key in list(_job_spec_cache):
                if key[:2] == context and (job_ids is None or key[3] in job_ids) and key[2:] not in present:
                    _job_spec_cache.pop(key, None)
    return service_jobs


def _job_stub_summary(job: Dict[str, Any]) -> Dict[str, Any]:
    job_id = str(job.get("ID") or job.get("Name") or "")
    meta = job.get("Meta") if isinstance(job.get("Meta"), dict) else {}
    return {
        "name": str(job.get("Name") or job_id),
        "jobId": job_id,
        "region": str(meta.get("luma.region") or ""),
        "compose": str(meta.get("luma.compose") or "").lower() == "true",
    }


def nomad_service_directory(config: LumaConfig, state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Identity-only application selectors, using one jobs-list request."""
    items = [_job_stub_summary(job) for job in _service_jobs(_summary_client(config, state))]
    items.sort(key=lambda item: item["name"])
    return items


def nomad_services_summary(
    config: LumaConfig,
    state: Dict[str, Any],
    *,
    job_ids: set[str] | None = None,
) -> List[Dict[str, Any]]:
    """Service list from Nomad jobs.

    Returns job summaries enriched with task-level details when the Nomad
    jobspec is available. Compose deployments are one Nomad job with multiple
    tasks, so dashboard consumers need the task shape to render per-service
    exposure, logs, and storage correctly.
    """
    client = _summary_client(config, state)
    service_jobs = _service_jobs(client, job_ids)
    if not service_jobs:
        return []
    # A detail page must not scan every allocation in the cluster. Full list
    # consumers still use one bulk allocation request, with bounded fallback.
    deadline = time.monotonic() + NOMAD_SUMMARY_ENRICH_TIMEOUT_SECONDS
    allocations_by_job = _allocations_by_job(client) if job_ids is None else None
    if allocations_by_job is None:
        allocations_by_job = _job_allocations_by_id(client, service_jobs, deadline=deadline)
    details = _job_details_by_id(client, service_jobs, deadline=deadline)
    out: List[Dict[str, Any]] = []
    for j in service_jobs:
        job_id = str(j.get("ID") or j.get("Name") or "")
        summary = (j.get("JobSummary") or {}).get("Summary") or {}
        running = 0
        for grp in summary.values():
            if isinstance(grp, dict):
                running += int(grp.get("Running") or 0)
        item: Dict[str, Any] = {
            **_job_stub_summary(j),
            "status": str(j.get("Status") or ""),
            "running": running,
        }
        detail = details.get(job_id) or {}
        if isinstance(detail, dict):
            detail_meta = detail.get("Meta") if isinstance(detail.get("Meta"), dict) else {}
            if detail_meta:
                item["region"] = str(detail_meta.get("luma.region") or item.get("region") or "")
                item["compose"] = str(detail_meta.get("luma.compose") or item.get("compose") or "").lower() == "true"
        allocations = allocations_by_job.get(job_id, [])
        tasks = _job_task_summaries(
            job_id,
            detail if isinstance(detail, dict) else {},
            summary if isinstance(summary, dict) else {},
            allocations if isinstance(allocations, list) else [],
            item,
        )
        if tasks:
            item["tasks"] = tasks
        out.append(item)
    out.sort(key=lambda s: s.get("name") or "")
    return out


def _allocations_by_job(client: "NomadApi") -> Dict[str, List[Any]] | None:
    """One cluster-wide allocation list, or None to fall back per job."""
    try:
        allocations = client.request("GET", "/v1/allocations")
    except LumaError:
        return None
    if not isinstance(allocations, list):
        return None
    grouped: Dict[str, List[Any]] = {}
    for allocation in allocations:
        if not isinstance(allocation, dict):
            continue
        job_id = str(allocation.get("JobID") or "")
        if not job_id:
            continue
        grouped.setdefault(job_id, []).append(allocation)
    return grouped


def _job_path(job: Dict[str, Any], suffix: str = "") -> str:
    path = f"/v1/job/{_q(str(job.get('ID') or job.get('Name') or ''))}{suffix}"
    namespace = str(job.get("Namespace") or "default")
    if namespace != "default":
        path += "?namespace=" + _q(namespace)
    return path


def _job_allocations_by_id(
    client: "NomadApi", jobs: List[Dict[str, Any]], *, deadline: float | None = None,
) -> Dict[str, List[Any]]:
    def fetch(job: Dict[str, Any]) -> tuple[str, List[Any]]:
        job_id = str(job.get("ID") or job.get("Name") or "")
        if deadline is not None and time.monotonic() >= deadline:
            return job_id, []
        try:
            payload = client.request("GET", _job_path(job, "/allocations"))
        except LumaError:
            payload = []
        return job_id, payload if isinstance(payload, list) else []

    if not jobs:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
        return dict(pool.map(fetch, jobs))


def _job_cache_context(client: "NomadApi") -> tuple[str, str] | None:
    # In-memory only; never retain the ACL secret in a cache key. Lightweight
    # test/custom clients without connection identity simply bypass caching.
    address = getattr(client, "api_url", "")
    token = getattr(client, "token", None)
    if not isinstance(address, str) or not address or not isinstance(token, str):
        return None
    return address.rstrip("/"), hashlib.sha256(token.encode("utf-8")).hexdigest()


def _job_revision(job: Dict[str, Any]) -> tuple[str, int] | None:
    for field in ("JobModifyIndex", "ModifyIndex"):
        value = _positive_index(job.get(field))
        if value:
            return field, value
    return None


def _dashboard_job_spec(payload: Dict[str, Any]) -> Dict[str, Any]:
    # Cache only fields read by task summaries, excluding task environment,
    # templates and other potentially large/sensitive deployment inputs.
    groups = []
    for group in payload.get("TaskGroups") or []:
        if not isinstance(group, dict):
            continue
        tasks = []
        for task in group.get("Tasks") or []:
            if not isinstance(task, dict):
                continue
            config = task.get("Config") if isinstance(task.get("Config"), dict) else {}
            tasks.append({
                "Name": task.get("Name"),
                "Config": {key: config[key] for key in ("image", "ports", "mount") if key in config},
                "Resources": task.get("Resources"),
            })
        groups.append({key: group[key] for key in ("Name", "Count", "Networks", "Services") if key in group} | {"Tasks": tasks})
    return copy.deepcopy({"Meta": payload.get("Meta"), "TaskGroups": groups})


def _job_details_by_id(
    client: "NomadApi", jobs: List[Dict[str, Any]], *, deadline: float | None = None,
) -> Dict[str, Dict[str, Any]]:
    """Reuse only revision-matched specs; live jobs/allocations stay uncached."""
    details: Dict[str, Dict[str, Any]] = {}
    if not jobs:
        return details
    context = _job_cache_context(client)

    def fetch(job: Dict[str, Any]) -> tuple[str, Dict[str, Any]]:
        job_id = str(job.get("ID") or job.get("Name") or "")
        revision = _job_revision(job)
        key = (*context, str(job.get("Namespace") or "default"), job_id) if context else None
        if key:
            with _job_spec_cache_lock:
                cached = _job_spec_cache.get(key)
                if cached and revision and cached[0] == revision and cached[1] > time.monotonic():
                    _job_spec_cache.move_to_end(key)
                    return job_id, copy.deepcopy(cached[2])
                _job_spec_cache.pop(key, None)
        if deadline is not None and time.monotonic() >= deadline:
            return job_id, {}
        try:
            payload = client.request("GET", _job_path(job))
        except LumaError:
            return job_id, {}
        if not isinstance(payload, dict):
            return job_id, {}
        detail = _dashboard_job_spec(payload)
        # A concurrent deploy can change the spec between list and detail GET.
        # Use the fetched spec for this response, but never label it with the
        # older list revision or serve stale detail after a failed re-fetch.
        if key and revision and _job_revision(payload) == revision and len(json.dumps(detail).encode("utf-8")) <= NOMAD_JOB_SPEC_CACHE_MAX_ENTRY_BYTES:
            with _job_spec_cache_lock:
                _job_spec_cache[key] = (revision, time.monotonic() + NOMAD_JOB_SPEC_CACHE_TTL_SECONDS, copy.deepcopy(detail))
                _job_spec_cache.move_to_end(key)
                while len(_job_spec_cache) > NOMAD_JOB_SPEC_CACHE_MAX_ENTRIES:
                    _job_spec_cache.popitem(last=False)
        return job_id, detail

    workers = min(8, len(jobs))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for job_id, detail in pool.map(fetch, jobs):
            details[job_id] = detail
    return details


def _job_task_summaries(
    job_id: str,
    detail: Dict[str, Any],
    summary: Dict[str, Any],
    allocations: List[Any],
    job_item: Dict[str, Any],
) -> List[Dict[str, Any]]:
    groups = detail.get("TaskGroups") if isinstance(detail.get("TaskGroups"), list) else []
    if not groups:
        return []
    meta = detail.get("Meta") if isinstance(detail.get("Meta"), dict) else {}
    region = str(meta.get("luma.region") or job_item.get("region") or "")
    result: List[Dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("Name") or job_id)
        group_summary = summary.get(group_name) if isinstance(summary.get(group_name), dict) else {}
        desired = max(1, int(group.get("Count") or 1))
        reserved_ports = _reserved_ports_by_label(group)
        group_services = [svc for svc in group.get("Services") or [] if isinstance(svc, dict)]
        tasks = group.get("Tasks") if isinstance(group.get("Tasks"), list) else []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if (task.get("Meta") or {}).get("luma.compose-network") == "true":
                continue
            task_name = str(task.get("Name") or "")
            if not task_name:
                continue
            config = task.get("Config") if isinstance(task.get("Config"), dict) else {}
            port_label = _task_port_label(task, group_services)
            port = reserved_ports.get(port_label, {}) if port_label else {}
            alloc_rows = _task_allocations(job_id, group_name, task_name, allocations, region=region, desired=desired)
            running = len([row for row in alloc_rows if str(row.get("state") or "") == "running"])
            if not alloc_rows:
                running = int(group_summary.get("Running") or job_item.get("running") or 0)
            counts = _active_allocation_counts(alloc_rows) if alloc_rows else _group_counts(group_summary)
            result.append(
                {
                    "name": task_name,
                    "stack": job_id,
                    "fullName": _task_full_name(job_id, task_name, compose=str(meta.get("luma.compose") or "").lower() == "true"),
                    "status": _task_status(str(job_item.get("status") or ""), running, desired, counts),
                    "region": region,
                    "image": str(config.get("image") or ""),
                    "portLabel": port_label,
                    "targetPort": str(port.get("to") or ""),
                    "publishPort": str(port.get("value") or ""),
                    "running": running,
                    "desired": desired,
                    "pending": counts["pending"],
                    "failed": counts["failed"],
                    "nodes": sorted({str(row.get("node") or "") for row in alloc_rows if row.get("node")}),
                    "tasks": alloc_rows,
                    "storage": _task_storage(task),
                    "resources": _task_resources(task),
                    "nomadServices": _matching_group_services(task_name, port_label, group_services),
                }
            )
    return result


def _task_full_name(job_id: str, task_name: str, *, compose: bool = False) -> str:
    if not compose and task_name == job_id:
        return job_id
    return f"{job_id}_{task_name}"


def _reserved_ports_by_label(group: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    ports: Dict[str, Dict[str, str]] = {}
    networks = group.get("Networks") if isinstance(group.get("Networks"), list) else []
    for network in networks:
        if not isinstance(network, dict):
            continue
        for raw in network.get("ReservedPorts") or []:
            if not isinstance(raw, dict):
                continue
            label = str(raw.get("Label") or "")
            if not label:
                continue
            ports[label] = {
                "value": str(raw.get("Value") or ""),
                "to": str(raw.get("To") or ""),
            }
    return ports


def _task_port_label(task: Dict[str, Any], group_services: List[Dict[str, Any]]) -> str:
    config = task.get("Config") if isinstance(task.get("Config"), dict) else {}
    ports = config.get("ports") if isinstance(config.get("ports"), list) else []
    if ports:
        return str(ports[0])
    managed_port = (task.get("Meta") or {}).get("luma.port-label")
    if managed_port:
        return str(managed_port)
    task_name = str(task.get("Name") or "")
    for svc in group_services:
        if str(svc.get("Name") or "") == task_name and svc.get("PortLabel"):
            return str(svc["PortLabel"])
    return ""


def _matching_group_services(task_name: str, port_label: str, group_services: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for svc in group_services:
        if str(svc.get("Name") or "") == task_name or (port_label and str(svc.get("PortLabel") or "") == port_label):
            result.append(svc)
    return result


def _group_counts(group_summary: Dict[str, Any]) -> Dict[str, int]:
    pending = 0
    for key in ("Pending", "Queued", "Starting", "Unknown"):
        pending += int(group_summary.get(key) or 0)
    return {
        "pending": pending,
        "failed": int(group_summary.get("Failed") or 0) + int(group_summary.get("Lost") or 0),
    }


def _active_allocation_counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    pending_states = {"pending", "starting", "queued", "unknown"}
    failed_states = {"dead", "failed", "lost"}
    pending = 0
    failed = 0
    for row in rows:
        state = str(row.get("state") or "").lower()
        if state in pending_states:
            pending += 1
        if state in failed_states or str(row.get("error") or "").lower() == "true":
            failed += 1
    return {"pending": pending, "failed": failed}


def _task_status(job_status: str, running: int, desired: int, counts: Dict[str, int]) -> str:
    if counts.get("failed", 0) > 0:
        return "failed"
    if desired > 0 and running >= desired:
        return "running"
    if counts.get("pending", 0) > 0:
        return "pending"
    return job_status or "unknown"


def _task_allocations(
    job_id: str,
    group_name: str,
    task_name: str,
    allocations: List[Any],
    *,
    region: str,
    desired: int = 1,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for allocation in allocations:
        if not isinstance(allocation, dict):
            continue
        if str(allocation.get("JobID") or job_id) != job_id:
            continue
        if str(allocation.get("TaskGroup") or group_name) != group_name:
            continue
        desired_status = str(allocation.get("DesiredStatus") or "run").lower()
        if desired_status not in {"run", "running"}:
            continue
        # An allocation that Nomad has rescheduled keeps DesiredStatus="run"
        # but carries a NextAllocation pointer to its live replacement. Once it
        # has reached a terminal client status it is a stale corpse, not the
        # running service — counting it would report a healthy rescheduled
        # service as "failed" until Nomad GCs the dead alloc (~1h). Skip it.
        next_alloc = str(allocation.get("NextAllocation") or "").strip()
        client_status = str(allocation.get("ClientStatus") or "").lower()
        if next_alloc and client_status in {"failed", "complete", "lost"}:
            continue
        task_states = allocation.get("TaskStates") if isinstance(allocation.get("TaskStates"), dict) else {}
        task_state = task_states.get(task_name) if isinstance(task_states.get(task_name), dict) else {}
        if task_states and not task_state:
            continue
        state = str(task_state.get("State") or allocation.get("ClientStatus") or "")
        rows.append(
            {
                "id": str(allocation.get("ID") or ""),
                "node": str(allocation.get("NodeName") or ""),
                "nodeId": str(allocation.get("NodeID") or ""),
                "nodeAddress": str(allocation.get("NodeAddress") or ""),
                "region": region,
                "state": state,
                "desiredState": str(allocation.get("DesiredStatus") or ""),
                "message": str(task_state.get("Message") or allocation.get("StatusDescription") or ""),
                "error": str(task_state.get("Failed") or ""),
            }
        )
    running_count = sum(1 for row in rows if str(row.get("state") or "").lower() == "running")
    if running_count >= max(int(desired or 1), 1):
        terminal_states = {"dead", "failed", "lost", "complete"}
        rows = [
            row
            for row in rows
            if str(row.get("state") or "").lower() not in terminal_states and str(row.get("error") or "").lower() != "true"
        ]
    rows.sort(key=lambda row: row.get("id") or "")
    return rows


def _task_storage(task: Dict[str, Any]) -> List[Dict[str, str]]:
    config = task.get("Config") if isinstance(task.get("Config"), dict) else {}
    mounts = config.get("mount") if isinstance(config.get("mount"), list) else []
    storage: List[Dict[str, str]] = []
    for mount in mounts:
        if not isinstance(mount, dict):
            continue
        source = str(mount.get("source") or "")
        if not source:
            continue
        kind = "docker-volume" if str(mount.get("type") or "") == "volume" else "bind"
        storage.append({"name": source, "kind": kind, "target": str(mount.get("target") or "")})
    return storage


def _task_resources(task: Dict[str, Any]) -> Dict[str, Any]:
    raw = task.get("Resources") if isinstance(task.get("Resources"), dict) else {}
    reservations: Dict[str, Any] = {}
    limits: Dict[str, Any] = {}
    cpu = raw.get("CPU")
    if isinstance(cpu, (int, float)) and cpu:
        reservations["cpus"] = round(float(cpu) / 1000, 3)
    memory = raw.get("MemoryMB")
    if isinstance(memory, (int, float)) and memory:
        reservations["memoryBytes"] = int(memory) * 1024 * 1024
    memory_max = raw.get("MemoryMaxMB")
    if isinstance(memory_max, (int, float)) and memory_max:
        limits["memoryBytes"] = int(memory_max) * 1024 * 1024
    result: Dict[str, Any] = {}
    if reservations:
        result["reservations"] = reservations
    if limits:
        result["limits"] = limits
    return result


def revert_job(
    config: LumaConfig,
    state: Dict[str, Any],
    *,
    slug: str,
    version: int | None = None,
) -> str:
    """Roll a job back to a prior version (default: the previous one).

    """
    client = NomadApi(nomad_addr(config, state), token=_token(state))
    if version is None:
        versions = job_versions(config, state, slug=slug)
        if len(versions) < 2:
            raise LumaError(f"no previous version to roll back to for {slug}")
        version = int(versions[1]["version"])
    body = {"JobID": slug, "JobVersion": int(version)}
    resp = client.request("POST", f"/v1/job/{_q(slug)}/revert", body)
    eval_id = resp.get("EvalID") if isinstance(resp, dict) else None
    if eval_id:
        return f"Nomad job {slug} reverted to v{version} (eval {eval_id})"
    return f"Nomad job {slug} reverted to v{version}"


def _first_image(version_job: Dict[str, Any]) -> str:
    groups = version_job.get("TaskGroups") or []
    for g in groups:
        for t in (g.get("Tasks") or []) if isinstance(g, dict) else []:
            cfg = t.get("Config") if isinstance(t, dict) else None
            if isinstance(cfg, dict) and cfg.get("image"):
                return str(cfg["image"])
    return ""


def _token(state: Dict[str, Any]) -> str:
    return nomad_token(state)


def _q(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


class _NoNomadRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib otherwise forwards X-Nomad-Token to a different origin. A
        # client node or proxy must never receive Control's scheduler token.
        return None


def _safe_nomad_error(detail: str, body: Any, token: str) -> str:
    secrets = {token} if token else set()

    def collect(value: Any, sensitive: bool = False) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                collect(item, sensitive or str(key).lower() in {"secretid", "bootstrapsecret", "token", "authtoken", "password", "env", "auth", "registryauth", "items"})
        elif isinstance(value, list):
            for item in value:
                collect(item, sensitive)
        elif sensitive and isinstance(value, str) and value:
            secrets.add(value)
            try:
                decoded = json.loads(value)
                if isinstance(decoded, str) and decoded:
                    secrets.add(decoded)
            except ValueError:
                pass

    collect(body)
    for value in sorted(secrets, key=len, reverse=True):
        detail = detail.replace(value, "<redacted>").replace(json.dumps(value)[1:-1], "<redacted>")
    return detail[:4096]


class NomadApi:
    # Bound each request by intent rather than a single 10-minute timeout: a
    # stalled read-only status/dashboard poll must not block a request handler
    # for 10 minutes, while write/deploy operations still get a generous budget.
    READ_TIMEOUT = 30
    WRITE_TIMEOUT = 120

    def __init__(self, api_url: str, *, token: str = "", tls: Mapping[str, str] | None = None, credential_role: str = "control", managed_transport: bool = True, refresh_token: bool = False):
        from .nomad_pki import client_tls, endpoint
        if managed_transport:
            api_url = endpoint(api_url)
        parsed = urllib.parse.urlsplit(api_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
            raise LumaError("Nomad API URL must be an HTTP(S) origin without credentials")
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.tls = dict(tls) if tls is not None else client_tls(credential_role)
        self.refresh_role = credential_role if refresh_token else ""

    def _opener(self):
        handlers: list[Any] = [urllib.request.ProxyHandler({}), _NoNomadRedirect()]
        if self.api_url.startswith("https://"):
            settings = self.tls or {}
            context = ssl.create_default_context(cafile=settings.get("ca_file") or None)
            cert, key = settings.get("cert_file"), settings.get("key_file")
            if bool(cert) != bool(key):
                raise LumaError("Nomad TLS client certificate and key must be configured together")
            if cert and key:
                context.load_cert_chain(cert, key)
            handlers.append(urllib.request.HTTPSHandler(context=context))
        return urllib.request.build_opener(*handlers)

    def request_bytes(self, path: str, *, limit: int, timeout: float | None = None) -> bytes:
        if not path.startswith("/v1/") or limit < 0 or limit > 16 * 1024 * 1024:
            raise LumaError("invalid bounded Nomad read")
        token = nomad_token(role=self.refresh_role) if self.refresh_role else self.token
        headers = {"X-Nomad-Token": token} if token else {}
        request = urllib.request.Request(self.api_url + path, headers=headers)
        try:
            with self._opener().open(request, timeout=timeout or self.READ_TIMEOUT) as response:
                return response.read(limit)
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise LumaError(f"Nomad file is temporarily unavailable (HTTP {code})") from exc
        except (OSError, urllib.error.URLError) as exc:
            raise LumaError("Nomad file is temporarily unavailable") from exc

    def request(
        self,
        method: str,
        path: str,
        body: Dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        raw = self.request_text(method, path, body, timeout=timeout)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise LumaError(
                f"Nomad API {method} {path} returned a non-JSON response: {exc}"
            ) from exc

    def _default_timeout(self, method: str) -> float:
        return self.READ_TIMEOUT if method.upper() == "GET" else self.WRITE_TIMEOUT

    def request_text(
        self,
        method: str,
        path: str,
        body: Dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> str:
        if not path.startswith("/v1/") or path.startswith("//"):
            raise LumaError("invalid Nomad API path")
        mutation = method.upper() not in {"GET", "HEAD", "OPTIONS"}
        audit: Dict[str, Any] = {"method": method, "path": path}
        if mutation and isinstance(body, dict) and isinstance(body.get("Job"), dict):
            job = body["Job"]
            prepare_job(job)
            from .secret_storage import enabled as encrypted_storage
            if encrypted_storage():
                from .nomad_secrets import assert_protected_job, verify_bindings
                assert_protected_job(job)
                verify_bindings(self, job)
            admit_job(job)
            audit.update(job=str(job.get("ID") or ""), namespace=str(job.get("Namespace") or "default"), sha256=job_digest(job))
        if mutation and path.split("?", 1)[0].endswith("/revert") and body and read_private_json(security_root() / "workloads.json", optional=True).get("mode") == "enforce":
            # Reverts register a previous spec too; do not make them an
            # admission bypass around the current security policy.
            versions = self.request("GET", path.split("?", 1)[0].removesuffix("/revert") + "/versions")
            candidate = next((j for j in (versions or {}).get("Versions", []) if j.get("Version") == body.get("JobVersion")), None)
            if candidate is None:
                raise LumaError("Nomad rollback version could not be inspected for security")
            prepared = copy.deepcopy(candidate)
            prepare_job(prepared)
            if job_digest(prepared) != job_digest(candidate):
                raise LumaError("Nomad rollback version predates the current security requirements; redeploy that version through the normal Luma deployment workflow")
            admit_job(candidate)
            from .secret_storage import enabled as encrypted_storage
            if encrypted_storage():
                from .nomad_secrets import assert_protected_job, verify_bindings
                assert_protected_job(candidate)
                verify_bindings(self, candidate)
            audit["sha256"] = job_digest(candidate)
        if mutation:
            security_audit.record("nomad.begin", **audit)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request_token = nomad_token(role=self.refresh_role) if self.refresh_role else self.token
        if request_token:
            headers["X-Nomad-Token"] = request_token
        req = urllib.request.Request(self.api_url + path, data=data, method=method, headers=headers)
        effective_timeout = timeout if timeout is not None else self._default_timeout(method)
        opener = self._opener()
        try:
            with opener.open(req, timeout=effective_timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            # CAS conflicts may contain another writer's values, which are
            # absent from this request and cannot be redacted by comparison.
            detail = "encrypted variable request rejected" if path.startswith("/v1/var/") else _safe_nomad_error(detail, body, request_token)
            if mutation:
                security_audit.record("nomad.end", **audit, status=exc.code, outcome="rejected")
            raise LumaError(f"Nomad API error {exc.code}: {detail}") from exc
        except (TimeoutError, socket.timeout) as exc:
            if mutation:
                security_audit.record("nomad.end", **audit, outcome="unknown", failure="timeout")
            raise LumaError(
                f"Nomad API {method} {path} timed out after {effective_timeout:g}s "
                f"at {self.api_url}. Check that the Nomad agent is responsive."
            ) from exc
        except urllib.error.URLError as exc:
            if mutation:
                security_audit.record("nomad.end", **audit, outcome="unknown", failure="transport")
            raise LumaError(
                f"Nomad API unavailable at {self.api_url}: {exc.reason}. "
                "Check that the Nomad agent is running and nomadAddr is reachable "
                "from the luma-control container."
            ) from exc
        except (ssl.SSLError, http.client.HTTPException, OSError) as exc:
            if mutation:
                security_audit.record("nomad.end", **audit, outcome="unknown", failure="transport")
            raise LumaError("Nomad authenticated connection failed; verify its TLS identity and service readiness") from exc
        if mutation:
            result: Dict[str, Any] = {}
            try:
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    result = {"modifyIndex": payload.get("JobModifyIndex"), "evaluation": str(payload.get("EvalID") or "")}
            except ValueError:
                pass
            security_audit.record("nomad.end", **audit, **result, outcome="accepted")
        return raw
