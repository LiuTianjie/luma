"""Single-source endpoint configuration for the colocated luma-observe stack.

By default every component runs on the Manager host loopback (127.0.0.1). Each
origin may be overridden independently via ``LUMA_OBSERVE_*_URL`` environment
variables (validated as strict ``http://`` or ``https://`` origins with no
embedded credentials, paths, queries, or fragments).
"""
from __future__ import annotations

import os
import urllib.parse

from ..errors import LumaError

DEFAULT_METRICS_URL = "http://127.0.0.1:8428"
DEFAULT_LOGS_URL = "http://127.0.0.1:9428"
DEFAULT_TRACES_URL = "http://127.0.0.1:3200"
DEFAULT_LOG_ALERTS_URL = "http://127.0.0.1:9109"
DEFAULT_LOG_SHIPPER_URL = "http://127.0.0.1:9108"
DEFAULT_ALERTMANAGER_URL = "http://127.0.0.1:9093"
DEFAULT_GRAFANA_URL = "http://127.0.0.1:3100"


def validate_observe_url(raw: str, *, env_name: str = "") -> str:
    """Validate an observe component origin and return it without a trailing slash."""
    cleaned = str(raw or "").strip()
    label = env_name or "observe endpoint"
    if not cleaned or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise LumaError(f"invalid {label} URL: must be an http:// or https:// origin")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise LumaError(f"invalid {label} URL: must use http:// or https:// with a host")
    if parsed.username is not None or parsed.password is not None:
        raise LumaError(f"invalid {label} URL: embedded credentials are not allowed")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise LumaError(f"invalid {label} URL: origin only (no path, query, or fragment)")
    try:
        port = parsed.port
    except ValueError as exc:
        raise LumaError(f"invalid {label} URL: invalid port") from exc
    if port is not None and not 1 <= port <= 65535:
        raise LumaError(f"invalid {label} URL: port out of range")
    return f"{parsed.scheme}://{parsed.netloc}"


def _resolve_endpoint(default: str, *env_names: str) -> str:
    for env_name in env_names:
        configured = os.environ.get(env_name, "").strip()
        if configured:
            return validate_observe_url(configured, env_name=env_name)
    return default


def metrics_url() -> str:
    """VictoriaMetrics query origin (default http://127.0.0.1:8428)."""
    return _resolve_endpoint(DEFAULT_METRICS_URL, "LUMA_OBSERVE_METRICS_URL", "LUMA_OBSERVE_URL")


def logs_url() -> str:
    """VictoriaLogs query origin (default http://127.0.0.1:9428)."""
    return _resolve_endpoint(DEFAULT_LOGS_URL, "LUMA_OBSERVE_LOGS_URL")


def traces_url() -> str:
    """Tempo trace query origin (default http://127.0.0.1:3200)."""
    return _resolve_endpoint(DEFAULT_TRACES_URL, "LUMA_OBSERVE_TRACES_URL")


def log_alerts_url() -> str:
    """Observe log-alerts and historical log reader origin (default http://127.0.0.1:9109)."""
    return _resolve_endpoint(DEFAULT_LOG_ALERTS_URL, "LUMA_OBSERVE_LOG_ALERTS_URL")


def log_shipper_url() -> str:
    """Observe log-shipper coverage origin (default http://127.0.0.1:9108)."""
    return _resolve_endpoint(DEFAULT_LOG_SHIPPER_URL, "LUMA_OBSERVE_LOG_SHIPPER_URL")


def alertmanager_url() -> str:
    """Alertmanager API origin (default http://127.0.0.1:9093)."""
    return _resolve_endpoint(DEFAULT_ALERTMANAGER_URL, "LUMA_OBSERVE_ALERTMANAGER_URL")


def grafana_url() -> str:
    """Grafana upstream origin (default http://127.0.0.1:3100)."""
    return _resolve_endpoint(DEFAULT_GRAFANA_URL, "LUMA_OBSERVE_GRAFANA_URL")


def all_endpoints() -> dict[str, str]:
    """Return all seven resolved Manager-local observe component origins."""
    return {
        "metrics": metrics_url(),
        "logs": logs_url(),
        "traces": traces_url(),
        "logAlerts": log_alerts_url(),
        "logShipper": log_shipper_url(),
        "alertmanager": alertmanager_url(),
        "grafana": grafana_url(),
    }
