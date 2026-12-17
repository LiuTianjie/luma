"""Backward-compatible re-export shim for ``luma.contracts.log_query_contract``."""
from __future__ import annotations

from .contracts.log_query_contract import (
    DEFINITION_KEYS,
    MAX_OFFSET,
    MAX_RESPONSE,
    MAX_WINDOW,
    QUALIFIERS,
    application,
    definition,
    text,
)

__all__ = [
    "DEFINITION_KEYS",
    "MAX_OFFSET",
    "MAX_RESPONSE",
    "MAX_WINDOW",
    "QUALIFIERS",
    "application",
    "definition",
    "text",
]
