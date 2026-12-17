"""Backward-compatible re-export shim for ``luma.contracts.task_results``."""
from __future__ import annotations

from .contracts.task_results import (
    CANCELLED,
    FAILED,
    GROUP,
    RETRYING,
    SUCCEEDED,
    attempt_stats,
    completion_base,
    completion_query,
    failure_query,
)

__all__ = [
    "CANCELLED",
    "FAILED",
    "GROUP",
    "RETRYING",
    "SUCCEEDED",
    "attempt_stats",
    "completion_base",
    "completion_query",
    "failure_query",
]
