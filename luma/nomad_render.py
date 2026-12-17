from __future__ import annotations

"""Render a Luma ServiceSpec into a Nomad job (API JSON format).

It emits the ``{"Job": {...}}`` structure consumed by ``nomad job run -json``
and the ``PUT /v1/jobs`` HTTP API, so the same artifact works from the CLI and
from Luma Control.

Exposure mapping:
  - cn-edge / external-edge : Nomad-native service + Traefik nomad-provider
    tags (Traefik discovers and routes); dynamic port by default, or a static
    ReservedPort when publishPort is explicit.
  - tailscale-relay / tcp-relay : by default docker host mode for
    macOS/OrbStack; if publishPort is explicit, bridge + ReservedPorts for
    Linux port mapping.
  - cloudflare-tunnel : app task + cloudflared sidecar task in one group.
  - none : worker, no service/port unless the manifest declares one.
"""

import json
import math
import os
import re
import shlex
import urllib.parse
from typing import Any, Dict, List, Mapping

from .config import LumaConfig
from .dns import cert_resolver_for
from .container_dns import parse_dns_servers, parse_extra_hosts, shared_dns_servers, shared_extra_hosts
from .compose import compose_replica_count
from .compose_network import (
    NETWORK_CONTAINER,
    macos_compose_network_tasks,
    macos_compose_ports,
    region_has_mac_node,
    uses_macos_compose_network,
)
from .errors import LumaError
from .image_versions import DEFAULT_CLOUDFLARED_IMAGE as CLOUDFLARED_IMAGE
from .observe_instrument import OBSERVE_STACK, apply_env as apply_observe_env, pin_observe_placement
from .service import ServiceSpec, slugify, validate_service_labels

# Nomad requires CPU (MHz) and MemoryMB on every task. These match Nomad's own
# defaults so an unspecified manifest behaves like a small container.
DEFAULT_CPU_MHZ = 100
DEFAULT_MEMORY_MB = 256

# Image acquisition happens before a Nomad task becomes healthy.  A first pull
# from the Builder registry (or an explicitly configured private registry) can
# legitimately take longer than the old two/three-minute windows, especially
# for multi-gigabyte images or a Compose allocation pulling several images in
# parallel.  Once Nomad marks that allocation unhealthy it will never promote
# it later, even if every task eventually starts, so the deadline must cover a
# real cold pull rather than only process startup.  Keep it bounded and leave a
# separate ten-minute convergence margin after the healthy deadline.
APPLICATION_HEALTHY_DEADLINE_NS = 1_800_000_000_000  # 30m
APPLICATION_PROGRESS_DEADLINE_NS = 2_400_000_000_000  # 40m

# Concurrent state snapshots, task leases, WebSocket sessions and Builder
# progress can exceed 2 GiB during maintenance. Bootstrap and Manager upgrades
# share this 4 GiB reservation so re-rendering does not restore the lower limit.
CONTROL_CPU_MHZ = 500
CONTROL_MEMORY_MB = 4096
# Nomad ignores MemoryMaxMB unless memory oversubscription is enabled. Keep the
# hard reservation equal to the actual Control ceiling so an OOM fix cannot be
# silently discarded by the scheduler.
CONTROL_MEMORY_MAX_MB = 0

# Bound public ingress read timeouts so slow-body clients cannot tie up
# websecure workers indefinitely. Operators pushing unusually large payloads
# through ingress can override this with LUMA_TRAEFIK_READ_TIMEOUT (Go duration).
TRAEFIK_WEBSECURE_READ_TIMEOUT = "300s"
_GO_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|μs|ms|s|m|h)")


def _validate_go_duration(raw: str, *, field_name: str = "LUMA_TRAEFIK_READ_TIMEOUT") -> str:
    value = str(raw or "").strip()
    if not value or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise LumaError(f"invalid {field_name}: {raw!r}")
    pos = 0
    total = 0.0
    for match in _GO_DURATION_PART.finditer(value):
        if match.start() != pos:
            raise LumaError(f"invalid {field_name}: {raw!r}")
        pos = match.end()
        total += float(match.group(1))
    if pos != len(value) or not math.isfinite(total) or total <= 0:
        raise LumaError(f"invalid {field_name}: {raw!r}")
    return value


def _traefik_read_timeout() -> str:
    configured = os.environ.get("LUMA_TRAEFIK_READ_TIMEOUT", "").strip()
    if not configured:
        return TRAEFIK_WEBSECURE_READ_TIMEOUT
    return _validate_go_duration(configured)
# Prometheus scrape and OTLP export stay on host loopback so the public
# edge (80/443) never grows a metrics listener. luma-observe colocates on
# the ingress node and scrapes/receives over 127.0.0.1.
TRAEFIK_METRICS_ADDRESS = "127.0.0.1:8082"
TRAEFIK_OTLP_HTTP_ENDPOINT = "http://127.0.0.1:4318"
# Poll on a fixed cadence. A broken Nomad event stream can cause Traefik to
# reload the catalog repeatedly and the resulting RPCs can wake Nomad
# heartbeats early on client nodes.
_TRAEFIK_NOMAD_POLL_ARGS = (
    "--providers.nomad.watch=false",
    "--providers.nomad.refreshinterval=5s",
)

EDGE_EXPOSURES = {"cn-edge", "external-edge", "node-edge"}
# Nomad service tag that hands a router to the Traefik running on that node.
NODE_EDGE_TAG = "luma.edge"
# node-edge routers use their own tag prefix. The Manager's Traefik reads only
# ``traefik.*`` tags, so it never sees them and its configuration is untouched.
NODE_EDGE_TAG_PREFIX = "lumaedge"


def node_edge_tags(tags: List[str], node: str) -> List[str]:
    """Move Traefik tags to the node-edge prefix and claim them for ``node``."""
    moved = [f"{NODE_EDGE_TAG_PREFIX}.{tag[len('traefik.'):]}" if tag.startswith("traefik.") else tag for tag in tags]
    return [*moved, f"{NODE_EDGE_TAG}={node}"]
HOST_PORT_EXPOSURES = {"tailscale-relay", "tcp-relay"}
NOMAD_TAILSCALE_META_KEY = "luma_tailscale_ip"
NOMAD_TAILSCALE_SERVICE_ADDRESS = f"${{meta.{NOMAD_TAILSCALE_META_KEY}}}"
NOMAD_LOCAL_HOST_SERVICE_ADDRESS = "__luma_nomad_host__"


def uses_traefik_tags(service: ServiceSpec) -> bool:
    return service.exposure in EDGE_EXPOSURES


