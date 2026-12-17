"""Backward-compatible re-export shim for ``luma.contracts.alert_sources``."""
from __future__ import annotations

from .contracts.alert_sources import (
    MAX_EXCHANGE_BYTES,
    MAX_SOURCES,
    MAX_SOURCE_BYTES,
    SILENCE_SECONDS,
    bounded_sources,
    sample_source,
    source,
)

__all__ = [
    "MAX_EXCHANGE_BYTES",
    "MAX_SOURCES",
    "MAX_SOURCE_BYTES",
    "SILENCE_SECONDS",
    "bounded_sources",
    "sample_source",
    "source",
]
