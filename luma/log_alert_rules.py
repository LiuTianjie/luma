"""Backward-compatible re-export shim for ``luma.contracts.log_alert_rules``."""
from __future__ import annotations

from .contracts.log_alert_rules import (
    INTERVAL,
    MAX_AGE,
    MAX_RULES,
    bounded_samples,
    clean_sample_text,
    compile_query,
    execution_sample,
    fingerprint,
    normalize,
)

__all__ = [
    "INTERVAL",
    "MAX_AGE",
    "MAX_RULES",
    "bounded_samples",
    "clean_sample_text",
    "compile_query",
    "execution_sample",
    "fingerprint",
    "normalize",
]