def render_traefik_job(
    *,
    image: str,
    nomad_addr: str = "http://127.0.0.1:4646",
    acme_email: str = "",
    cert_resolver: str = "letsencrypt",
    acme_dns_provider: str = "",
    acme_dns_token_file: str = "",
    acme_domains: list[str] | None = None,
    tcp_entrypoints: list[int] | None = None,
    http_cert_resolver: str = "",
    enable_dashboard: bool = False,
    as_json: bool = True,
) -> str | Dict[str, Any]:
    """Render the Traefik ingress job (host mode, ports 80/443 + tcp entrypoints).

    Host networking: Traefik binds 80/443 and reaches every file-route backend
    (Tailscale IPs) directly. letsencrypt certs persist via a NAMED VOLUME mount
    block (NOT the docker `volumes` shorthand — that lands them in the ephemeral
    alloc dir and forces a full cert re-request on every restart -> ACME rate
    limit). Routes dir is a host bind. Providers: file + nomad.
    """
    args = [
        "--providers.file.directory=/dynamic",
        "--providers.file.watch=true",
        "--providers.nomad=true",
        f"--providers.nomad.endpoint.address={nomad_addr}",
        "--providers.nomad.exposedByDefault=false",
        *_TRAEFIK_NOMAD_POLL_ARGS,
        "--accesslog=true",
        "--accesslog.format=json",
        # Behind Alibaba Cloud ESA the TCP peer is an ESA node; keep the real
        # client address ESA forwards (managed transform ali-real-client-ip).
        "--accesslog.fields.headers.names.Ali-Real-Client-Ip=keep",
        "--entrypoints.metrics.address=" + TRAEFIK_METRICS_ADDRESS,
        "--metrics.prometheus=true",
        "--metrics.prometheus.entryPoint=metrics",
        "--metrics.prometheus.addRoutersLabels=true",
        "--metrics.prometheus.addServicesLabels=true",
        "--metrics.prometheus.buckets=0.05,0.1,0.25,0.5,1,2.5,5,10",
        # Prometheus already carries the complete ingress RED metrics. Keep
        # only asynchronous trace export dependent on the optional collector.
        "--tracing.otlp=true",
        "--tracing.otlp.http.endpoint=" + TRAEFIK_OTLP_HTTP_ENDPOINT,
        "--entrypoints.web.address=:80",
        "--entrypoints.websecure.address=:443",
        (
            "--entrypoints.websecure.transport.respondingTimeouts.readTimeout="
            f"{_traefik_read_timeout()}"
        ),
        "--entrypoints.web.http.redirections.entrypoint.to=websecure",
        "--entrypoints.web.http.redirections.entrypoint.scheme=https",
    ]
    for port in tcp_entrypoints or []:
        args.append(f"--entrypoints.tcp-{int(port)}.address=:{int(port)}")
    if acme_email:
        args.extend([
            f"--certificatesresolvers.{cert_resolver}.acme.email={acme_email}",
            f"--certificatesresolvers.{cert_resolver}.acme.storage=/letsencrypt/acme.json",
            f"--entrypoints.websecure.http.tls.certresolver={cert_resolver}",
        ])
        if acme_dns_provider:
            args.extend([
                f"--certificatesresolvers.{cert_resolver}.acme.dnschallenge=true",
                f"--certificatesresolvers.{cert_resolver}.acme.dnschallenge.provider={acme_dns_provider}",
            ])
        else:
            args.extend([
                f"--certificatesresolvers.{cert_resolver}.acme.httpchallenge=true",
                f"--certificatesresolvers.{cert_resolver}.acme.httpchallenge.entrypoint=web",
            ])
        if http_cert_resolver and http_cert_resolver != cert_resolver:
            # Hostnames the DNS-01 token cannot validate (other DNS providers).
            # Never share acme.json across resolvers: each Traefik LocalStore owns its file.
            args.extend(
                _http_resolver_args(
                    http_cert_resolver,
                    acme_email,
                    storage=f"/letsencrypt/acme-{http_cert_resolver}.json",
                )
            )
    if enable_dashboard:
        args.append("--api.dashboard=true")
    job = {
        "ID": "traefik", "Name": "traefik", "Type": "service", "Datacenters": ["dc1"],
        "Constraints": [{"LTarget": "${meta.ingress}", "RTarget": "true", "Operand": "="}],
        "Update": {"AutoRevert": True, "MinHealthyTime": 5_000_000_000, "HealthyDeadline": 120_000_000_000},
        "TaskGroups": [{
            "Name": "traefik", "Count": 1, "MaxClientDisconnect": 3_600_000_000_000,
            "Networks": [{
                "Mode": "host",
                "ReservedPorts": [{"Label": "metrics", "Value": 8082}],
            }],
            "Tasks": [{
                "Name": "traefik", "Driver": "docker",
                "Config": {
                    "image": image,
                    "network_mode": "host",
                    "args": args,
                    "mount": [
                        {"type": "volume", "target": "/letsencrypt", "source": "traefik_traefik_letsencrypt"},
                        {"type": "bind", "target": "/dynamic", "source": "/opt/luma/routes"},
                    ],
                },
                "Env": {
                    "GOMEMLIMIT": "384MiB",
                    "OTEL_BSP_MAX_QUEUE_SIZE": "512",
                    "OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "128",
                    "OTEL_BSP_EXPORT_TIMEOUT": "1000",
                    "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT": "1000",
                },
                "Resources": {"CPU": 200, "MemoryMB": 512},
                "Services": [{
                    "Name": "luma-traefik-health",
                    "Provider": "nomad",
                    "AddressMode": "auto",
                    "Address": "127.0.0.1",
                    "PortLabel": "metrics",
                    "Checks": [{
                        "Name": "traefik-local-metrics",
                        "Type": "http",
                        "Path": "/metrics",
                        "Interval": 15_000_000_000,
                        "Timeout": 5_000_000_000,
                        "CheckRestart": {
                            "Limit": 3,
                            "Grace": 60_000_000_000,
                            "IgnoreWarnings": False,
                        },
                    }],
                }],
            }],
        }],
        "Meta": {"luma.managed": "true"},
    }
    task = job["TaskGroups"][0]["Tasks"][0]
    if acme_dns_provider == "cloudflare" and acme_dns_token_file:
        task["Env"]["CF_DNS_API_TOKEN_FILE"] = "/run/secrets/cloudflare-dns-token"
        task["Config"]["mount"].append({
            "type": "bind",
            "target": "/run/secrets/cloudflare-dns-token",
            "source": acme_dns_token_file,
            "readonly": True,
        })
    for index, domain in enumerate(acme_domains or []):
        clean = str(domain).strip().strip(".")
        if not clean:
            continue
        # Keep the wildcard as the ACME certificate's main domain.  A legacy
        # bare-domain-only record keyed by ``clean`` otherwise makes Traefik
        # consider the request already satisfied and it never adds the SAN,
        # leaving tenant subdomains on the default self-signed certificate.
        args.extend([
            f"--entrypoints.websecure.http.tls.domains[{index}].main=*.{clean}",
            f"--entrypoints.websecure.http.tls.domains[{index}].sans={clean}",
        ])
    wrapped = {"Job": job}
    return json.dumps(wrapped, indent=2, ensure_ascii=False) if as_json else wrapped


def _http_resolver_args(
    resolver: str, acme_email: str, *, storage: str = "/letsencrypt/acme.json"
) -> List[str]:
    return [
        f"--certificatesresolvers.{resolver}.acme.email={acme_email}",
        f"--certificatesresolvers.{resolver}.acme.storage={storage}",
        f"--certificatesresolvers.{resolver}.acme.httpchallenge=true",
        f"--certificatesresolvers.{resolver}.acme.httpchallenge.entrypoint=web",
    ]


def node_traefik_job_id(node: str) -> str:
    return f"traefik-node-{slugify(node)}"


# Keeps PEM/token handling inside the container's POSIX shell with zero `${...}`
# interpolations so Nomad's variable hook binds the whole script cleanly and
# unsets plaintext secrets from Traefik's process environment after writing to
# Nomad's private `/secrets` tmpfs.
NODE_TRAEFIK_WRAPPER_SCRIPT = (
    "umask 077\n"
    'if [ -n "$LUMA_NOMAD_TOKEN" ]; then\n'
    '  export NOMAD_TOKEN="$LUMA_NOMAD_TOKEN"\n'
    "  unset LUMA_NOMAD_TOKEN\n"
    "fi\n"
    'if [ -n "$LUMA_NOMAD_CACERT_PEM" ]; then\n'
    "  mkdir -p /secrets/nomad-tls\n"
    '  printf \'%s\' "$LUMA_NOMAD_CACERT_PEM" > /secrets/nomad-tls/ca.pem\n'
    '  printf \'%s\' "$LUMA_NOMAD_CERT_PEM" > /secrets/nomad-tls/cert.pem\n'
    '  printf \'%s\' "$LUMA_NOMAD_KEY_PEM" > /secrets/nomad-tls/key.pem\n'
    "  unset LUMA_NOMAD_CACERT_PEM LUMA_NOMAD_CERT_PEM LUMA_NOMAD_KEY_PEM\n"
    "fi\n"
    'exec /entrypoint.sh "$@"'
)


def render_node_traefik_job(
    *,
    node: str,
    image: str,
    acme_email: str,
    cert_resolver: str,
    nomad_addr: str = "http://127.0.0.1:4646",
    registry_auth: Mapping[str, str] | None = None,
    as_json: bool = True,
) -> str | Dict[str, Any]:
    """Render the Traefik that serves ``node-edge`` routes on one node.

    It binds 80/443 on that node only, picks up just the Nomad services tagged
    for the node, and issues certificates over HTTP-01 so no DNS credential is
    ever placed on the node. Metrics stay on loopback like the Manager edge.
    """
    node = str(node).strip()
    if not node:
        raise LumaError("node ingress requires a node name")
    if not acme_email:
        raise LumaError("node ingress requires an ACME email (TRAEFIK_ACME_EMAIL)")
    args = [
        "--providers.nomad=true",
        f"--providers.nomad.endpoint.address={nomad_addr}",
        "--providers.nomad.exposedByDefault=false",
        *_TRAEFIK_NOMAD_POLL_ARGS,
        f"--providers.nomad.prefix={NODE_EDGE_TAG_PREFIX}",
        f"--providers.nomad.constraints=Tag(`{NODE_EDGE_TAG}={node}`)",
        "--accesslog=true",
        "--accesslog.format=json",
        "--accesslog.fields.headers.names.Ali-Real-Client-Ip=keep",
        "--entrypoints.metrics.address=" + TRAEFIK_METRICS_ADDRESS,
        "--metrics.prometheus=true",
        "--metrics.prometheus.entryPoint=metrics",
        "--metrics.prometheus.addRoutersLabels=true",
        "--metrics.prometheus.addServicesLabels=true",
        "--entrypoints.web.address=:80",
        "--entrypoints.websecure.address=:443",
        f"--entrypoints.websecure.transport.respondingTimeouts.readTimeout={_traefik_read_timeout()}",
        "--entrypoints.web.http.redirections.entrypoint.to=websecure",
        "--entrypoints.web.http.redirections.entrypoint.scheme=https",
        f"--entrypoints.websecure.http.tls.certresolver={cert_resolver}",
        *_http_resolver_args(cert_resolver, acme_email),
    ]
    job_id = node_traefik_job_id(node)
    job = {
        "ID": job_id, "Name": job_id, "Type": "service", "Datacenters": ["dc1"],
        "Constraints": [{"LTarget": "${meta.luma_node_name}", "RTarget": node, "Operand": "="}],
        "Update": {"AutoRevert": True, "MinHealthyTime": 5_000_000_000, "HealthyDeadline": 120_000_000_000},
        "TaskGroups": [{
            "Name": "traefik", "Count": 1, "MaxClientDisconnect": 3_600_000_000_000,
            "Networks": [{
                "Mode": "host",
                # Reserving 80/443 makes Nomad refuse a second claimant on the
                # node instead of letting Traefik crash-loop on a bind error.
                "ReservedPorts": [
                    {"Label": "web", "Value": 80},
                    {"Label": "websecure", "Value": 443},
                    {"Label": "metrics", "Value": 8082},
                ],
            }],
            "Tasks": [{
                "Name": "traefik", "Driver": "docker",
                "Config": {
                    "image": image,
                    "network_mode": "host",
                    "args": args,
                    "mount": [
                        {"type": "volume", "target": "/letsencrypt", "source": f"{job_id}_letsencrypt"},
                    ],
                },
                "Env": {"GOMEMLIMIT": "192MiB"},
                "Resources": {"CPU": 200, "MemoryMB": 256},
                "Services": [{
                    "Name": f"{job_id}-health",
                    "Provider": "nomad",
                    "AddressMode": "auto",
                    "Address": "127.0.0.1",
                    "PortLabel": "metrics",
                    "Checks": [{
                        "Name": "traefik-local-metrics",
                        "Type": "http",
                        "Path": "/metrics",
                        "Interval": 15_000_000_000,
                        "Timeout": 5_000_000_000,
                        "CheckRestart": {"Limit": 3, "Grace": 60_000_000_000, "IgnoreWarnings": False},
                    }],
                }],
            }],
        }],
        "Meta": {"luma.managed": "true", "luma.node-edge": node},
    }
    if registry_auth and registry_auth.get("username") and registry_auth.get("password"):
        job["TaskGroups"][0]["Tasks"][0]["Config"]["auth"] = {
            "username": str(registry_auth["username"]),
            "password": str(registry_auth["password"]),
            "server_address": str(registry_auth.get("serveraddress") or registry_auth.get("serverAddress") or ""),
        }
    wrapped = {"Job": job}
    return json.dumps(wrapped, indent=2, ensure_ascii=False) if as_json else wrapped


