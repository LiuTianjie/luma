"""System job secret-binding helpers for Nomad bootstrap and updates.

The historical one-time plaintext-to-encrypted secret migration orchestrator
has been retired; only ``_system_secrets`` (used by ``nomad_admin.submit_system``)
remains live.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .errors import LumaError


def _system_secrets(job: dict[str, Any]) -> None:
    """Move the legacy DNS token file into the task's encrypted Variable."""
    if job.get("ID") != "traefik":
        return
    from .bootstrap import TRAEFIK_DNS_TOKEN_FILE
    for group in job.get("TaskGroups") or []:
        for task in group.get("Tasks") or []:
            config = task.get("Config") or {}
            mounts = config.get("mount") or []
            secret_mounts = [mount for mount in mounts if mount.get("source") == TRAEFIK_DNS_TOKEN_FILE]
            if secret_mounts:
                from .secret_storage import read_credential_file
                value = read_credential_file(Path(TRAEFIK_DNS_TOKEN_FILE)).strip()
                if not value:
                    raise LumaError("Traefik DNS credential is empty; migration did not remove its mount")
                environment = task.setdefault("Env", {})
                environment.pop("CF_DNS_API_TOKEN_FILE", None)
                environment["CF_DNS_API_TOKEN"] = value
                config["mount"] = [mount for mount in mounts if mount not in secret_mounts]
