"""Centralized pinned default container images for Luma.

Every default image shipped or referenced by Luma MUST carry an explicit version
tag (or immutable digest) — never a floating ``:latest`` tag.
"""
from __future__ import annotations

from . import __version__

DEFAULT_EGRESS_IMAGE = "metacubex/mihomo:v1.19.35"
DEFAULT_CLOUDFLARED_IMAGE = "cloudflare/cloudflared:2026.12.1"


def default_control_image(version: str = "") -> str:
    """Return the pinned Luma Control container image for ``version``."""
    clean = str(version or __version__).strip().lstrip("v")
    return f"ghcr.io/liutianjie/luma-control:v{clean}"