def render_egress_job(
    *,
    image: str,
    config_dir: str = "/opt/luma/egress-gateway",
    proxy_port: int = 7890,
    as_json: bool = True,
) -> str | Dict[str, Any]:
    """Render the egress (mihomo) proxy job: bridge + static 7890, config bind."""
    job = {
        "ID": "egress", "Name": "egress", "Type": "service", "Datacenters": ["dc1"],
        "Constraints": [{"LTarget": "${meta.egress}", "RTarget": "true", "Operand": "="}],
        "Update": {"AutoRevert": True, "MinHealthyTime": 5_000_000_000, "HealthyDeadline": 120_000_000_000},
        "TaskGroups": [{
            "Name": "egress", "Count": 1, "MaxClientDisconnect": 3_600_000_000_000,
            "Networks": [{"Mode": "bridge", "ReservedPorts": [
                {"Label": "proxy", "Value": int(proxy_port), "To": int(proxy_port), "HostNetwork": "default"}
            ]}],
            "Tasks": [{
                "Name": "mihomo", "Driver": "docker",
                "Config": {
                    "image": image,
                    "ports": ["proxy"],
                    "args": ["-d", "/root/.config/mihomo"],
                    "mount": [{"type": "bind", "target": "/root/.config/mihomo", "source": config_dir}],
                },
                "Resources": {"CPU": 200, "MemoryMB": 256},
            }],
        }],
        "Meta": {"luma.managed": "true"},
    }
    wrapped = {"Job": job}
    return json.dumps(wrapped, indent=2, ensure_ascii=False) if as_json else wrapped


def _resolve_env_value(value: Any, *, secrets: Mapping[str, str] | None = None, resolve_secrets: bool = True) -> str:
    """Substitute ${VAR} references from the caller-supplied secrets mapping.

    The Nomad job Env block is literal, so there is no deploy-time ${VAR}
    substitution layer after registration. Secrets are passed in explicitly by
    the caller (Luma Control builds the merged global+scoped map per deploy);
    render never reads process state, so it is a pure function and safe under
    concurrent deploys.
    """
    if not resolve_secrets:
        return str(value)

    available = secrets or {}

    def repl(m: "re.Match[str]") -> str:
        name = m.group(1)
        v = available.get(name)
        if v is None:
            raise LumaError(f"missing deployment secret: {name}. Run: luma secret set {name}")
        return v

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", repl, str(value))


def _resolve_service_extra_hosts(
    raw_extra_hosts: Any,
    *,
    svc_name: str,
    sibling_names: set[str],
    secrets: Mapping[str, str] | None,
    resolve_secrets: bool,
) -> list[str]:
    field_name = f"compose service {svc_name} extra_hosts"
    if raw_extra_hosts is None:
        return []
    # Validate syntax first before secret interpolation.
    parse_extra_hosts(raw_extra_hosts, field_name=field_name, allow_placeholders=True)
    if isinstance(raw_extra_hosts, Mapping):
        resolved_raw: Any = {
            k: (
                [_resolve_env_value(item, secrets=secrets, resolve_secrets=resolve_secrets) for item in v]
                if isinstance(v, list)
                else _resolve_env_value(v, secrets=secrets, resolve_secrets=resolve_secrets)
            )
            for k, v in raw_extra_hosts.items()
        }
    elif isinstance(raw_extra_hosts, list):
        resolved_raw = [
            _resolve_env_value(entry, secrets=secrets, resolve_secrets=resolve_secrets)
            for entry in raw_extra_hosts
        ]
    else:
        resolved_raw = raw_extra_hosts
    entries = parse_extra_hosts(resolved_raw, field_name=field_name, allow_placeholders=not resolve_secrets)
    for entry in entries:
        host = entry.split(":", 1)[0]
        if host in sibling_names:
            raise LumaError(f"{field_name} cannot override sibling service name: {host}")
    return entries


def _compose_host_network(services: Dict[str, Any], deployment: Any) -> bool:
    """Host networking colocates a Compose group with host listeners such as Traefik.

    Every service in the group must opt in. Mixed bridge/host and any public
    exposure are rejected so a localhost metrics/OTLP listener cannot leak onto
    a published edge port mapping.
    """
    modes: set[str] = set()
    for svc_name, body in services.items():
        if not isinstance(body, dict):
            continue
        mode = str(body.get("network_mode") or "bridge").strip() or "bridge"
        if mode not in {"host", "bridge"}:
            raise LumaError(f"compose service {svc_name} network_mode must be host or bridge")
        modes.add(mode)
        override = deployment.services.get(str(svc_name))
        exposure = override.exposure if override else "none"
        if mode == "host" and exposure != "none":
            raise LumaError("compose network_mode host requires every service exposure: none")
        if mode == "host" and override is not None and override.publish_port:
            raise LumaError("compose network_mode host cannot set publishPort")
    if modes == {"host", "bridge"}:
        raise LumaError("compose services cannot mix network_mode host and bridge")
    return modes == {"host"}


def render_compose_job(
    config: LumaConfig,
    deployment: Any,  # ComposeDeploymentSpec
    *,
    as_json: bool = True,
    registry_auth_resolver: Any | None = None,
    secrets: Mapping[str, str] | None = None,
    resolve_secrets: bool = True,
    egress_proxy_url: str | None = None,
    node_records: Dict[str, Any] | None = None,
    render_storage: bool = True,
    observe_otlp: Mapping[str, str] | None = None,
) -> str | Dict[str, Any]:
    """Render a Luma compose deployment into a single multi-task Nomad job.

    All compose services become tasks in ONE group so they share a network
    namespace (bridge mode). Inter-service references like `tcp(mysql:3306)`
    keep working via per-task extra_hosts that map every service name to
    127.0.0.1 — so the user's docker-compose DSNs need no rewrite. Secrets
    (${VAR}) are resolved from the caller-supplied secrets mapping at render
    time. Named volumes use
    docker mount blocks (never the volumes shorthand). Exposed ports are
    published via group ReservedPorts matching the file-provider routes.

    Each allocation runs on one node (Nomad schedules a group atomically).
    Only a mount-free single-service group may have multiple allocations;
    without a node pin Nomad places them across eligible nodes in the region.
    """
    if getattr(deployment, "slug", "") == OBSERVE_STACK and node_records:
        deployment = pin_observe_placement(deployment, node_records)
    compose = deployment.compose
    services = compose.get("services") if isinstance(compose.get("services"), dict) else {}
    if not services:
        raise LumaError("compose deployment has no services to render")
    replicas = compose_replica_count(compose, deployment.services, deployment.volumes)
    name = deployment.slug

    region = deployment.region
    regions: set[str] = set()
    nodes: set[str] = set()
    for override in deployment.services.values():
        if override.region:
            regions.add(override.region)
        if override.node:
            nodes.add(override.node)
    nodes.update(
        str(volume.local_node)
        for volume in deployment.volumes.values()
        if volume.kind == "local" and volume.local_node
    )
    if len(regions) > 1:
        raise LumaError(
            f"compose deployment {name} pins services to multiple regions {sorted(regions)}; "
            "a Nomad group runs in one region — use separate deployments"
        )
    if regions:
        region = next(iter(regions))
    if len(nodes) > 1:
        raise LumaError(
            f"compose deployment {name} pins services to multiple nodes {sorted(nodes)}; "
            "a Nomad group runs on one node — use separate deployments"
        )
    pinned_node = next(iter(nodes), "")
    if any(volume.kind == "local" for volume in deployment.volumes.values()) and not pinned_node:
        raise LumaError("local volume paths require a deployment node; deploy through Luma Control or set services.<name>.node")
    service_address = _node_service_address(config, pinned_node) if pinned_node else ""
    constraints = [{"LTarget": "${meta.region}", "RTarget": region, "Operand": "="}]
    if nodes:
        constraints.append({"LTarget": "${meta.luma_node_name}", "RTarget": pinned_node, "Operand": "="})

    # service name -> 127.0.0.1 so DSNs referencing sibling service names resolve
    # over the shared group loopback.
    sibling_names = {str(svc) for svc in services.keys()}
    extra_hosts = [f"{svc}:127.0.0.1" for svc in services.keys()]
    host_network = _compose_host_network(services, deployment)
    mac_network = uses_macos_compose_network(deployment, node_records)
    target_has_mac = region_has_mac_node(deployment, node_records)
    dns_by_service = {
        str(svc_name): parse_dns_servers(body.get("dns"), field_name=f"compose service {svc_name} dns")
        for svc_name, body in services.items()
        if isinstance(body, dict)
    }
    extra_hosts_by_service = {
        str(svc_name): _resolve_service_extra_hosts(
            body.get("extra_hosts"),
            svc_name=str(svc_name),
            sibling_names=sibling_names,
            secrets=secrets,
            resolve_secrets=resolve_secrets,
        )
        for svc_name, body in services.items()
        if isinstance(body, dict)
    }
    if mac_network and macos_compose_ports(deployment) and replicas != 1:
        raise LumaError("Mac Compose with published ports requires replicas: 1 on its pinned node")

    reserved_ports: List[Dict[str, Any]] = []
    dynamic_ports: List[Dict[str, Any]] = []
    nomad_services: List[Dict[str, Any]] = []
    tasks: List[Dict[str, Any]] = []
    needs_bridge_network = False

    for svc_name, body in services.items():
        if not isinstance(body, dict):
            raise LumaError(f"compose service {svc_name} must be a mapping")
        image = str(body.get("image") or "")
        if not image:
            raise LumaError(f"compose service {svc_name} requires an image")
        override = deployment.services.get(str(svc_name))
        label = re.sub(r"[^a-zA-Z0-9_]", "_", str(svc_name))
        exposure = override.exposure if override else "none"
        port = override.port if override else None
        publish_port = override.publish_port if override else None
        publish = publish_port or port

        docker_config: Dict[str, Any] = {
            "image": image,
            "extra_hosts": [*extra_hosts, *extra_hosts_by_service[str(svc_name)]],
        }
        if dns_by_service[str(svc_name)] and not mac_network:
            docker_config["dns_servers"] = dns_by_service[str(svc_name)]
        if "read_only" in body:
            if not isinstance(body["read_only"], bool):
                raise LumaError(f"compose service {svc_name} read_only must be a boolean")
            docker_config["readonly_rootfs"] = body["read_only"]
        if mac_network:
            # Docker owns this namespace inside its Linux VM. Service aliases
            # live on its owner and are inherited by every sibling container.
            docker_config.pop("extra_hosts")
            docker_config["network_mode"] = f"container:{NETWORK_CONTAINER}"
        registry_auth = registry_auth_resolver(image) if callable(registry_auth_resolver) else None
        if registry_auth and registry_auth.get("username") and registry_auth.get("password"):
            docker_config["auth"] = {
                "username": str(registry_auth["username"]),
                "password": str(registry_auth["password"]),
                "server_address": str(registry_auth.get("serveraddress") or registry_auth.get("serverAddress") or ""),
            }
        if body.get("entrypoint") is not None:
            docker_config["entrypoint"] = _as_entrypoint(body["entrypoint"], svc_name=str(svc_name))
        if body.get("working_dir") is not None:
            workdir = body["working_dir"]
            if not isinstance(workdir, str) or not workdir.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in workdir):
                raise LumaError(f"compose service {svc_name} working_dir must be a non-empty string")
            docker_config["work_dir"] = workdir.strip()
        if body.get("shm_size") is not None:
            docker_config["shm_size"] = _shm_size_bytes(body["shm_size"], svc_name=str(svc_name))
        if body.get("command") is not None:
            docker_config["args"] = _as_args(body["command"])
        if host_network:
            docker_config["network_mode"] = "host"
        elif port and exposure in {"tcp-relay", "tailscale-relay", *EDGE_EXPOSURES}:
            if exposure in EDGE_EXPOSURES and publish_port is None:
                dynamic_ports.append({"Label": label, "To": int(port), "HostNetwork": "default"})
            else:
                reserved_ports.append({"Label": label, "Value": int(publish), "To": int(port), "HostNetwork": "default"})
            if not mac_network:
                docker_config["ports"] = [label]
        mounts: List[Dict[str, Any]] = []
        for vspec in (body.get("volumes") or []):
            if isinstance(vspec, dict):
                # docker-compose long/expanded volume syntax, e.g.
                #   {type: volume, source: data, target: /var/lib/mysql}
                #   {type: bind, source: /srv/data, target: /etc/app, read_only: true}
                # This is what `docker compose config` emits when normalizing, so
                # a user copying a real compose file routinely hits it. Luma's own
                # compose validation already understands the dict form, so we must
                # too — stringifying and splitting on ':' would mangle it into a
                # nonsensical mount (source/target become dict-repr fragments).
                vtype = str(vspec.get("type") or "").strip().lower()
                src = str(vspec.get("source") or "").strip()
                tgt = str(vspec.get("target") or "").strip()
                if not src:
                    # anonymous volume / tmpfs: no host source to bind, drop it
                    continue
                if not tgt:
                    raise LumaError(
                        f"compose service {svc_name} has an invalid volume mapping "
                        f"(missing target): {vspec!r}"
                    )
                if vtype not in ("volume", "bind"):
                    vtype = "bind" if src[0] in ("/", ".", "~") else "volume"
                mounts.append({
                    "type": vtype,
                    "source": src,
                    "target": tgt,
                    "readonly": bool(vspec.get("read_only")),
                })
                continue
            parts = str(vspec).split(":")
            if len(parts) == 1:
                # docker-compose short syntax: a bare container path is an
                # anonymous volume (e.g. "- /var/lib/mysql"). It has no host
                # source to bind, so it cannot become a Nomad mount; drop it
                # rather than aborting the whole deploy. Only an explicit
                # source:target form with a missing half is malformed.
                continue
            if not parts[0] or not parts[1]:
                raise LumaError(
                    f"compose service {svc_name} has an invalid volume spec "
                    f"(expected source:target): {vspec!r}"
                )
            src, tgt = parts[0], parts[1]
            is_path = src[0] in ("/", ".", "~")
            mounts.append({
                "type": "bind" if is_path else "volume",
                "source": src,
                "target": tgt,
                "readonly": len(parts) > 2 and parts[2] == "ro",
            })
        if mounts:
            for mount in mounts:
                if str(mount.get("type") or "") != "volume":
                    continue
                volume_name = str(mount.get("source") or "")
                volume = deployment.volumes.get(volume_name)
                if volume is None:
                    continue
                if volume.kind == "local" and render_storage:
                    mount["type"] = "bind"
                    mount["source"] = str(volume.local_path or "")
            docker_config["mount"] = mounts
            from .nomad_security import deny_host_root
            deny_host_root({"TaskGroups": [{"Tasks": [{"Config": docker_config}]}]})

        env: Dict[str, str] = {}
        raw_env = body.get("environment")
        if isinstance(raw_env, dict):
            for k, v in raw_env.items():
                env[str(k)] = _resolve_env_value(v, secrets=secrets, resolve_secrets=resolve_secrets)
        elif isinstance(raw_env, list):
            for item in raw_env:
                k, _, v = str(item).partition("=")
                env[k] = _resolve_env_value(v, secrets=secrets, resolve_secrets=resolve_secrets)
        if override and override.proxy and egress_proxy_url:
            # See _app_task: inject the real egress gateway address, never a
            # *.service.consul name (Luma runs no Consul → it never resolves).
            env.setdefault("HTTP_PROXY", egress_proxy_url)
            env.setdefault("HTTPS_PROXY", egress_proxy_url)
        apply_observe_env(
            env,
            stack=name,
            task=str(svc_name),
            region=region,
            observe_otlp=observe_otlp,
        )

        resources = _resource_values((body.get("deploy") or {}).get("resources") or {})

        task: Dict[str, Any] = {"Name": str(svc_name), "Driver": "docker", "Config": docker_config, "Resources": resources}
        if body.get("user") is not None:
            raw_user = body["user"]
            if isinstance(raw_user, bool) or not isinstance(raw_user, (str, int)):
                raise LumaError(f"compose service {svc_name} user must be a string or integer")
            user_value = str(raw_user).strip()
            if not user_value or any(ord(ch) < 32 or ord(ch) == 127 for ch in user_value):
                raise LumaError(f"compose service {svc_name} user must be a non-empty string or integer")
            task["User"] = user_value
        if mac_network and port and exposure in HOST_PORT_EXPOSURES:
            task["Meta"] = {"luma.port-label": label}
        stop_grace_period = body.get("stop_grace_period")
        if stop_grace_period is not None:
            task["KillTimeout"] = _duration_ns(stop_grace_period)
        if env:
            task["Env"] = env
        tasks.append(task)

        health_check = _compose_health_check(body, label, name, str(svc_name))
        if exposure in EDGE_EXPOSURES and override and override.domain and port:
            # Compose service names are only unique inside one stack. Registering
            # every tenant's common `web`/`api` task under that raw name makes
            # Traefik merge unrelated allocations and gives every stack the same
            # router key. Keep the task and port label Compose-compatible, but
            # namespace the discovery service and router by the deployment slug.
            service_id = f"{name}-{slugify(str(svc_name))}"
            service_block = {
                "Name": service_id,
                "PortLabel": label,
                "Provider": "nomad",
                "Tags": [
                    "traefik.enable=true",
                    f"traefik.http.routers.{service_id}.rule=Host(`{override.domain}`)",
                    f"traefik.http.routers.{service_id}.entrypoints={config.entrypoint}",
                    f"traefik.http.routers.{service_id}.tls.certresolver={cert_resolver_for(config, str(override.domain), node_edge=exposure == 'node-edge')}",
                    f"traefik.http.routers.{service_id}.service={service_id}",
                ],
            }
            service_block["Tags"].extend(
                _router_tls_domain_tags(config, service_id, str(override.domain), node_edge=exposure == "node-edge")
            )
            service_block["Tags"].extend(
                redirect_router_tags(config, service_id, str(override.domain), override.redirect_from, service=service_id, except_paths=override.redirect_except, node_edge=exposure == "node-edge")
            )
            if exposure == "node-edge":
                service_block["Tags"] = node_edge_tags(service_block["Tags"], pinned_node)
            if health_check is not None:
                service_block["Checks"] = [health_check]
            _set_edge_service_address(service_block, NOMAD_LOCAL_HOST_SERVICE_ADDRESS if exposure == "node-edge" else service_address)
            nomad_services.append(service_block)
        elif exposure in {"tailscale-relay", "tcp-relay"} and health_check is not None:
            # File-provider relay routes do not need a discovery service, but
            # Nomad still needs one to make the Compose healthcheck part of the
            # deployment gate. Keep it tagless so Traefik cannot publish it.
            nomad_services.append(
                {
                    "Name": f"{name}-{slugify(str(svc_name))}-health",
                    "PortLabel": label,
                    "Provider": "nomad",
                    "Checks": [health_check],
                }
            )
        elif (
            exposure == "none"
            and health_check is not None
            and not host_network
            and not mac_network
            and not target_has_mac
            and (
                len(services) > 1
                or bool(override and override.port)
                or bool(body.get("expose"))
                or bool(body.get("ports"))
            )
        ):
            internal_port = _compose_internal_port(body, override)
            if internal_port is not None:
                port_str = str(internal_port)
                internal_check = {**health_check, "PortLabel": port_str, "AddressMode": "alloc"}
                nomad_services.append(
                    {
                        "Name": f"{name}-{slugify(str(svc_name))}-health",
                        "PortLabel": port_str,
                        "AddressMode": "alloc",
                        "Provider": "nomad",
                        "Checks": [internal_check],
                    }
                )
                needs_bridge_network = True

    if mac_network:
        tasks.extend(macos_compose_network_tasks(
            deployment, config, registry_auth_resolver,
            dns_servers=shared_dns_servers(dns_by_service),
            extra_hosts=shared_extra_hosts(extra_hosts_by_service),
        ))
    group: Dict[str, Any] = {
        "Name": name,
        "Count": replicas,
        "MaxClientDisconnect": 3_600_000_000_000,
        "Tasks": tasks,
    }
    # A bridge Networks block makes Nomad put every task in the group into one
    # shared network namespace (via the pause container). That shared netns is
    # what makes the extra_hosts "service:127.0.0.1" mapping correct — sibling
    # DSNs like tcp(mysql:3306) resolve to the mysql task's loopback. Emit it
    # whenever the group has >1 task (siblings must reach each other) OR a
    # service publishes a port. Without it, an all-exposure:none multi-service
    # stack renders with no Networks block, each task gets its own loopback, and
    # inter-service connections silently fail while the deploy reports healthy.
    if mac_network or (not host_network and (len(tasks) > 1 or reserved_ports or dynamic_ports or needs_bridge_network)):
        # On Mac this only reserves host ports in Nomad. The trusted prestart
        # task publishes them using Docker's wildcard binding inside OrbStack.
        network: Dict[str, Any] = {"Mode": "host" if mac_network else "bridge"}
        if not mac_network:
            dns_servers = shared_dns_servers(dns_by_service)
            if dns_servers:
                # CNI owns resolv.conf for a shared bridge namespace. Docker
                # task-level DNS options are ignored in this network mode.
                network["DNS"] = {"Servers": dns_servers}
                for task in tasks:
                    task["Config"].pop("dns_servers", None)
        if reserved_ports:
            network["ReservedPorts"] = reserved_ports
        if dynamic_ports:
            network["DynamicPorts"] = dynamic_ports
        group["Networks"] = [network]
    if nomad_services:
        group["Services"] = nomad_services
        if any(service.get("Address") == NOMAD_TAILSCALE_SERVICE_ADDRESS for service in nomad_services):
            constraints.append(_tailscale_service_address_constraint())

    job = {
        "ID": name, "Name": name, "Type": "service", "Datacenters": ["dc1"],
        "Constraints": constraints,
        "Update": _compose_update_stanza(
            deployment,
            has_service_checks=any(service.get("Checks") for service in nomad_services),
        ),
        "TaskGroups": [group],
        "Meta": {"luma.managed": "true", "luma.region": region, "luma.compose": "true"},
    }
    wrapped = {"Job": job}
    return json.dumps(wrapped, indent=2, ensure_ascii=False) if as_json else wrapped


def render_control_job(
    *,
    image: str,
    node_name: str,
    allow_auto_revert: bool = True,
    as_json: bool = True,
) -> str | Dict[str, Any]:
    """Render the luma-control infrastructure job (host network, port 8080).

    It mounts the manager's /opt/luma state + docker.sock as host binds (mount
    blocks, NOT the docker `volumes` shorthand; see _apply_volume_mounts for
    why). Pinned to the manager node. Routing is handled separately by the
    Traefik file route. Host networking lets Control reach optional
    luma-observe on 127.0.0.1 without publishing scrape ports. Callers
    performing an incompatible state migration must disable auto-revert so
    Nomad cannot restart the previous image against the migrated state.
    """
    environment = {
        "DOCKER_API_VERSION": "1.44",
        "LUMA_CONTROL_CONFIG": "/opt/luma/luma.yaml",
        "LUMA_CONTROL_STATE_DIR": "/opt/luma/control",
        "LUMA_SECURITY_AUDIT_FILE": "/opt/luma/control/security-audit.jsonl",
    }
    environment.setdefault("LUMA_OBSERVE_URL", "http://127.0.0.1:8428")
    job = {
        "ID": "luma-control",
        "Name": "luma-control",
        "Type": "service",
        "Datacenters": ["dc1"],
        "Constraints": [{"LTarget": "${meta.luma_node_name}", "RTarget": node_name, "Operand": "="}],
        "Update": {
            "AutoRevert": allow_auto_revert,
            "MinHealthyTime": 6_000_000_000,
            "HealthyDeadline": 120_000_000_000,
            "HealthCheck": "checks",
        },
        "TaskGroups": [{
            "Name": "luma-control",
            "Count": 1,
            "MaxClientDisconnect": 3_600_000_000_000,
            "Networks": [{"Mode": "host", "ReservedPorts": [{"Label": "http", "Value": 8080}]}],
            "Services": [{
                "Name": "luma-control",
                "PortLabel": "http",
                "Provider": "nomad",
                "AddressMode": "auto",
                "Address": "127.0.0.1",
                "Checks": [{
                    "Name": "luma-control-health",
                    "Type": "http",
                    "PortLabel": "http",
                    "Path": "/v1/health",
                    "Interval": 10_000_000_000,
                    "Timeout": 2_000_000_000,
                }],
            }],
            "Tasks": [{
                "Name": "luma-control",
                "Driver": "docker",
                "Config": {
                    "image": image,
                    "network_mode": "host",
                    # Keep the complete Luma state tree on one bind mount.  Route
                    # files are staged in /opt/luma/.luma-route-staging and then
                    # renamed into /opt/luma/routes; separate nested bind mounts
                    # make that rename EXDEV and force staging back into the
                    # Traefik-watched directory.
                    "mount": [
                        {"type": "bind", "target": "/opt/luma", "source": "/opt/luma"},
                        {"type": "bind", "target": "/var/run/docker.sock", "source": "/var/run/docker.sock"},
                    ],
                },
                "Env": environment,
                "Resources": {
                    "CPU": CONTROL_CPU_MHZ,
                    "MemoryMB": CONTROL_MEMORY_MB,
                    "MemoryMaxMB": CONTROL_MEMORY_MAX_MB,
                },
            }],
        }],
        "Meta": {"luma.managed": "true"},
    }
    wrapped = {"Job": job}
    return json.dumps(wrapped, indent=2, ensure_ascii=False) if as_json else wrapped


def render_nomad_job(
    config: LumaConfig,
    service: ServiceSpec,
    *,
    datacenter: str = "dc1",
    as_json: bool = True,
    registry_auth: Dict[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
    resolve_secrets: bool = True,
    egress_proxy_url: str | None = None,
    observe_otlp: Mapping[str, str] | None = None,
) -> str | Dict[str, Any]:
    """Render a ServiceSpec to a Nomad job. Returns JSON text (default) or the dict.

    registry_auth, when provided, is the {username, password, serveraddress} dict
    from Luma's managed credential store (registry_auth_for_image). It is injected
    into the app task's docker auth block so Nomad pulls private images.

    egress_proxy_url, when provided and the service has proxy: true, is injected
    as HTTP_PROXY/HTTPS_PROXY. The caller resolves the real gateway address; if
    omitted, no proxy env is set (render has no cluster state to derive it).
    """
    job = _build_job(
        config,
        service,
        datacenter=datacenter,
        registry_auth=registry_auth,
        secrets=secrets,
        resolve_secrets=resolve_secrets,
        egress_proxy_url=egress_proxy_url,
        observe_otlp=observe_otlp,
    )
    wrapped = {"Job": job}
    if as_json:
        return json.dumps(wrapped, indent=2, ensure_ascii=False)
    return wrapped


def _build_job(
    config: LumaConfig,
    service: ServiceSpec,
    *,
    datacenter: str,
    registry_auth: Dict[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
    resolve_secrets: bool = True,
    egress_proxy_url: str | None = None,
    observe_otlp: Mapping[str, str] | None = None,
) -> Dict[str, Any]:
    name = service.slug

    constraints = _constraints(service)

    group: Dict[str, Any] = {
        "Name": name,
        "Count": service.replicas,
        # When a client's heartbeat times out (common for home nodes whose
        # Tailscale path falls back to a slow DERP relay), keep the local
        # allocations RUNNING instead of marking them lost and rescheduling.
        # They reconnect when the link recovers.
        "MaxClientDisconnect": 3_600_000_000_000,  # 1h in ns
    }

    network, port_label = _network(service)
    if network is not None:
        group["Networks"] = [network]

    nomad_service = _service_block(config, service, port_label)
    if nomad_service is not None:
        group["Services"] = [nomad_service]
        if nomad_service.get("Address") == NOMAD_TAILSCALE_SERVICE_ADDRESS:
            constraints.append(_tailscale_service_address_constraint())

    tasks = [_app_task(config, service, port_label, registry_auth=registry_auth, secrets=secrets, resolve_secrets=resolve_secrets, egress_proxy_url=egress_proxy_url, observe_otlp=observe_otlp)]
    sidecar = _cloudflared_task(service, secrets=secrets, resolve_secrets=resolve_secrets)
    if sidecar is not None:
        tasks.append(sidecar)
    group["Tasks"] = tasks
    if network is not None and network.get("Mode") == "bridge" and service.dns.get("servers"):
        network["DNS"] = {"Servers": service.dns["servers"]}
        tasks[0]["Config"].pop("dns_servers", None)

    job: Dict[str, Any] = {
        "ID": name,
        "Name": name,
        "Type": "service",
        "Datacenters": [datacenter],
        "Update": _update_stanza(service, has_service_check=bool(nomad_service and nomad_service.get("Checks"))),
        "TaskGroups": [group],
        "Meta": {"luma.managed": "true", "luma.region": service.region},
    }
    if constraints:
        job["Constraints"] = constraints
    return job


def _update_stanza(service: ServiceSpec, *, has_service_check: bool = False) -> Dict[str, Any]:
    update = {
        "AutoRevert": True,
        "MaxParallel": 1,
        "MinHealthyTime": 5_000_000_000,  # 5s in ns
        "HealthyDeadline": APPLICATION_HEALTHY_DEADLINE_NS,
        "ProgressDeadline": APPLICATION_PROGRESS_DEADLINE_NS,
        "HealthCheck": "checks" if has_service_check else "task_states",
    }
    if _canary_before_promote(service):
        update["Canary"] = 1
        update["AutoPromote"] = True
    return update


def _compose_update_stanza(
    deployment: Any,
    *,
    has_service_checks: bool = False,
) -> Dict[str, Any]:
    update = {
        "AutoRevert": True,
        "MaxParallel": 1,
        "MinHealthyTime": 6_000_000_000,  # 6s in ns
        "HealthyDeadline": APPLICATION_HEALTHY_DEADLINE_NS,
        "ProgressDeadline": APPLICATION_PROGRESS_DEADLINE_NS,
        "HealthCheck": "checks" if has_service_checks else "task_states",
    }
    if _compose_canary_before_promote(deployment):
        update["Canary"] = 1
        update["AutoPromote"] = True
    return update


def _canary_before_promote(service: ServiceSpec) -> bool:
    # Two allocations must never open the same persistent database during a
    # canary rollout. A stateful update stops the old allocation first.
    if service.volumes:
        return False
    if service.replicas != 1:
        return False
    if service.exposure not in EDGE_EXPOSURES:
        return False
    return service.publish_port is None


def _compose_canary_before_promote(deployment: Any) -> bool:
    if compose_replica_count(deployment.compose, deployment.services, deployment.volumes) != 1:
        return False
    has_dynamic_edge = False
    for override in deployment.services.values():
        if override.publish_port is not None:
            return False
        if override.exposure in HOST_PORT_EXPOSURES:
            return False
        if override.exposure in EDGE_EXPOSURES and override.port:
            has_dynamic_edge = True
    if not has_dynamic_edge:
        return False

    services = deployment.compose.get("services") if isinstance(deployment.compose.get("services"), dict) else {}
    for body in services.values():
        if isinstance(body, dict) and body.get("volumes"):
            return False
    return True


def _constraints(service: ServiceSpec) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = [
        {"LTarget": "${meta.region}", "RTarget": service.region, "Operand": "="}
    ]
    if service.node:
        # Pin by node meta (set at agent-config time), stable across restarts.
        out.append({"LTarget": "${meta.luma_node_name}", "RTarget": service.node, "Operand": "="})
    for raw in service.constraints:
        parsed = _parse_user_constraint(raw)
        if parsed:
            out.append(parsed)
    return out


def _parse_user_constraint(raw: str) -> Dict[str, str] | None:
    """Accept a simple 'a == b' / 'a != b' user constraint and translate it."""
    text = str(raw).strip()
    for op_text, operand in (("==", "="), ("!=", "!=")):
        if op_text in text:
            left, right = text.split(op_text, 1)
            left, right = left.strip(), right.strip()
            if not left or not right:
                raise LumaError(f"invalid constraint: {raw!r}")
            # node.labels.X -> ${meta.X} so existing manifests keep working.
            attr = left
            if attr.startswith("node.labels."):
                attr = "${meta." + attr[len("node.labels.") :] + "}"
            return {"LTarget": attr, "RTarget": right, "Operand": operand}
    raise LumaError(f"unsupported constraint syntax (expected '==' or '!='): {raw!r}")


def _network(service: ServiceSpec) -> tuple[Dict[str, Any] | None, str | None]:
    """Return (network_block, port_label).

    Host-port exposures (tailscale-relay / tcp-relay) default to the docker
    driver's host networking (set in _app_task). Required on macOS/OrbStack:
    the agent runs on the Mac host but containers run in OrbStack's Linux VM, so
    any concrete HostIP Nomad fingerprints (a Mac NIC address) does not exist in
    the VM and the published port is unreachable. docker host mode sidesteps
    port mapping: the container uses the VM network stack and OrbStack bridges it
    to every Mac interface, Tailscale included. Trade-off: no port remapping, so
    the container's real port is exposed and two services on one node must use
    distinct real ports.

    On Linux nodes, manifests can opt into real port mapping by setting
    publishPort. That renders a bridge network with a ReservedPort mapping
    publishPort -> port.

    Edge services keep a Nomad-managed port for Traefik nomad-provider discovery.
    """
    if service.exposure in HOST_PORT_EXPOSURES:
        if service.publish_port:
            if not service.port:
                raise LumaError(f"{service.exposure} requires port")
            label = "tcp" if service.exposure == "tcp-relay" else "http"
            net = {
                "Mode": "bridge",
                "ReservedPorts": [
                    {
                        "Label": label,
                        "Value": int(service.publish_port),
                        "To": int(service.port),
                        "HostNetwork": "default",
                    }
                ],
            }
            return net, label
        # No Nomad network block; _app_task sets docker network_mode=host.
        return None, None
    if service.exposure in EDGE_EXPOSURES:
        if not service.port:
            raise LumaError(f"{service.exposure} requires port")
        if service.publish_port:
            net = {
                "Mode": "bridge",
                "ReservedPorts": [
                    {
                        "Label": "http",
                        "Value": int(service.publish_port),
                        "To": int(service.port),
                        "HostNetwork": "default",
                    }
                ],
            }
        else:
            # Keep public edge services in an allocation network namespace and
            # let Nomad's CNI portmap expose the scheduler-assigned host port.
            # Traefik may reach that port through the node's Tailscale address;
            # Docker's host-mode port binding can instead attach only to the
            # provider-private/default host address and produce a 502 even
            # while the container is healthy. Compose edge services already
            # use this bridge/CNI path, so single-service rendering must match.
            net = {"Mode": "bridge", "DynamicPorts": [{"Label": "http", "To": int(service.port)}]}
        return net, "http"
    # none / cloudflare-tunnel: only add a port if the manifest declares one.
    if service.port:
        if service.publish_port:
            # Fixed host port for internal services that must be reachable at a
            # known address (e.g. an in-cluster registry pulled by other nodes).
            net = {
                "Mode": "bridge",
                "ReservedPorts": [
                    {
                        "Label": "http",
                        "Value": int(service.publish_port),
                        "To": int(service.port),
                        "HostNetwork": "default",
                    }
                ],
            }
            return net, "http"
        net = {"Mode": "host", "DynamicPorts": [{"Label": "http", "To": int(service.port)}]}
        return net, "http"
    return None, None


def _service_block(config: LumaConfig, service: ServiceSpec, port_label: str | None) -> Dict[str, Any] | None:
    if not uses_traefik_tags(service):
        return None
    if port_label is None:
        return None
    name = service.slug
    node_edge = service.exposure == "node-edge"
    tags = [
        "traefik.enable=true",
        f"traefik.http.routers.{name}.rule=Host(`{service.domain}`)",
        f"traefik.http.routers.{name}.entrypoints={config.entrypoint}",
        f"traefik.http.routers.{name}.tls.certresolver={cert_resolver_for(config, str(service.domain), node_edge=node_edge)}",
    ]
    tags.extend(_router_tls_domain_tags(config, name, str(service.domain), node_edge=node_edge))
    tags.extend(redirect_router_tags(config, name, str(service.domain), service.redirect_from, service=name, except_paths=service.redirect_except, node_edge=node_edge))
    validate_service_labels(list(service.labels), name)
    tags.extend(str(t) for t in service.labels)
    if node_edge:
        tags = node_edge_tags(tags, str(service.node))
    block: Dict[str, Any] = {
        "Name": name,
        "PortLabel": port_label,
        "Provider": "nomad",
        "Tags": tags,
    }
    if node_edge:
        # Traefik runs on the same host as the allocation.
        _set_edge_service_address(block, NOMAD_LOCAL_HOST_SERVICE_ADDRESS)
    else:
        _set_edge_service_address(block, _node_service_address(config, service.node or ""))
    check = _health_check(service, port_label)
    if check is not None:
        block["Checks"] = [check]
    return block


def _hosts_rule(hosts: List[str]) -> str:
    return " || ".join(f"Host(`{host}`)" for host in hosts)


def _path_rule(path: str) -> str:
    return f"PathPrefix(`{path[:-1]}`)" if path.endswith("*") else f"Path(`{path}`)"


def redirect_routes(name: str, primary: str, hosts: List[str], except_paths: List[str] = ()) -> Dict[str, Dict[str, Any]]:
    """Traefik routers/middleware for ``redirectFrom`` hosts.

    GET and HEAD get a permanent redirect to the primary domain with path and
    query kept. Every other method (payment callbacks, webhooks, form posts
    already in flight) reaches the service unchanged, because most senders do
    not follow redirects for POST. ``except_paths`` are served directly for
    every method too, for clients that drop credentials on cross-host redirects.
    """
    if not hosts:
        return {}
    hosts_rule = _hosts_rule(hosts)
    excluded = ""
    if except_paths:
        excluded = " && !(" + " || ".join(_path_rule(path) for path in except_paths) + ")"
    return {
        "routers": {
            f"{name}-redirect": {
                "rule": f"({hosts_rule}) && (Method(`GET`) || Method(`HEAD`)){excluded}",
                "priority": 200,
                "middlewares": [f"{name}-to-primary"],
            },
            f"{name}-alias": {"rule": hosts_rule, "priority": 100},
        },
        "middlewares": {
            f"{name}-to-primary": {
                "redirectRegex": {
                    "regex": "^https?://[^/]+(.*)$",
                    "replacement": f"https://{primary}$1",
                    "permanent": True,
                }
            }
        },
    }


def group_redirect_hosts(
    config: LumaConfig, hosts: List[str], *, node_edge: bool = False
) -> List[tuple[str, List[str]]]:
    """Group redirectFrom hosts by (certResolver, wildcard domain tags), preserving order."""
    grouped: Dict[tuple[str, tuple[str, ...]], tuple[str, List[str]]] = {}
    for host in hosts:
        resolver = cert_resolver_for(config, host, node_edge=node_edge)
        tls_domains = tuple(_router_tls_domain_tags(config, "_probe", host, node_edge=node_edge))
        key = (resolver, tls_domains)
        if key not in grouped:
            grouped[key] = (resolver, [])
        grouped[key][1].append(host)
    return list(grouped.values())


def redirect_router_tags(
    config: LumaConfig, name: str, primary: str, hosts: List[str], *, service: str, except_paths: List[str] = (), node_edge: bool = False
) -> List[str]:
    if not hosts:
        return []
    groups = group_redirect_hosts(config, list(hosts), node_edge=node_edge)
    middleware_name = f"{name}-to-primary"
    tags: List[str] = []
    middleware_spec: Dict[str, Any] | None = None
    for idx, (resolver, group_hosts) in enumerate(groups):
        group_name = name if idx == 0 else f"{name}-z{idx}"
        routes = redirect_routes(group_name, primary, group_hosts, list(except_paths))
        if middleware_spec is None and routes.get("middlewares"):
            middleware_spec = routes["middlewares"].get(f"{group_name}-to-primary")
        for router, spec in routes["routers"].items():
            prefix = f"traefik.http.routers.{router}"
            tags.extend([
                f"{prefix}.rule={spec['rule']}",
                f"{prefix}.priority={spec['priority']}",
                f"{prefix}.entrypoints={config.entrypoint}",
                f"{prefix}.tls.certresolver={resolver}",
                f"{prefix}.service={service}",
            ])
            if spec.get("middlewares"):
                tags.append(f"{prefix}.middlewares={middleware_name}")
            tags.extend(_router_tls_domain_tags(config, router, group_hosts[0], node_edge=node_edge))
    if middleware_spec is not None:
        prefix = f"traefik.http.middlewares.{middleware_name}.redirectregex"
        regex = middleware_spec["redirectRegex"]
        tags.extend([
            f"{prefix}.regex={regex['regex']}",
            f"{prefix}.replacement={regex['replacement']}",
            f"{prefix}.permanent=true",
        ])
    return tags


def _router_tls_domain_tags(
    config: LumaConfig, router_name: str, hostname: str, *, node_edge: bool = False
) -> List[str]:
    """Bind generated host routes to the configured reusable wildcard cert."""

    if node_edge:
        # The node's Traefik validates over HTTP-01 and cannot issue wildcards.
        return []
    clean_host = str(hostname or "").strip().lower().strip(".")
    for configured in config.acme_domains:
        domain = str(configured).strip().lower().strip(".")
        if not domain or not (
            clean_host == domain or clean_host.endswith(f".{domain}")
        ):
            continue
        return [
            f"traefik.http.routers.{router_name}.tls.domains[0].main=*.{domain}",
            f"traefik.http.routers.{router_name}.tls.domains[0].sans={domain}",
        ]
    return []


def _set_edge_service_address(block: Dict[str, Any], address: str) -> None:
    # A scheduled node's default host address may be a provider-private LAN IP
    # (for example 10.0.0.10 on Tencent), which the manager-side Traefik cannot
    # reach. Pinned nodes can use their resolved configured address; otherwise
    # interpolate the Tailscale address published by every Luma Nomad client.
    if address == NOMAD_LOCAL_HOST_SERVICE_ADDRESS:
        # Traefik and the workload share the manager host. Let Nomad advertise
        # the actual host-network address bound to the dynamic port; overriding
        # it with the manager's Tailscale address produces a guaranteed 502
        # when the port binds to a provider/bridge host-network address.
        block.pop("Address", None)
        block["AddressMode"] = "host"
        return
    block["Address"] = address or NOMAD_TAILSCALE_SERVICE_ADDRESS
    block.pop("AddressMode", None)


def _tailscale_service_address_constraint() -> Dict[str, str]:
    # Fail closed on legacy nodes that have not received the metadata migration
    # yet: an unscheduled app is diagnosable, while a "running" app routed to an
    # unreachable private IP is a false success.
    return {"LTarget": NOMAD_TAILSCALE_SERVICE_ADDRESS, "Operand": "is_set"}


def _node_service_address(config: LumaConfig, node_name: str) -> str:
    if not node_name:
        return ""
    node = config.nodes.get(node_name)
    if node is None:
        return ""
    raw = node.raw or {}
    if bool(raw.get("lumaLocalIngress") or raw.get("localIngress")):
        return NOMAD_LOCAL_HOST_SERVICE_ADDRESS
    for key in ("tailscaleIP", "tailscaleIp", "tailscaleName", "advertiseAddr"):
        value = _clean_service_address(raw.get(key))
        if value:
            return value
    return _clean_service_address(node.public_ip)


def _clean_service_address(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" in text:
        parsed = urllib.parse.urlparse(text)
        text = parsed.netloc or parsed.path
    if text.startswith("[") and "]" in text:
        return text[1:text.index("]")]
    if text.count(":") == 1:
        host, port = text.rsplit(":", 1)
        if port.isdigit():
            return host
    return text


def _health_check(service: ServiceSpec, port_label: str) -> Dict[str, Any] | None:
    hc = service.healthcheck or {}
    if not hc:
        return None
    test = hc.get("test")
    interval = _duration_ns(hc.get("interval", "30s"))
    timeout = _duration_ns(hc.get("timeout", "5s"))
    if isinstance(test, list) and test and test[0] in {"CMD", "CMD-SHELL"}:
        args = test[1:]
        url = _healthcheck_url(args)
        if url:
            parsed = urllib.parse.urlparse(url)
            return {
                "Type": "http",
                "Name": f"{service.slug}-health",
                "PortLabel": port_label,
                "Path": parsed.path or "/",
                "Interval": interval,
                "Timeout": timeout,
            }
    return {
        "Type": "tcp",
        "Name": f"{service.slug}-alive",
        "PortLabel": port_label,
        "Interval": interval,
        "Timeout": timeout,
    }


def _compose_health_check(
    body: Mapping[str, Any],
    port_label: str,
    deployment_name: str,
    service_name: str,
) -> Dict[str, Any] | None:
    """Translate a public Compose healthcheck into a Nomad service check.

    Nomad does not consume Docker/Compose healthchecks from the Docker driver.
    Without an explicit service check it marks an allocation healthy as soon as
    the container process exists, even while the application is still running
    migrations or waiting for its database. Public services already have a
    mapped group port, so they can be checked without exposing any extra port.
    """
    healthcheck = body.get("healthcheck")
    if not isinstance(healthcheck, Mapping) or healthcheck.get("disable") is True:
        return None
    test = healthcheck.get("test")
    if isinstance(test, str):
        cleaned = test.strip()
        if not cleaned or cleaned.upper() == "NONE":
            return None
        test = ["CMD-SHELL", cleaned]
    if not isinstance(test, list) or not test or str(test[0]).upper() == "NONE":
        return None
    name = f"{deployment_name}-{slugify(service_name)}"
    base = {
        "Name": f"{name}-health",
        "PortLabel": port_label,
        "Interval": _duration_ns(healthcheck.get("interval", "30s")),
        "Timeout": _duration_ns(healthcheck.get("timeout", "5s")),
    }
    url = _healthcheck_url(test[1:] if str(test[0]).upper() in {"CMD", "CMD-SHELL"} else test)
    if url:
        parsed = urllib.parse.urlparse(url)
        return {
            **base,
            "Type": "http",
            "Path": parsed.path or "/",
        }
    return {**base, "Type": "tcp"}


def _healthcheck_url(args: List[Any]) -> str:
    text = " ".join(str(arg) for arg in args)
    match = re.search(r"https?://[^'\"\s)]+", text)
    return match.group(0) if match else ""


def _valid_port(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if 1 <= parsed <= 65535 else None


def _compose_internal_port(body: Mapping[str, Any], override: Any) -> int | None:
    """Resolve a known container port for an internal (exposure: none) healthcheck."""
    if override is not None and getattr(override, "port", None) is not None:
        port = _valid_port(override.port)
        if port is not None:
            return port
    healthcheck = body.get("healthcheck")
    if isinstance(healthcheck, Mapping):
        test = healthcheck.get("test")
        args: List[Any] = []
        if isinstance(test, str) and test.strip():
            args = [test.strip()]
        elif isinstance(test, list) and test:
            args = test[1:] if str(test[0]).upper() in {"CMD", "CMD-SHELL"} else test
        url = _healthcheck_url(args)
        if url:
            parsed = urllib.parse.urlparse(url)
            try:
                url_port = parsed.port
            except ValueError:
                url_port = None
            if url_port is not None:
                return int(url_port)
            if parsed.scheme == "http":
                return 80
            if parsed.scheme == "https":
                return 443
    for entry in body.get("expose") or []:
        raw = str(entry).strip().split("/", 1)[0]
        port = _valid_port(raw)
        if port is not None:
            return port
    for entry in body.get("ports") or []:
        if isinstance(entry, Mapping):
            port = _valid_port(entry.get("target"))
            if port is not None:
                return port
            continue
        raw = str(entry).strip().split("/", 1)[0]
        target = raw.rsplit(":", 1)[-1]
        port = _valid_port(target)
        if port is not None:
            return port
    return None


def _app_task(
    config: LumaConfig,
    service: ServiceSpec,
    port_label: str | None,
    *,
    registry_auth: Dict[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
    resolve_secrets: bool = True,
    egress_proxy_url: str | None = None,
    observe_otlp: Mapping[str, str] | None = None,
) -> Dict[str, Any]:
    docker_config: Dict[str, Any] = {"image": service.image}
    if service.dns.get("servers"):
        docker_config["dns_servers"] = service.dns["servers"]
    if registry_auth and registry_auth.get("username") and registry_auth.get("password"):
        # Pull private images with Luma's managed credentials.
        docker_config["auth"] = {
            "username": str(registry_auth["username"]),
            "password": str(registry_auth["password"]),
            "server_address": str(registry_auth.get("serveraddress") or registry_auth.get("serverAddress") or ""),
        }
    if service.exposure in HOST_PORT_EXPOSURES and port_label is None:
        # docker host networking: the container uses the client's network stack
        # directly and exposes its real listen port. The only mode that works on
        # macOS/OrbStack (see _network). The file-provider route must target the
        # container's real port (service.port), not a remapped publishPort.
        docker_config["network_mode"] = "host"
    elif port_label is not None:
        docker_config["ports"] = [port_label]
    if service.command is not None:
        docker_config["args"] = _as_args(service.command)
    _apply_volume_mounts(docker_config, service)
    from .nomad_security import deny_host_root
    deny_host_root({"TaskGroups": [{"Tasks": [{"Config": docker_config}]}]})

    env = {str(k): _resolve_env_value(v, secrets=secrets, resolve_secrets=resolve_secrets) for k, v in service.environment.items()}
    if service.proxy and egress_proxy_url:
        # Runtime egress proxy: route the container's outbound HTTP/HTTPS through
        # the egress (mihomo) gateway. The caller (Control) resolves the real
        # gateway address (http://<manager>:7890) since render has no cluster
        # state. We do NOT inject a *.service.consul name — Luma runs no Consul,
        # so that name never resolves and every proxied request fails silently.
        env.setdefault("HTTP_PROXY", egress_proxy_url)
        env.setdefault("HTTPS_PROXY", egress_proxy_url)
    apply_observe_env(
        env,
        stack=service.slug,
        task=service.slug,
        region=service.region,
        observe_otlp=observe_otlp,
    )

    task: Dict[str, Any] = {
        "Name": service.slug,
        "Driver": "docker",
        "Config": docker_config,
        "Resources": _resources(service),
    }
    if env:
        task["Env"] = env
    return task


def _cloudflared_task(service: ServiceSpec, *, secrets: Mapping[str, str] | None = None, resolve_secrets: bool = True) -> Dict[str, Any] | None:
    if service.exposure != "cloudflare-tunnel":
        return None
    token_env = service.tunnel.get("tokenEnv", "CLOUDFLARE_TUNNEL_TOKEN")
    return {
        "Name": "cloudflared",
        "Driver": "docker",
        "Config": {
            "image": CLOUDFLARED_IMAGE,
            "args": ["tunnel", "--no-autoupdate", "run"],
        },
        "Env": {"TUNNEL_TOKEN": _resolve_env_value("${" + token_env + "}", secrets=secrets, resolve_secrets=resolve_secrets)},
        "Resources": {"CPU": DEFAULT_CPU_MHZ, "MemoryMB": 128},
    }


def _apply_volume_mounts(docker_config: Dict[str, Any], service: ServiceSpec) -> None:
    """Map manifest volumes onto the docker driver's `mount` blocks.

    CRITICAL: use `mount` blocks (type=volume/bind), NOT the docker driver's
    `volumes` shorthand. Nomad interprets a "name:/path" entry in `volumes` as a
    path RELATIVE TO THE ALLOC DIR and bind-mounts an empty alloc subdirectory —
    so a service silently runs on EMPTY DATA while the real named volume sits
    untouched. (This bit us hard during migration: mysql/gitea came up on empty
    schemas.) `mount{type=volume,source=name}` attaches the actual named volume.
    Requires `plugin "docker" { config { volumes { enabled = true } } }` on the
    client (set by luma node join / render_agent_config).
    """
    if not service.volumes:
        return
    mounts: List[Dict[str, Any]] = []
    for spec in service.volumes:
        parts = str(spec).split(":")
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise LumaError(f"invalid volume spec (expected source:target): {spec!r}")
        source, target = parts[0], parts[1]
        readonly = len(parts) > 2 and parts[2] == "ro"
        # A leading / . or ~ means a host path -> bind mount; otherwise a named volume.
        is_path = source[0] in ("/", ".", "~")
        mounts.append({
            "type": "bind" if is_path else "volume",
            "target": target,
            "source": source,
            "readonly": readonly,
        })
    docker_config["mount"] = mounts


def _resources(service: ServiceSpec) -> Dict[str, Any]:
    return _resource_values(service.resources or {})


def _resource_values(res: Mapping[str, Any]) -> Dict[str, Any]:
    """CPU is a scheduling share; memory has separate reservation and ceiling.

    Legacy limits.cpus is validated but not used as either a reservation or a
    fictitious hard ceiling. Deployment progress explicitly warns about it.
    """
    if not isinstance(res, Mapping):
        raise LumaError("resources must be a mapping")
    limits = res.get("limits") or {}
    reservations = res.get("reservations") or {}
    if not isinstance(limits, Mapping) or not isinstance(reservations, Mapping):
        raise LumaError("resources limits and reservations must be mappings")
    if limits.get("cpus") is not None:
        _cpu_mhz(limits["cpus"])
    cpu = _cpu_mhz(reservations["cpus"]) if reservations.get("cpus") is not None else DEFAULT_CPU_MHZ
    memory_limit = _memory_mb(limits["memory"]) if limits.get("memory") is not None else None
    memory = (_memory_mb(reservations["memory"]) if reservations.get("memory") is not None
              else min(DEFAULT_MEMORY_MB, memory_limit) if memory_limit is not None else DEFAULT_MEMORY_MB)
    if memory_limit is not None and memory > memory_limit:
        raise LumaError("resources.reservations.memory must not exceed resources.limits.memory")
    result = {"CPU": cpu, "MemoryMB": memory}
    if memory_limit is not None:
        result["MemoryMaxMB"] = memory_limit
    return result


def resource_policy_warnings(res: Mapping[str, Any]) -> list[str]:
    resources = _resource_values(res)
    if (res.get("limits") or {}).get("cpus") is None:
        return []
    return [
        "limits.cpus is not enforced: Luma uses elastic CPU sharing, not an independent CPU hard limit; "
        f"scheduling reservation is {resources['CPU']} MHz. "
        "Set reservations.cpus for the scheduling share and remove limits.cpus."
    ]


def _cpu_mhz(value: Any) -> int:
    try:
        cpus = float(value)
    except (TypeError, ValueError) as exc:
        raise LumaError(
            f"invalid resources.cpus value {value!r}: expected a number of CPU cores (e.g. 0.5, 2)"
        ) from exc
    if isinstance(value, bool) or not math.isfinite(cpus) or cpus <= 0:
        raise LumaError(f"invalid resources.cpus value {value!r}: must be greater than 0")
    return max(1, round(cpus * 1000))


def _memory_mb(value: Any) -> int:
    text = str(value).strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGkmg]?)([Ii]?)[Bb]?", text)
    if not m:
        raise LumaError(f"cannot parse memory value: {value!r}")
    num = float(m.group(1))
    if not math.isfinite(num) or num <= 0:
        raise LumaError("resources.memory must be greater than 0")
    unit = m.group(2).upper()
    factor = {"": 1 / (1024 * 1024), "K": 1 / 1024, "M": 1.0, "G": 1024.0}[unit]
    return max(1, round(num * factor))


def _duration_ns(value: Any) -> int:
    text = str(value).strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(ns|us|ms|s|m|h)?", text)
    if not m:
        raise LumaError(f"cannot parse duration: {value!r}")
    num = float(m.group(1))
    unit = m.group(2) or "s"
    factor = {"ns": 1, "us": 1_000, "ms": 1_000_000, "s": 1_000_000_000,
              "m": 60_000_000_000, "h": 3_600_000_000_000}[unit]
    return int(num * factor)


def _as_args(command: Any) -> List[str]:
    if isinstance(command, list):
        return [str(c) for c in command]
    # A shell string -> run via sh -c so quoting behaves like Compose.
    return ["sh", "-c", str(command)]


def _as_entrypoint(entrypoint: Any, *, svc_name: str) -> List[str]:
    if isinstance(entrypoint, list):
        return [str(item) for item in entrypoint]
    if isinstance(entrypoint, str):
        try:
            parts = shlex.split(entrypoint)
        except ValueError as exc:
            raise LumaError(f"compose service {svc_name} has invalid entrypoint: {exc}") from exc
        if not parts:
            raise LumaError(f"compose service {svc_name} entrypoint cannot be empty")
        return parts
    raise LumaError(f"compose service {svc_name} entrypoint must be a string or list")


def _shm_size_bytes(value: Any, *, svc_name: str) -> int:
    if isinstance(value, bool):
        raise LumaError(f"compose service {svc_name} has invalid shm_size: {value!r}")
    if isinstance(value, int):
        if value <= 0:
            raise LumaError(f"compose service {svc_name} shm_size must be greater than 0")
        return value
    text = str(value).strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGkmg]?)([Ii]?)[Bb]?", text)
    if not m:
        raise LumaError(f"compose service {svc_name} cannot parse shm_size value: {value!r}")
    num = float(m.group(1))
    if not math.isfinite(num) or num <= 0:
        raise LumaError(f"compose service {svc_name} shm_size must be greater than 0")
    unit = m.group(2).upper()
    factor = {"": 1, "K": 1024, "M": 1024 * 1024, "G": 1024 * 1024 * 1024}[unit]
    return max(1, round(num * factor))
