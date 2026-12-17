from __future__ import annotations

import base64
import binascii
import json
import ipaddress
import os
import re
import secrets
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Union

from . import __version__
from .config import LumaConfig, NodeConfig
from .cloudflare import sync_control_dns
from .disk_hygiene import (
    DEFAULT_JOURNALD_MAX_USE,
    JOURNALD_DROPIN_PATH,
    journald_limit_script,
    journald_max_use_value,
    parse_journald_limit_state,
)
from .egress import configured_dns_servers, ensure_mihomo_direct_domains, minimal_mihomo_config_from_url
from .errors import LumaError
from .image_versions import DEFAULT_EGRESS_IMAGE, default_control_image
from .io import dump_yaml, load_yaml
from .local import LocalExecutor
from .profiles import Profile
from .registry import image_uses_mutable_latest_tag, registry_host_from_image
from .remote import RemoteExecutor
from .nomad_security import nomad_token


ROOT = "/opt/luma"
TRAEFIK_DNS_TOKEN_FILE = f"{ROOT}/traefik/cloudflare-dns-token"
DEFAULT_TRAEFIK_IMAGE = "traefik:v3.6"
DEFAULT_CONTROL_IMAGE = default_control_image(__version__)
CONTROL_IMAGE_PULL_RETRY_DELAYS = (2, 4, 8, 12, 20)
EGRESS_PROXY_URL = "http://127.0.0.1:7890"
EGRESS_NO_PROXY = (
    "localhost,127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,"
    "docker.1panel.live,docker.m.daocloud.io,docker.1ms.run,"
    ".aliyuncs.com,.myqcloud.com,.volces.com,.myhuaweicloud.com"
)
DEFAULT_EGRESS_PULL_REGISTRIES = {
    "docker.io",
    "registry-1.docker.io",
    "index.docker.io",
    "ghcr.io",
    "quay.io",
    "gcr.io",
    "k8s.gcr.io",
    "registry.k8s.io",
    "mcr.microsoft.com",
    "public.ecr.aws",
    "nvcr.io",
}
Progress = Callable[[str], None]


def _emit(emit: Progress | None, message: str) -> None:
    if emit:
        emit(message)


def _step(results: list[str], emit: Progress | None, title: str, action: Callable[[], str | list[str]], *, fix: str | None = None) -> None:
    _emit(emit, f"[start] {title}")
    try:
        output = action()
    except Exception as exc:
        # Emit the cause, not just the step title: otherwise the deploy event
        # stream records that a step failed but gives no way to tell why.
        detail = str(exc).strip()
        _emit(emit, f"[fail] {title}" + (f": {detail}" if detail else ""))
        if fix:
            _emit(emit, f"  Fix: {fix}")
        raise
    lines = output if isinstance(output, list) else [output]
    for line in lines:
        results.append(line)
        _emit(emit, f"[ok] {line}")


Executor = Union[RemoteExecutor, LocalExecutor]


def _apply_docker_mirror(image: str, mirror: str) -> str:
    raw_mirror = str(mirror or "").strip(" ")
    if not raw_mirror:
        return image
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_mirror):
        raise LumaError(f"invalid Docker mirror value: {mirror!r}")
    cleaned = re.sub(r"^https?://", "", raw_mirror, flags=re.IGNORECASE).rstrip("/")
    if not cleaned:
        return image
    if "/" not in image:
        return f"{cleaned}/library/{image}"
    if image.count("/") == 1:
        first, _rest = image.split("/", 1)
        if "." not in first and ":" not in first and first.lower() != "localhost":
            return f"{cleaned}/{image}"
    return image


def _core_image(config: LumaConfig, key: str, env_name: str, default: str) -> str:
    images = config.defaults.get("images") or {}
    if isinstance(images, dict) and images.get(key):
        return str(images[key])
    env_value = (os.environ.get(env_name) or "").strip()
    if env_value:
        return env_value
    mirror_raw = images.get("dockerMirror") if isinstance(images, dict) else ""
    mirror = str(mirror_raw or os.environ.get("LUMA_DOCKER_MIRROR") or "").strip()
    return _apply_docker_mirror(default, mirror)


def _egress_image(config: LumaConfig) -> str:
    return _core_image(
        config,
        "egressGateway",
        "LUMA_EGRESS_IMAGE",
        DEFAULT_EGRESS_IMAGE,
    )


def _traefik_image(config: LumaConfig) -> str:
    return _core_image(config, "traefik", "LUMA_TRAEFIK_IMAGE", DEFAULT_TRAEFIK_IMAGE)


def _traefik_ports(config: LumaConfig) -> tuple[int, int]:
    ports = config.defaults.get("ports") or {}
    if not isinstance(ports, dict):
        ports = {}
    http_port = int(ports.get("traefikHttp") or ports.get("http") or 80)
    https_port = int(ports.get("traefikHttps") or ports.get("https") or 443)
    return http_port, https_port


def _manager_http_cert_resolver(config: LumaConfig, state: Mapping[str, object] | None = None) -> str:
    """Return the Manager edge's HTTP-01 ACME resolver.

    Always register it when the cluster uses Cloudflare DNS-01 so adding an
    Alibaba Cloud DNS, DNSPod, or secondary Cloudflare zone via Control works
    immediately without modifying the Manager's immutable system job at runtime.
    """
    _ = state
    return config.http_cert_resolver


def _acme_email(config: LumaConfig) -> str:
    dns = config.dns
    zone = str(dns.get("zone") or "").strip()
    return (
        os.environ.get("TRAEFIK_ACME_EMAIL")
        or str(config.defaults.get("acmeEmail") or "").strip()
        or str(dns.get("acmeEmail") or "").strip()
        or (f"admin@{zone}" if zone and zone != "example.com" else "admin@example.com")
    )


def _install_traefik_dns_secret(
    remote: Executor,
    config: LumaConfig,
    *,
    state: Mapping[str, object] | None = None,
) -> str:
    provider = config.acme_dns_provider
    if not provider:
        return "Traefik ACME uses HTTP-01"
    if provider != "cloudflare":
        return f"Traefik ACME DNS provider is externally managed: {provider}"
    token_env = str(config.dns.get("apiTokenEnv") or "CLOUDFLARE_API_TOKEN")
    persisted = state.get("secrets") if isinstance(state, Mapping) else None
    persisted_token = persisted.get(token_env) if isinstance(persisted, Mapping) else None
    token = str(os.environ.get(token_env) or persisted_token or "").strip()
    if not token:
        raise LumaError(f"missing Cloudflare API token env var for Traefik DNS-01: {token_env}")
    remote.sudo_input(shlex.join([sys.executable, "-m", "luma.secret_storage", "store-credential", TRAEFIK_DNS_TOKEN_FILE]), token + "\n")
    return "Traefik Cloudflare DNS-01 secret installed"


def _control_image(config: LumaConfig) -> str:
    return _core_image(
        config,
        "lumaControl",
        "LUMA_CONTROL_IMAGE",
        DEFAULT_CONTROL_IMAGE,
    )


def _pull_image(remote: Executor, image: str) -> str:
    exists = _last_command_value(_docker(remote, f"docker image inspect {shlex.quote(image)} >/dev/null 2>&1 && echo yes || echo no"))
    if exists == "yes":
        return f"Image already present: {image}"
    _docker(remote, f"docker pull {shlex.quote(image)}")
    return f"Image pulled: {image}"


def deploy_control_stack(
    remote: Executor,
    config: LumaConfig,
    domain: str,
    *,
    emit: Progress | None = None,
    require_pull_egress: bool = True,
    node_name: str | None = None,
    control_image_prepared: bool = False,
    allow_auto_revert: bool = True,
) -> list[str]:
    results: list[str] = []
    engine = str(config.defaults.get("engine") or "nomad")
    image = _control_image(config)
    if not control_image_prepared:
        if require_pull_egress and _control_image_pull_requires_egress(image):
            _step(results, emit, "Ensure control image pull egress", lambda: _ensure_control_image_pull_egress(remote, image))
        _step(results, emit, "Pull Luma control image", lambda: _ensure_control_image(remote, image))
    deploy_image = image
    if image_uses_mutable_latest_tag(image):
        resolved: dict[str, str] = {}

        def resolve_digest() -> str:
            digest = _control_image_repo_digest(remote, image)
            resolved["image"] = digest
            return f"Control image digest resolved: {digest}"

        _step(results, emit, "Resolve Luma control image digest", resolve_digest)
        deploy_image = resolved["image"]

    if engine != "nomad":
        raise LumaError("Nomad is the only supported deployment engine")

    from .nomad_render import render_control_job

    node = node_name or local_host_name()
    job_json = render_control_job(
        image=deploy_image,
        node_name=node,
        allow_auto_revert=allow_auto_revert,
    )
    _step(results, emit, "Check Nomad tmpfs compatibility", lambda: _nomad_tmpfs_compat_status(remote))
    _step(results, emit, "Deploy Luma control job", lambda: _deploy_nomad_job(remote, job_json, "luma-control"))
    _step(results, emit, "Wait Luma control job", lambda: _wait_nomad_job(remote, "luma-control"))
    if not allow_auto_revert:
        directory = str(os.environ.get("LUMA_CONTROL_STATE_DIR") or f"{ROOT}/control")
        script = "from pathlib import Path; import sys; Path(sys.argv[1]).unlink(missing_ok=True)"
        remote.sudo(shlex.join([sys.executable, "-c", script, str(Path(directory) / "control-sqlite-cutover-pending.json")]))
    return results


def _deploy_nomad_job(remote: Executor, job_json: str, job_id: str) -> str:
    """Submit a rendered Nomad job (JSON) via the local Nomad agent.

    Uses stdin so a secret-bearing bootstrap document never enters argv/disk.
    """
    try:
        remote.sudo_input(shlex.join([sys.executable, "-m", "luma.nomad_admin", "submit-system"]), job_json)
    except LumaError as exc:
        _raise_nomad_tmpfs_error(exc)
    return f"Nomad job deployed: {job_id}"


def _raise_nomad_tmpfs_error(error: LumaError) -> None:
    text = str(error)
    lower = text.lower()
    if "noswap" in lower or ("tmpfs" in lower and "task_dir" in lower):
        raise LumaError(
            "Nomad failed while preparing the task secrets tmpfs. "
            "This is usually the Linux tmpfs `noswap` compatibility path: "
            "Nomad should fall back on kernels that do not support `noswap`, "
            "but this manager's Nomad/kernel combination did not complete the allocation. "
            "Check `nomad version`, `uname -r`, and `journalctl -u nomad -n 120 --no-pager`; "
            "then upgrade/reinstall Nomad or upgrade the manager kernel and rerun `luma update manager`.\n\n"
            f"Original error:\n{text.strip()}"
        ) from error
    raise error


def _nomad_tmpfs_compat_status(remote: Executor) -> str:
    """Describe whether Nomad's secrets tmpfs noswap fallback should be available.

    Nomad 1.9.5+ tries `noswap` for the per-task secrets tmpfs and falls back
    when the kernel rejects it. We avoid doing our own probe mount here because
    that would print the same kernel warning operators are trying to understand.
    """
    os_name = remote.run_result("uname -s 2>/dev/null || true").output.strip().lower()
    if "linux" not in os_name:
        return "Nomad tmpfs compatibility check skipped: non-Linux manager"

    kernel = remote.run_result("uname -r 2>/dev/null || true").output.strip()
    nomad_output = remote.run_result("nomad version 2>/dev/null | head -1 || true").output.strip()
    nomad_version = _parse_nomad_version(nomad_output)
    kernel_version = _parse_kernel_version(kernel)

    if kernel_version and kernel_version >= (6, 4):
        return f"Nomad secrets tmpfs noswap supported by Linux kernel {kernel}"

    if nomad_version and nomad_version >= (1, 9, 5):
        return (
            "Nomad secrets tmpfs noswap fallback available"
            f" (Nomad {'.'.join(str(p) for p in nomad_version)}, Linux {kernel or 'unknown'}); "
            "older kernels may still print a harmless `tmpfs: Unknown parameter 'noswap'` warning"
        )

    if nomad_version:
        return (
            "Nomad secrets tmpfs noswap not expected: "
            f"Nomad {'.'.join(str(p) for p in nomad_version)} predates the known noswap secrets tmpfs change"
        )

    return "Nomad secrets tmpfs compatibility unknown: could not read Nomad version"


def _parse_nomad_version(output: str) -> tuple[int, int, int] | None:
    match = re.search(r"Nomad\s+v?(\d+)\.(\d+)\.(\d+)", output or "", re.IGNORECASE)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def _parse_kernel_version(output: str) -> tuple[int, int] | None:
    match = re.match(r"(\d+)\.(\d+)", output or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _parse_nomad_job_status(output: str) -> tuple[str, str, str, int | None]:
    """Parse (job_status, deployment_status, deployment_description, job_version) from `nomad job status`."""
    job_status = ""
    deployment_status = ""
    deployment_description = ""
    job_version: int | None = None
    in_deployment = False
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "Latest Deployment":
            in_deployment = True
            continue
        if line in {"Summary", "Allocations", "Deployed", "Evaluations"}:
            in_deployment = False
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().lower()
        value = value.strip()
        if in_deployment:
            if key == "status":
                deployment_status = value.lower()
            elif key == "description":
                deployment_description = value
            elif key == "job version" and value.isdigit():
                job_version = int(value)
        else:
            if key == "status" and not job_status:
                job_status = value.lower()
            elif key == "version" and job_version is None and value.isdigit():
                job_version = int(value)
    return job_status, deployment_status, deployment_description, job_version


def _wait_nomad_job(
    remote: Executor,
    job_id: str,
    *,
    timeout: int = 120,
    expected_version: int | None = None,
) -> str:
    """Poll until the Nomad job is running with no active or failed deployment."""
    deadline = time.monotonic() + timeout
    while True:
        result = remote.sudo_result(
            f"{shlex.quote(sys.executable)} -m luma.nomad_admin exec -- job status {shlex.quote(job_id)} 2>/dev/null"
        )
        if result.code == 0 and result.output:
            job_status, deployment_status, deployment_desc, job_version = _parse_nomad_job_status(result.output)
            if deployment_status in {"failed", "cancelled"}:
                detail = f": {deployment_desc}" if deployment_desc else ""
                raise LumaError(
                    f"Nomad job {job_id} deployment {deployment_status}{detail}. "
                    f"Check `nomad job status {job_id}` and alloc logs."
                )
            version_ok = expected_version is None or (job_version is not None and job_version >= expected_version)
            deployment_ok = deployment_status not in {"running", "pending", "paused", "initializing"}
            if job_status == "running" and version_ok and deployment_ok:
                return f"Nomad job running: {job_id}"
        if time.monotonic() >= deadline:
            break
        time.sleep(4)
    raise LumaError(
        f"Nomad job {job_id} did not reach running within {timeout}s. "
        f"Check `nomad job status {job_id}` and alloc logs."
    )

def _ensure_control_image(
    remote: Executor,
    image: str,
    *,
    registry_auth: dict[str, str] | None = None,
) -> str:
    image_arg = shlex.quote(image)
    docker_config_dir = ""
    docker_prefix = ""
    if registry_auth:
        server = str(registry_auth.get("serverAddress") or registry_host_from_image(image)).strip()
        username = str(registry_auth.get("username") or "")
        password = str(registry_auth.get("password") or "")
        if server and username and password:
            docker_config_dir = f"/run/luma/control-image-auth-{os.getpid()}"
            auth = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
            remote.write_secret(
                json.dumps({"auths": {server: {"auth": auth}}}, separators=(",", ":")),
                f"{docker_config_dir}/config.json",
                mode="600",
            )
            docker_prefix = f"DOCKER_CONFIG={shlex.quote(docker_config_dir)} "
    last_error: Exception | None = None
    try:
        for attempt in range(len(CONTROL_IMAGE_PULL_RETRY_DELAYS) + 1):
            try:
                _docker(
                    remote,
                    f"{docker_prefix}docker pull {image_arg}",
                )
                return f"Control image pulled: {image}"
            except Exception as exc:
                last_error = exc
                if attempt >= len(CONTROL_IMAGE_PULL_RETRY_DELAYS) or not _control_image_pull_error_is_transient(exc):
                    break
                time.sleep(CONTROL_IMAGE_PULL_RETRY_DELAYS[attempt])
    finally:
        if docker_config_dir:
            remote.sudo(f"rm -rf {shlex.quote(docker_config_dir)}", check=False)
    detail = str(last_error or "")
    suffix = f" Docker error: {detail}" if detail else ""
    raise LumaError(
        f"failed to pull Luma Control image: {image}. "
        "Publish the image or set LUMA_CONTROL_IMAGE/defaults.images.lumaControl to a pullable image tag. "
        "If this manager cannot reach the registry directly, configure EGRESS_SUBSCRIPTION_URL "
        "and rerun without --skip-egress."
        f"{suffix}"
    ) from last_error


def _control_image_pull_error_is_transient(exc: Exception) -> bool:
    detail = f" {str(exc).lower()} "
    return any(
        marker in detail
        for marker in (
            " eof ",
            "connection reset",
            "connection refused",
            "unexpected status code 502",
            "unexpected status code 503",
            "unexpected status code 504",
            " 502 bad gateway",
            " 503 service unavailable",
            " 504 gateway timeout",
            "i/o timeout",
            "tls handshake timeout",
            "temporary failure",
            "context deadline exceeded",
            "no route to host",
        )
    )


def _prefetch_control_image_for_manager_refresh(
    remote: Executor,
    config: LumaConfig,
    *,
    state: dict[str, object] | None = None,
) -> str:
    """Cache Control before refreshing ingress that may serve its registry."""
    image = _control_image(config)
    messages: list[str] = []
    direct_route = _ensure_control_registry_direct_route(remote, image)
    if direct_route:
        messages.append(direct_route)
    if _control_image_pull_requires_egress(image):
        egress = _ensure_control_image_pull_egress(remote, image)
        if egress:
            messages.append(egress)
    messages.append(
        _ensure_control_image(
            remote,
            image,
            registry_auth=_control_image_registry_auth(state or {}, image),
        )
    )
    return "; ".join(messages)


def _control_image_registry_auth(state: dict[str, object], image: str) -> dict[str, str] | None:
    registry = registry_host_from_image(image).strip().lower()
    records = state.get("registries") if isinstance(state.get("registries"), dict) else {}
    for raw_name, raw_record in records.items():
        if not isinstance(raw_record, dict):
            continue
        server = str(raw_record.get("serverAddress") or raw_name).strip()
        if server.lower().removeprefix("https://").removeprefix("http://").rstrip("/") != registry:
            continue
        username = str(raw_record.get("username") or "")
        password = str(raw_record.get("password") or "")
        if username and password:
            return {
                "serverAddress": registry,
                "username": username,
                "password": password,
            }
    return None


def _ensure_control_registry_direct_route(remote: Executor, image: str) -> str:
    """Keep an internal registry out of the manager's external proxy path."""
    registry = registry_host_from_image(image).strip().lower()
    if not registry or _control_image_pull_requires_egress(image):
        return ""
    if not _docker_daemon_uses_egress_proxy(remote):
        return ""
    probe = remote.run_result(
        "curl --noproxy '*' --silent --show-error --output /dev/null "
        "--write-out '%{http_code}' --max-time 20 "
        f"{shlex.quote('https://' + registry + '/v2/')}",
        timeout=25,
    )
    status = probe.output.strip().splitlines()[-1] if probe.output.strip() else ""
    if probe.code != 0 or status not in {"200", "401"}:
        return ""
    config_path = f"{ROOT}/egress-gateway/config.yaml"
    encoded = remote.sudo(
        f"test -f {shlex.quote(config_path)} && base64 {shlex.quote(config_path)} | tr -d '\\n'",
    ).strip()
    if not encoded:
        raise LumaError(
            f"Docker uses the Luma egress proxy but its config is missing: {config_path}"
        )
    try:
        config_text = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise LumaError("installed egress config is unreadable") from exc
    domain = registry.rsplit(":", 1)[0] if registry.count(":") == 1 else registry
    updated, changed = ensure_mihomo_direct_domains(config_text, [domain])
    if not changed:
        return f"Internal registry already bypasses external egress: {registry}"
    remote.write_secret(updated, config_path)
    remote.sudo(shlex.join([sys.executable, "-m", "luma.nomad_admin", "exec", "--", "job", "restart", "-yes", "-on-error=fail", "egress"]))
    _wait_nomad_job(remote, "egress", timeout=120)
    return f"Internal registry now bypasses external egress: {registry}"


def _resolve_control_image(remote: Executor, image: str) -> tuple[str, str]:
    egress_result = _ensure_control_image_pull_egress(remote, image)
    pull_result = _ensure_control_image(remote, image)
    result = "; ".join(part for part in [egress_result, pull_result] if part)
    if not image_uses_mutable_latest_tag(image):
        return image, result
    digest_image = _control_image_repo_digest(remote, image)
    return digest_image, f"{result}; resolved digest: {digest_image}"


def _ensure_control_image_pull_egress(remote: Executor, image: str) -> str:
    registry = registry_host_from_image(image)
    if not _control_image_pull_requires_egress(image):
        return ""
    _require_egress_gateway_running(remote)
    if _docker_daemon_uses_egress_proxy(remote):
        return f"Control image pull egress ready for {registry}: Docker daemon proxy {EGRESS_PROXY_URL}"
    _configure_docker_proxy(remote)
    for _attempt in range(30):
        try:
            if _docker_daemon_uses_egress_proxy(remote):
                return f"Control image pull egress configured for {registry}: Docker daemon proxy {EGRESS_PROXY_URL}"
        except Exception:
            pass
        time.sleep(1)
    raise LumaError(f"control image pull egress proxy was configured, but Docker daemon did not report {EGRESS_PROXY_URL}")


def _control_image_pull_requires_egress(image: str) -> bool:
    return registry_host_from_image(image) in _egress_pull_registries()


def _egress_pull_registries() -> set[str]:
    raw = os.environ.get("LUMA_EGRESS_PULL_REGISTRIES")
    if raw is None:
        return set(DEFAULT_EGRESS_PULL_REGISTRIES)
    values = {item.strip().lower() for item in raw.split(",") if item.strip()}
    if values == {"none"}:
        return set()
    return values


def _require_egress_gateway_running(remote: Executor) -> None:
    result = remote.sudo_result(
        "command -v nomad >/dev/null 2>&1 && "
        f"{shlex.quote(sys.executable)} -m luma.nomad_admin exec -- job status -short egress 2>/dev/null | grep -qiE 'Status[[:space:]]*=[[:space:]]*running|Status[[:space:]]+running'"
    )
    if result.code != 0:
        raise LumaError("control image pull egress requires a running Nomad egress job; run `luma manager egress` on the manager")


def _docker_daemon_uses_egress_proxy(remote: Executor) -> bool:
    output = _docker(
        remote,
        "docker info --format 'HTTPProxy={{.HTTPProxy}} HTTPSProxy={{.HTTPSProxy}}'",
    )
    values = _parse_key_values(output)
    expected = EGRESS_PROXY_URL.rstrip("/")
    return any(str(values.get(key) or "").rstrip("/") == expected for key in ("HTTPProxy", "HTTPSProxy"))


def _control_image_repo_digest(remote: Executor, image: str) -> str:
    inspect_output = _last_command_value(
        _docker(remote, f"docker image inspect --format '{{{{json .RepoDigests}}}}' {shlex.quote(image)}")
    )
    try:
        repo_digests = json.loads(inspect_output)
    except json.JSONDecodeError as exc:
        raise LumaError(f"failed to read repo digest for Luma Control image: {image}") from exc
    if not isinstance(repo_digests, list):
        raise LumaError(f"failed to read repo digest for Luma Control image: {image}")

    repository = _image_repository(image)
    digests = [str(item) for item in repo_digests if isinstance(item, str) and "@sha256:" in item]
    for digest in digests:
        if digest.split("@", 1)[0] == repository:
            return digest
    if digests:
        return digests[0]
    raise LumaError(
        f"Docker pulled Luma Control image {image}, but no immutable repo digest was available. "
        "Set LUMA_CONTROL_IMAGE/defaults.images.lumaControl to a digest-pinned image."
    )


def _image_repository(image: str) -> str:
    reference = str(image or "").strip().split("@", 1)[0]
    slash = reference.rfind("/")
    colon = reference.rfind(":")
    if colon > slash:
        return reference[:colon]
    return reference


def install_control_config(remote: Executor, config: LumaConfig, node: NodeConfig | None = None) -> str:
    incoming = dict(config.raw) if config.path else _bootstrap_config(config, node)
    destination = Path(ROOT) / "luma.yaml"
    if isinstance(remote, LocalExecutor) and destination.exists():
        # `luma update manager` may be launched with a smaller bootstrap config
        # than the live control config. The update must be monotonic: preserve
        # operator-owned sections (providers, node metadata, image overrides,
        # etc.) that are absent from the incoming file while still allowing
        # explicitly supplied values to override them.
        incoming = _merge_control_config(load_yaml(destination), incoming)
    if config.path and (not isinstance(remote, LocalExecutor) or Path(config.path).resolve() == destination.resolve()):
        content = Path(config.path).read_text(encoding="utf-8")
    else:
        content = dump_yaml(incoming)
    return remote.write_secret(content, f"{ROOT}/luma.yaml", mode="644")


def _merge_control_config(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(existing)
    for key, value in incoming.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _merge_control_config(current, value)
        else:
            merged[key] = value
    return merged


def _bootstrap_config(config: LumaConfig, node: NodeConfig | None = None) -> dict[str, object]:
    raw = dict(config.raw)
    raw.setdefault("project", "luma")
    defaults = raw.setdefault("defaults", {})
    if isinstance(defaults, dict):
        # Fresh installs are Nomad-native by default — this is the product's
        # target engine. Existing clusters keep their luma.yaml as-is (read
        # directly, not regenerated), so this only affects new bootstraps.
        defaults.setdefault("engine", "nomad")
        defaults.setdefault("exposure", "cn-edge")
        defaults.setdefault("stackRoot", "stacks")
        defaults.setdefault("routesRoot", "routes")
        defaults.setdefault("publicNetwork", "public")
        defaults.setdefault("egressNetwork", "egress")
        defaults.setdefault("entrypoint", "websecure")
        defaults.setdefault("certResolver", "letsencrypt")
    nodes = raw.setdefault("nodes", {})
    if node and isinstance(nodes, dict) and node.name not in nodes:
        nodes[node.name] = {
            "host": node.host,
            "publicIp": node.public_ip,
            "region": node.region,
            "roles": list(node.roles),
        }
    raw.setdefault("git", {"autoCommit": False, "autoPush": False, "commitMessage": "deploy {name} to {region}"})
    return raw


def _merge_manager_state(current: dict[str, object], incoming: dict[str, object], *, secret_names: list[str]) -> None:
    """Apply manager installation fields, never a stale copy of task/history state."""
    if current.get("clusterId") != incoming.get("clusterId"):
        raise LumaError("existing cluster differs; explicit overwrite is required")
    for key in ("domain", "nomadAddr", "nomadRpcAddr"):
        if key in incoming:
            current[key] = incoming[key]
    incoming_secrets = incoming.get("secrets") if isinstance(incoming.get("secrets"), dict) else {}
    if incoming_secrets:
        saved = current.setdefault("secrets", {})
        if not isinstance(saved, dict):
            raise LumaError("existing Control secrets are invalid")
        for key in secret_names:
            if key in incoming_secrets:
                saved[key] = incoming_secrets[key]
    nodes = current.setdefault("nodes", {})
    if not isinstance(nodes, dict):
        raise LumaError("existing Control nodes are invalid")
    fields = ("region", "status", "displayName", "hostname", "labels", "nomadRole", "nomadServer", "aliases", "nodeId", "nomadNodeId", "tailscaleIP")
    for name, record in (incoming.get("nodes") or {}).items():
        if not isinstance(record, dict) or record.get("nomadRole") != "server":
            continue
        saved = nodes.get(name)
        if not isinstance(saved, dict):
            saved = dict(record)
            nodes[name] = saved
        else:
            for key in fields:
                if key in record:
                    saved[key] = record[key]


def _stop_legacy_control_writer(legacy: dict[str, Any], *, timeout: float = 120) -> dict[str, Any] | None:
    """Stop only Control and fail closed until Nomad confirms task termination."""
    from .nomad_api import NomadApi
    client = NomadApi(str(legacy.get("nomadAddr") or "http://127.0.0.1:4646"), token=nomad_token(legacy))
    jobs = client.request("GET", "/v1/jobs?prefix=luma-control", timeout=10)
    if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
        raise LumaError("cannot verify legacy Control job; SQLite import refused")
    present = any(job.get("ID") == "luma-control" for job in jobs)
    previous = None
    if present:
        previous = client.request("GET", "/v1/job/luma-control", timeout=10)
        if not isinstance(previous, dict) or previous.get("ID") != "luma-control":
            raise LumaError("cannot inspect legacy Control job; SQLite import refused")
        client.request("DELETE", "/v1/job/luma-control?purge=false", timeout=10)
    deadline = time.monotonic() + timeout
    while True:
        jobs = client.request("GET", "/v1/jobs?prefix=luma-control", timeout=10)
        if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
            raise LumaError("cannot confirm stopped Control job; SQLite import refused")
        matching = [job for job in jobs if job.get("ID") == "luma-control"]
        stopped = not matching
        if matching:
            current = client.request("GET", "/v1/job/luma-control", timeout=10)
            stopped = isinstance(current, dict) and current.get("Stop") is True
        allocations = client.request("GET", "/v1/allocations", timeout=10)
        if not isinstance(allocations, list) or any(not isinstance(item, dict) for item in allocations):
            raise LumaError("cannot confirm legacy Control allocations; SQLite import refused")
        terminated = True
        for allocation in allocations:
            if allocation.get("JobID") != "luma-control":
                continue
            if allocation.get("ClientStatus") not in {"complete", "failed"}:
                terminated = False
                break
            states = allocation.get("TaskStates")
            if not isinstance(states, dict) or any(not isinstance(task, dict) or task.get("State") != "dead" for task in states.values()):
                terminated = False
                break
        if stopped and terminated:
            return previous
        if time.monotonic() >= deadline:
            raise LumaError("legacy Control did not stop within the maintenance deadline; SQLite import refused; inspect luma-control allocations before retrying")
        time.sleep(1)


def _checkpoint_legacy_control(root: Path, previous_job: dict[str, Any] | None) -> Path:
    """Private frozen JSON checkpoint, before any database/config cutover."""
    checkpoint = root.parent / f"{root.name}-pre-sqlite-{int(time.time())}-{secrets.token_hex(4)}"
    checkpoint.mkdir(mode=0o700)
    try:
        for path in root.rglob("*"):
            if path.is_symlink():
                raise LumaError("legacy state contains symlinks; preserve them separately before cutover")
        shutil.copytree(root, checkpoint / "control", ignore=shutil.ignore_patterns("*.lock", "*.tmp", "control.sqlite3*"))
        config = Path(ROOT) / "luma.yaml"
        if config.is_file():
            shutil.copyfile(config, checkpoint / "luma.yaml")
        job_file = checkpoint / "luma-control.nomad.json"
        job_file.write_text(json.dumps({"Job": previous_job}) + "\n", encoding="utf-8")
        for path in checkpoint.rglob("*"):
            path.chmod(0o700 if path.is_dir() else 0o600)
            if path.is_file():
                with path.open("rb") as handle:
                    os.fsync(handle.fileno())
        return checkpoint
    except BaseException:
        shutil.rmtree(checkpoint)
        raise


def _install_control_state_file(payload: Path, *, overwrite: bool) -> bool:
    """Privileged local installer entry point; payload and errors never echo keys."""
    return _install_control_state_request(json.loads(payload.read_text(encoding="utf-8")), overwrite=overwrite)


def _install_control_state_request(request: dict[str, Any], *, overwrite: bool) -> bool:
    from .control import database
    incoming = request["state"]
    if not isinstance(incoming, dict):
        raise LumaError("invalid Control installation state")
    root = database.database_path().parent
    pending = root / "control-sqlite-cutover-pending.json"
    legacy_path = root / "control.json"
    # Configuration reads above are non-mutating. This is the first place an
    # update may switch storage, after the image has already been prefetched.
    legacy_import = legacy_path.is_file() and not any((root / name).exists() for name in (
        "control-sqlite-authority.json", "control-sqlite-migration.json",
    ))
    if legacy_import and database.database_path().exists():
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(database.database_path().resolve().as_uri() + "?mode=ro", uri=True)) as reader:
            exists = reader.execute("SELECT 1 FROM sqlite_master WHERE name='database_meta'").fetchone()
            legacy_import = not (exists and reader.execute("SELECT 1 FROM database_meta WHERE key='state_initialized'").fetchone())
    if legacy_import:
        legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
        if not isinstance(legacy, dict):
            raise LumaError("invalid legacy Control state")
        previous_job = _stop_legacy_control_writer(legacy)
        checkpoint = _checkpoint_legacy_control(root, previous_job)
        database._atomic_json(pending, {"checkpoint": str(checkpoint), "createdAt": int(time.time())})
    with database.transaction() as conn:
        if not database.initialized(conn):
            database.ensure_initialized(conn, initial_state=incoming)
        if overwrite:
            database.write_state(conn, incoming)
        else:
            current = database.read_state(conn, lazy=True)
            _merge_manager_state(current, incoming, secret_names=request["secretNames"])
            database.write_state(conn, current)
    # The independent security supervisor owns full-database encryption and
    # journal cleanup, including interrupted migrations. Running that work here
    # repeats it on every update, locks out the live Control and can exceed the
    # private installer's deadline. Normal state writes already use the storage
    # codec; fresh encrypted databases are marked by ensure_initialized().
    return pending.is_file()


def install_control_state(remote: Executor, state: dict[str, object], *, overwrite: bool = False, secret_names: list[str] | None = None) -> str:
    # Both manager bootstrap/update callers run locally from the installed CLI.
    # Use its interpreter so sudo cannot select a system Python with old Luma.
    directory = str(os.environ.get("LUMA_CONTROL_STATE_DIR") or f"{ROOT}/control")
    content = json.dumps({"state": state, "secretNames": secret_names or ["CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ZONE_ID"]}) + "\n"
    script = (
        "import json, sys; "
        "from luma.bootstrap import _install_control_state_request; "
        "print('legacy-cutover-pending' if _install_control_state_request(json.load(sys.stdin), overwrite=sys.argv[1] == '1') else 'sqlite-ready')"
    )
    output = remote.sudo_input(f"LUMA_CONTROL_STATE_DIR={shlex.quote(directory)} {shlex.quote(sys.executable)} -c {shlex.quote(script)} {'1' if overwrite else '0'}", content)
    return "Control SQLite state installed" + (" (legacy cutover pending)" if "legacy-cutover-pending" in str(output).splitlines() else "")


def _manager_secret_names(config: LumaConfig) -> list[str]:
    return sorted({"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ZONE_ID", str(config.dns.get("apiTokenEnv") or "CLOUDFLARE_API_TOKEN"), str(config.dns.get("zoneIdEnv") or "CLOUDFLARE_ZONE_ID")})


def configure_dns(remote: Executor, *, dns_servers: list[str] | tuple[str, ...] | None = None) -> str:
    if _is_darwin(remote):
        return "DNS resolver configuration skipped on macOS"
    servers = configured_dns_servers(dns_servers)
    dns_line = " ".join(servers)
    remote.sudo(
        "set -euo pipefail; "
        "if command -v resolvectl >/dev/null 2>&1 && systemctl list-unit-files systemd-resolved.service >/dev/null 2>&1; then "
        "install -d -m 755 /etc/systemd/resolved.conf.d; "
        "cat > /etc/systemd/resolved.conf.d/luma.conf <<'EOF'\n"
        "[Resolve]\n"
        f"DNS={dns_line}\n"
        "FallbackDNS=8.8.8.8 9.9.9.9\n"
        "Domains=~.\n"
        "EOF\n"
        "systemctl restart systemd-resolved || true; "
        "iface=$(ip route show default | awk '{print $5; exit}'); "
        "if [ -n \"$iface\" ]; then "
        f"resolvectl dns \"$iface\" {dns_line} || true; "
        "resolvectl domain \"$iface\" '~.' || true; "
        "fi; "
        "fi"
    )
    return "DNS resolvers configured"


def configure_journald_limit(remote: Executor) -> str:
    """Cap the persistent systemd journal with an idempotent drop-in.

    journald's default allows 10% of the filesystem, which on a 40 GB manager
    is ~4 GB of logs nobody reads. The node agent re-checks the same drop-in
    during its periodic disk cleanup, so worker nodes converge too.
    """
    if _is_darwin(remote):
        return "journald limit skipped on macOS"
    raw = os.environ.get("LUMA_JOURNALD_MAX_USE", DEFAULT_JOURNALD_MAX_USE)
    try:
        max_use = journald_max_use_value(raw)
    except ValueError as exc:
        raise LumaError(str(exc)) from exc
    if not max_use:
        return "journald limit disabled by LUMA_JOURNALD_MAX_USE"
    result = remote.sudo_result(journald_limit_script(max_use))
    if result.code != 0:
        # Log housekeeping must never block a bootstrap or Control update.
        detail = (result.output or "").strip().splitlines()
        return f"journald limit not applied (will retry on the next update): {detail[-1] if detail else 'command failed'}"
    state = parse_journald_limit_state(result.output)
    if state == "skipped":
        return "journald limit skipped: systemd journald is not running"
    if state == "changed":
        return f"journald limited to {max_use} ({JOURNALD_DROPIN_PATH})"
    return f"journald limit already {max_use}"


def install_docker(remote: Executor, *, apt_mirror: str | None = None) -> str:
    if _is_darwin(remote):
        result = remote.run_result("command -v docker >/dev/null 2>&1")
        if result.code != 0:
            raise LumaError(
                "Docker is required before this macOS node can run Nomad workloads. "
                "Install Docker Desktop, start it, then rerun luma node join."
            )
        result = remote.run_result("docker info >/dev/null 2>&1")
        if result.code != 0:
            raise LumaError(
                "Docker is installed but the Docker daemon is not reachable. "
                "Start Docker Desktop and wait until `docker info` succeeds, then rerun luma node join."
            )
        return "Docker available"
    if remote.sudo_result("command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1").code == 0:
        return "Docker available"
    selected_mirror = str(apt_mirror if apt_mirror is not None else os.environ.get("LUMA_APT_MIRROR") or "").strip().lower()
    mirror_rewrite = ""
    if selected_mirror == "aliyun":
        mirror_rewrite = (
            "for file in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do "
            "[ -f \"$file\" ] || continue; "
            "sed -i "
            "-e 's#http://mirrors.ivolces.com/ubuntu#https://mirrors.aliyun.com/ubuntu#g' "
            "-e 's#https://mirrors.ivolces.com/ubuntu#https://mirrors.aliyun.com/ubuntu#g' "
            "-e 's#http://mirrors.cloud.aliyuncs.com/ubuntu#https://mirrors.aliyun.com/ubuntu#g' "
            "-e 's#https://mirrors.cloud.aliyuncs.com/ubuntu#https://mirrors.aliyun.com/ubuntu#g' "
            "\"$file\"; "
            "done; "
        )
    remote.sudo(
        "set -euo pipefail; "
        "export DEBIAN_FRONTEND=noninteractive; "
        "command -v apt-get >/dev/null 2>&1 || { "
        "echo 'automatic Docker installation currently supports apt-based Linux only; install Docker manually and rerun luma node join' >&2; "
        "exit 1; "
        "}; "
        + mirror_rewrite
        + "apt-get update; "
        "apt-get install -y docker.io docker-compose-v2 curl ca-certificates ufw python3-yaml; "
        "systemctl enable --now containerd || true; "
        "systemctl enable --now docker.socket || true; "
        "systemctl reset-failed docker || true; "
        "systemctl restart docker || systemctl start docker; "
        "docker info >/dev/null"
    )
    return "Docker installed"


def setup_tailscale(node: NodeConfig, *, authkey: str | None = None, executor: Executor | None = None) -> list[str]:
    remote = executor or RemoteExecutor(node)
    authkey = authkey or os.environ.get("TAILSCALE_AUTHKEY")
    hostname = str(node.raw.get("tailscaleHostname") or f"luma-{node.name}")
    results = []
    if _is_darwin(remote):
        if remote.run_result("command -v tailscale >/dev/null 2>&1").code != 0:
            results.append("Tailscale skipped on macOS: install Tailscale app if this node needs private routing")
            return results
        status = remote.run_result("tailscale status >/dev/null 2>&1")
        if status.code == 0:
            results.append("Tailscale already logged in")
        elif authkey:
            _run_tailscale_up(remote.run_result, authkey, hostname)
            results.append(f"Tailscale connected: {hostname}")
        else:
            results.append("Tailscale installed but not connected on macOS")
        return results
    output = remote.sudo(
        "set -euo pipefail; "
        "if ! command -v tailscale >/dev/null 2>&1; then "
        "curl -fsSL https://tailscale.com/install.sh | sh; "
        "echo luma_tailscale_installed; "
        "else "
        "echo luma_tailscale_present; "
        "fi; "
        "systemctl enable --now tailscaled"
    )
    if "luma_tailscale_present" in output:
        results.append("Tailscale already installed")
    else:
        results.append("Tailscale installed")
    status = remote.sudo_result("tailscale status >/dev/null 2>&1")
    if status.code == 0:
        results.append("Tailscale already logged in")
        return results
    if not authkey:
        results.append("Tailscale login skipped: set TAILSCALE_AUTHKEY and run `luma node tailscale` on " + node.name)
        return results
    _run_tailscale_up(lambda command: remote.sudo_result(f"set -euo pipefail; {command}"), authkey, hostname)
    results.append(f"Tailscale connected: {hostname}")
    return results


def _run_tailscale_up(run_result: Callable[[str], Any], authkey: str, hostname: str) -> None:
    result = run_result(_tailscale_up_command(authkey, hostname))
    if result.code == 0:
        return
    if _tailscale_up_requires_reset(result.output):
        result = run_result(_tailscale_up_command(authkey, hostname, reset=True))
        if result.code == 0:
            return
    output = _redact_tailscale_authkey(str(result.output), authkey).strip()
    raise LumaError(f"tailscale up failed:\n{output}")


def _tailscale_up_command(authkey: str, hostname: str, *, reset: bool = False) -> str:
    reset_flag = "--reset " if reset else ""
    return (
        "tailscale up "
        f"{reset_flag}"
        f"--authkey {shlex.quote(authkey)} "
        f"--hostname {shlex.quote(hostname)} "
        "--accept-dns=false "
        "--accept-routes"
    )


def _tailscale_up_requires_reset(output: str) -> bool:
    return "changing settings via 'tailscale up' requires mentioning all" in output


def _redact_tailscale_authkey(output: str, authkey: str) -> str:
    return output.replace(authkey, "<redacted>")


def configure_firewall(remote: Executor, *, http_port: int = 80, https_port: int = 443, tcp_ports: list[int] | None = None, engine: str = "nomad", nomad_peers: list[str] | None = None) -> str:
    if engine != "nomad":
        raise LumaError("Nomad is the only supported deployment engine")
    # Establish the control-plane boundary before enabling/changing UFW. The
    # nft/PF rules also cover Docker and IPv6 and survive service restarts.
    configure_public_port_guards(remote, engine=engine, nomad_peers=nomad_peers)
    if _is_darwin(remote):
        return "macOS Nomad PF boundary configured"
    commands = [
        "ufw allow OpenSSH",
        f"ufw allow {int(http_port)}/tcp",
        f"ufw allow {int(https_port)}/tcp",
        "ufw allow in on tailscale0 to any port 17443 proto tcp",
        "ufw deny 7890/tcp", "ufw deny 7890/udp",
    ]
    # Retire the old Anywhere exceptions. Absence is harmless: the independent
    # guard has already succeeded and remains authoritative.
    for port in ("4646/tcp", "4647/tcp", "4648/tcp", "4648/udp"):
        commands.append(f"ufw --force delete allow {port} >/dev/null 2>&1 || true")
    commands.extend(f"ufw allow {port}/tcp" for port in sorted({int(port) for port in (tcp_ports or [])}))
    commands.append("ufw --force enable")
    remote.sudo("set -euo pipefail; " + "; ".join(commands))
    return "Firewall configured; Nomad ports restricted to enrolled mesh peers"


def configure_public_port_guards(remote: Executor, *, restrict_nomad_public: bool = False, engine: str = "nomad", nomad_peers: list[str] | None = None) -> str:
    from .nomad_firewall import install_guard, network_policy
    from .nomad_security import SECURITY_ROOT
    if engine != "nomad":
        raise LumaError("Nomad is the only supported deployment engine")
    existing = remote.sudo_result(f"test -f {SECURITY_ROOT}/network.json && cat {SECURITY_ROOT}/network.json")
    if existing.code == 0 and existing.output.strip():
        try:
            policy = json.loads(existing.output)
        except ValueError:
            raise LumaError("invalid saved Nomad network policy") from None
        if nomad_peers is not None:
            policy["rpcPeers"] = nomad_peers
        return install_guard(remote, policy)
    if nomad_peers is None:
        raise LumaError("Nomad network boundary is not prepared; use luma security prepare-node/apply-node with the enrolled peers before starting Nomad")
    address = _tailscale_ip(remote)
    if not address:
        raise LumaError("Tailscale address unavailable; refusing to configure an exposed Nomad control plane")
    os_name = "darwin" if _is_darwin(remote) else "linux"
    policy = network_policy(os_name=os_name, address=address, rpc_peers=nomad_peers, http_peers=[], interface=_mac_mesh_interface(remote, address) if os_name == "darwin" else "")
    return install_guard(remote, policy)


def _mac_mesh_interface(remote: Executor, address: str, *, peer: str = "") -> str:
    current = ""
    for line in remote.run("/sbin/ifconfig").splitlines():
        header = re.match(r"^(utun[0-9]+|tailscale[0-9]+):", line)
        if header:
            current = header.group(1)
        elif line and not line[0].isspace():
            current = ""
        if current and re.search(r"\binet6?\s+" + re.escape(address) + r"(?:\s|%|$)", line):
            return current
    if peer:
        from .nomad_security import mesh_ip
        route = remote.run("/sbin/route -n get " + shlex.quote(mesh_ip(peer)))
        match = re.search(r"interface:\s+(utun[0-9]+|tailscale[0-9]+)\b", route)
        if match:
            return match.group(1)
    raise LumaError("cannot identify the Tailscale utun interface; Nomad was not started")


def configure_tailscale_watchdog(
    remote: Executor, *, peers: list[str] | tuple[str, ...] | None = None
) -> str:
    if _is_darwin(remote):
        return "Tailscale watchdog skipped on macOS"
    requested_peers = peers
    if requested_peers is None:
        requested_peers = [
            value.strip()
            for value in os.environ.get(
                "LUMA_TAILSCALE_WATCHDOG_PEERS", ""
            ).split(",")
            if value.strip()
        ]
    safe_peers = sorted(
        {
            value
            for value in requested_peers
            if re.fullmatch(r"100(?:\.[0-9]{1,3}){3}", value)
            or re.fullmatch(r"fd7a:115c:a1e0:[0-9a-fA-F:]+", value)
        }
    )
    peers_value = ",".join(safe_peers)
    watchdog_environment = (
        "install -d -m 755 /etc/default; "
        "cat > /etc/default/luma-tailscale-watchdog <<'EOF'\n"
        f"LUMA_TAILSCALE_WATCHDOG_PEERS={peers_value}\n"
        "LUMA_TAILSCALE_WATCHDOG_PORT=0\n"
        "EOF\n"
        "chmod 600 /etc/default/luma-tailscale-watchdog; "
        if safe_peers
        else ""
    )
    remote.sudo(
        "set -euo pipefail; "
        "if ! command -v systemctl >/dev/null 2>&1 || ! command -v tailscale >/dev/null 2>&1; then "
        "echo skipped; exit 0; "
        "fi; "
        "systemctl list-unit-files tailscaled.service >/dev/null 2>&1 || { echo skipped; exit 0; }; "
        f"install -d -m 755 {ROOT}/watchdog; "
        f"cat > {ROOT}/watchdog/tailscale-watchdog.sh <<'EOF'\n"
        "#!/bin/sh\n"
        "set -eu\n"
        "threshold=${LUMA_TAILSCALE_WATCHDOG_THRESHOLD:-3}\n"
        "port=${LUMA_TAILSCALE_WATCHDOG_PORT:-0}\n"
        "peers=${LUMA_TAILSCALE_WATCHDOG_PEERS:-}\n"
        f"control_state={ROOT}/control/control.json\n"
        'if [ -n "${LUMA_CONTROL_STATE_DIR:-}" ]; then control_state="$LUMA_CONTROL_STATE_DIR/control.json"; fi\n'
        "state_dir=/run/luma\n"
        "state_file=$state_dir/tailscale-watchdog.failures\n"
        "mkdir -p \"$state_dir\"\n"
        "log() { printf '%s %s\\n' \"$(date -Is)\" \"$*\"; }\n"
        "tcp_probe() {\n"
        "  host=\"$1\"\n"
        "  if command -v nc >/dev/null 2>&1; then\n"
        "    nc -z -w 3 \"$host\" \"$port\" >/dev/null 2>&1\n"
        "  elif command -v timeout >/dev/null 2>&1 && command -v bash >/dev/null 2>&1; then\n"
        "    timeout 3 bash -c \"</dev/tcp/$host/$port\" >/dev/null 2>&1\n"
        "  else\n"
        "    log 'skip: no TCP probe command available'\n"
        "    return 0\n"
        "  fi\n"
        "}\n"
        "is_tailnet_addr() {\n"
        "  case \"$1\" in\n"
        "    100.*) return 0 ;;\n"
        "    fd7a:115c:a1e0:*) return 0 ;;\n"
        "    *) return 1 ;;\n"
        "  esac\n"
        "}\n"
        "if ! systemctl is-active --quiet tailscaled; then\n"
        "  log 'tailscaled inactive; restarting'\n"
        "  systemctl restart tailscaled\n"
        "  echo 0 > \"$state_file\"\n"
        "  exit 0\n"
        "fi\n"
        "if [ -z \"$peers\" ] && command -v python3 >/dev/null 2>&1; then\n"
        f"  peers=$({shlex.quote(sys.executable)} - \"$control_state\" <<'PY'\n"
        "import ipaddress, json, pathlib, sqlite3, sys, time\n"
        "from luma.control.database import decode_payload\n"
        "from luma.errors import LumaError\n"
        "try:\n"
        "    source = pathlib.Path(sys.argv[1])\n"
        "    database = source.with_name('control.sqlite3')\n"
        "    marker = source.with_name('control-sqlite-migration.json')\n"
        "    authority = source.with_name('control-sqlite-authority.json')\n"
        "    if database.exists() or database.is_symlink():\n"
        "        if database.is_symlink():\n"
        "            raise ValueError('invalid database path')\n"
        "        connection = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)\n"
        "        try:\n"
        "            connection.execute('BEGIN')\n"
        "            if connection.execute(\"SELECT 1 FROM database_meta WHERE key='state_initialized'\").fetchone() is None:\n"
        "                raise ValueError('database is not initialized')\n"
        "            if authority.exists():\n"
        "                identity = connection.execute(\"SELECT value FROM database_meta WHERE key='database_id'\").fetchone()\n"
        "                saved = json.loads(authority.read_text(encoding='utf-8'))\n"
        "                if not isinstance(saved, dict) or not identity or saved.get('databaseId') != identity[0]:\n"
        "                    raise ValueError('database identity does not match authority')\n"
        "            records = connection.execute(\"SELECT id,payload FROM control_entities WHERE kind='nodes'\").fetchall()\n"
        "            state = {'nodes': {key: decode_payload(connection, payload, 'control_entities', 'nodes', key) for key, payload in records}}\n"
        "        finally:\n"
        "            connection.close()\n"
        "    elif marker.exists() or authority.exists():\n"
        "        raise ValueError('migrated database is unavailable')\n"
        "    else:\n"
        "        with source.open(encoding='utf-8') as handle:\n"
        "            state = json.load(handle)\n"
        "except (OSError, ValueError, sqlite3.Error, LumaError):\n"
        "    raise SystemExit(0)\n"
        "now = int(time.time())\n"
        "values = set()\n"
        "for record in (state.get('nodes') or {}).values():\n"
        "    if not isinstance(record, dict):\n"
        "        continue\n"
        "    agent = record.get('agent') if isinstance(record.get('agent'), dict) else {}\n"
        "    if agent.get('status') not in {'online', 'ready'} or now - int(agent.get('lastSeen') or 0) > 300:\n"
        "        continue\n"
        "    raw = str(record.get('tailscaleIP') or '').strip()\n"
        "    try:\n"
        "        address = ipaddress.ip_address(raw)\n"
        "    except ValueError:\n"
        "        continue\n"
        "    if address in ipaddress.ip_network('100.64.0.0/10') or raw.lower().startswith('fd7a:115c:a1e0:'):\n"
        "        values.add(raw)\n"
        "print(','.join(sorted(values)))\n"
        "PY\n"
        "  )\n"
        "fi\n"
        "local_ips=$(tailscale ip 2>/dev/null || true)\n"
        "peers=$(printf '%s' \"$peers\" | tr ',' ' ')\n"
        "checked=0\n"
        "bad=0\n"
        "for addr in $peers; do\n"
        "  [ -n \"$addr\" ] || continue\n"
        "  is_tailnet_addr \"$addr\" || continue\n"
        "  is_local=0\n"
        "  for local_addr in $local_ips; do\n"
        "    [ \"$addr\" != \"$local_addr\" ] || is_local=1\n"
        "  done\n"
        "  [ \"$is_local\" -eq 0 ] || continue\n"
        "  checked=$((checked + 1))\n"
        "  if ! tailscale ping --timeout=3s --c 2 \"$addr\" >/dev/null 2>&1; then\n"
        "    bad=$((bad + 1))\n"
        "    log \"tailnet ping failed: $addr\"\n"
        "    continue\n"
        "  fi\n"
        "  if [ \"$port\" -gt 0 ] && ! tcp_probe \"$addr\"; then\n"
        "    bad=$((bad + 1))\n"
        "    log \"tailnet TCP probe failed: $addr:$port\"\n"
        "  fi\n"
        "done\n"
        "if [ \"$checked\" -eq 0 ]; then\n"
        "  log 'skip: no configured reachable Tailscale peers to validate'\n"
        "  exit 0\n"
        "fi\n"
        "if [ \"$bad\" -eq 0 ]; then\n"
        "  echo 0 > \"$state_file\"\n"
        "  exit 0\n"
        "fi\n"
        "count=0\n"
        "[ -f \"$state_file\" ] && count=$(cat \"$state_file\" 2>/dev/null || echo 0)\n"
        "case \"$count\" in ''|*[!0-9]*) count=0 ;; esac\n"
        "count=$((count + 1))\n"
        "echo \"$count\" > \"$state_file\"\n"
        "log \"tailnet TCP unhealthy: $bad/$checked peers failed, consecutive=$count/$threshold\"\n"
        "if [ \"$count\" -ge \"$threshold\" ]; then\n"
        "  log 'restarting tailscaled after consecutive tailnet TCP failures'\n"
        "  systemctl restart tailscaled\n"
        "  echo 0 > \"$state_file\"\n"
        "fi\n"
        "EOF\n"
        f"chmod 755 {ROOT}/watchdog/tailscale-watchdog.sh; "
        + watchdog_environment
        + "cat > /etc/systemd/system/luma-tailscale-watchdog.service <<'EOF'\n"
        "[Unit]\n"
        "Description=Luma Tailscale TCP watchdog\n"
        "After=network-online.target tailscaled.service nomad.service\n"
        "Wants=network-online.target tailscaled.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "EnvironmentFile=-/etc/default/luma-tailscale-watchdog\n"
        f"ExecStart={ROOT}/watchdog/tailscale-watchdog.sh\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
        "EOF\n"
        "cat > /etc/systemd/system/luma-tailscale-watchdog.timer <<'EOF'\n"
        "[Unit]\n"
        "Description=Run Luma Tailscale TCP watchdog\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=2min\n"
        "OnUnitActiveSec=1min\n"
        "AccuracySec=15s\n"
        "Persistent=true\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
        "EOF\n"
        "systemctl daemon-reload; "
        "systemctl enable --now luma-tailscale-watchdog.timer >/dev/null; "
        "systemctl reset-failed luma-tailscale-watchdog.service >/dev/null 2>&1 || true; "
        "systemctl start luma-tailscale-watchdog.service >/dev/null || true"
    )
    return "Tailscale watchdog installed"


def prepare_paths(remote: Executor) -> str:
    remote.sudo(
        f"set -euo pipefail; "
        f"install -d -m 755 {ROOT}/stacks; "
        f"install -d -m 755 {ROOT}/routes; "
        f"install -d -m 700 {ROOT}/control; "
        f"install -d -m 700 {ROOT}/egress-gateway"
    )
    return "Runtime paths ready"


def _bootstrap_node_nomad(
    config: LumaConfig,
    node: NodeConfig,
    profile: Profile,
    *,
    run_egress: bool = True,
    tcp_ports: list[int] | None = None,
    emit: Progress | None = None,
    remote: Executor,
) -> list[str]:
    """Nomad-native manager/single-node bootstrap.

    Reuses building blocks already live-verified on the running cluster:
    install_nomad_node (agent install + config), the core-job renderers, and the
    engine-aware firewall.
    NOTE: the from-scratch orchestration ordering is constructed from those
    verified pieces but a clean-room manager bootstrap is the one path that
    cannot be re-tested without tearing down the live cluster; treat with care.
    """
    results: list[str] = []
    roles = profile.roles if profile else node.roles
    is_server = "nomad-manager" in roles or profile.name == "single-node"
    region = node.region or "cn"
    extra_meta: dict[str, str] = {}
    if "edge" in roles or profile.name == "single-node":
        extra_meta["ingress"] = "true"
    if "egress" in roles:
        extra_meta["egress"] = "true"

    _step(results, emit, "Configure system DNS", lambda: configure_dns(remote))
    _step(results, emit, "Limit journald disk use", lambda: configure_journald_limit(remote))

    # install_nomad_node handles Docker + Tailscale + Nomad agent install/config.
    install_results = install_nomad_node(
        node,
        role="server" if is_server else "client",
        region=region,
        node_name=node.name,
        server_addrs=None if is_server else _nomad_server_addrs(config, node),
        extra_meta=extra_meta,
        emit=emit,
        install_docker_first=True,
    )
    results.extend(install_results)

    _step(results, emit, "Create runtime paths", lambda: prepare_paths(remote))
    http_port, https_port = _traefik_ports(config)
    _step(
        results, emit, "Configure firewall",
        lambda: configure_firewall(remote, http_port=http_port, https_port=https_port,
                                   tcp_ports=tcp_ports, engine="nomad"),
    )
    if is_server:
        _step(results, emit, "Install Tailscale watchdog", lambda: configure_tailscale_watchdog(remote))

    if "edge" in roles or profile.name == "single-node":
        _step(
            results,
            emit,
            "Install Traefik ACME DNS secret",
            lambda: _install_traefik_dns_secret(remote, config),
        )

        def _deploy_traefik_nomad() -> str:
            from .nomad_render import render_traefik_job
            job = render_traefik_job(
                image=_traefik_image(config),
                nomad_addr="http://127.0.0.1:4646",
                acme_email=_acme_email(config),
                cert_resolver=config.cert_resolver,
                http_cert_resolver=_manager_http_cert_resolver(config, None),
                acme_dns_provider=config.acme_dns_provider,
                acme_dns_token_file=TRAEFIK_DNS_TOKEN_FILE if config.acme_dns_provider == "cloudflare" else "",
                acme_domains=config.acme_domains,
                tcp_entrypoints=sorted({int(p) for p in (tcp_ports or [])}),
            )
            _deploy_nomad_job(remote, job, "traefik")
            return _wait_nomad_job(remote, "traefik")
        _step(
            results,
            emit,
            "Deploy Traefik (Nomad)",
            _deploy_traefik_nomad,
            fix="Check `nomad job status traefik` and Traefik logs, then rerun `luma bootstrap --domain <control-domain>`.",
        )

    if run_egress and "egress" in roles:
        def _deploy_egress_nomad() -> str:
            from .nomad_render import render_egress_job
            job = render_egress_job(image=_egress_image(config))
            _deploy_nomad_job(remote, job, "egress")
            return _wait_nomad_job(remote, "egress")
        _step(
            results,
            emit,
            "Deploy egress (Nomad)",
            _deploy_egress_nomad,
            fix="Set EGRESS_SUBSCRIPTION_URL if image pulls fail, then run `luma manager egress` or rerun bootstrap without --skip-egress.",
        )

    return results


def _nomad_server_addrs(config: LumaConfig, node: NodeConfig) -> list[str]:
    """Resolve the Nomad server RPC address(es) a client should join.

    Prefer the manager's Tailscale IP: Nomad advertises over Tailscale and the
    host firewall keeps 4647 off the public interface, so a public IP would not
    be reachable. Fall back to advertise/public/config only if no Tailscale IP
    is recorded.
    """
    manager = config.default_manager()
    host = ""
    if manager is not None:
        host = str(
            manager.raw.get("tailscaleIP")
            or manager.raw.get("advertiseAddr")
            or manager.public_ip
            or ""
        )
    if not host:
        host = str(config.defaults.get("nomadServer") or "")
    if not host:
        raise LumaError("cannot resolve Nomad server address; set defaults.nomadServer or a manager node")
    if ":" not in host:
        host = f"{host}:4647"
    return [host]


def bootstrap_node(
    config: LumaConfig,
    node: NodeConfig,
    profile: Profile,
    *,
    run_egress: bool = True,
    tcp_ports: list[int] | None = None,
    emit: Progress | None = None,
    executor: Executor | None = None,
) -> list[str]:
    remote = executor or RemoteExecutor(node)
    engine = str(config.defaults.get("engine") or "nomad")
    if engine != "nomad":
        raise LumaError("Nomad is the only supported deployment engine")
    return _bootstrap_node_nomad(
        config, node, profile, run_egress=run_egress, tcp_ports=tcp_ports,
        emit=emit, remote=remote,
    )


def bootstrap_manager_local(config: LumaConfig, node: NodeConfig, profile: Profile, domain: str, state: dict[str, object], *, run_egress: bool = True, emit: Progress | None = None, overwrite_control_state: bool = False) -> list[str]:
    remote = LocalExecutor()
    tcp_ports = _state_tcp_relay_ports(state)
    results = bootstrap_node(
        config,
        node,
        profile,
        run_egress=run_egress,
        tcp_ports=tcp_ports,
        emit=emit,
        executor=remote,
    )
    engine = str(config.defaults.get("engine") or "nomad")
    if engine != "nomad":
        raise LumaError("Nomad is the only supported deployment engine")
    manager_node_name = _remember_local_manager_node(state, node, profile, remote)
    state["nomadAddr"] = str(state.get("nomadAddr") or "http://127.0.0.1:4646")
    _step(results, emit, "Prefetch Luma control image", lambda: _prefetch_control_image_for_manager_refresh(remote, config, state=state))
    _step(
        results,
        emit,
        "Sync control DNS",
        lambda: sync_control_dns(config, domain),
        fix="Check CLOUDFLARE_API_TOKEN, zone access, and LUMA_DNS_EDGE_TARGET, then rerun `luma bootstrap`.",
    )
    cutover = {"pending": False}
    def install_state() -> str:
        result = install_control_state(remote, state, overwrite=overwrite_control_state, secret_names=_manager_secret_names(config))
        cutover["pending"] = result.endswith("(legacy cutover pending)")
        return result
    _step(results, emit, "Install control state", install_state)
    _step(results, emit, "Install control config", lambda: install_control_config(remote, config, node))
    _step(results, emit, "Write control route", lambda: _write_control_route(remote, config, domain, node))
    _step(
        results,
        emit,
        "Deploy Luma control API",
        lambda: deploy_control_stack(remote, config, domain, emit=emit, require_pull_egress=run_egress, node_name=manager_node_name, control_image_prepared=True, **({"allow_auto_revert": False} if cutover["pending"] else {})),
        fix=(
            "Build and publish the Luma control image, then rerun bootstrap manager. "
            "For mainland managers using the default GHCR image, configure EGRESS_SUBSCRIPTION_URL "
            "and do not use --skip-egress."
        ),
    )
    return results


def _write_control_route(remote: Executor, config: LumaConfig, domain: str, node: NodeConfig) -> str:
    """Write the Traefik file-provider route for luma-control (Nomad engine).

    The control job listens on host :8080 on the manager; Traefik reaches it over the
    manager's Tailscale IP. Without this route the control domain is unreachable
    (the job has no nomad-provider tags), so this closes the bootstrap gap.
    """
    # Traefik and Control share the manager host; keep the raw HTTP API local.
    target = "127.0.0.1"
    entrypoint = config.entrypoint
    cert_resolver = config.cert_resolver
    route_yaml = (
        "http:\n"
        "  routers:\n"
        "    luma-control:\n"
        f"      rule: Host(`{domain}`)\n"
        "      entryPoints:\n"
        f"      - {entrypoint}\n"
        "      tls:\n"
        f"        certResolver: {cert_resolver}\n"
        "      service: luma-control\n"
        "  services:\n"
        "    luma-control:\n"
        "      loadBalancer:\n"
        "        servers:\n"
        f"        - url: http://{target}:8080\n"
    )
    _atomic_write_route(remote, "luma-control.yml", route_yaml)
    from .observe_grafana import grafana_route_yaml
    grafana_yaml = grafana_route_yaml(domain, entrypoint=entrypoint, cert_resolver=cert_resolver)
    _atomic_write_route(remote, "luma-observe-grafana.yml", grafana_yaml)
    return f"Control route written: {domain} -> {target}:8080"


def _atomic_write_route(remote: Executor, filename: str, content: str) -> None:
    """Decode a Traefik route file in a sibling staging directory and rename atomically."""
    b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
    routes_dir = f"{ROOT}/routes"
    staging_dir = f"{ROOT}/.luma-route-staging"
    target = f"{routes_dir}/{filename}"
    remote.sudo(
        f"set -e; install -d -m 755 {shlex.quote(routes_dir)}; "
        f"install -d -m 700 {shlex.quote(staging_dir)}; "
        f"tmp=$(mktemp {shlex.quote(staging_dir)}/{shlex.quote(filename)}.XXXXXX); "
        'trap \'rm -f "$tmp"\' EXIT; '
        f"printf '%s' {shlex.quote(b64)} | base64 -d > \"$tmp\"; "
        'chmod 0644 "$tmp"; '
        f"mv -f \"$tmp\" {shlex.quote(target)}"
    )


def _state_tcp_relay_ports(state: dict[str, object]) -> list[int]:
    deployments = state.get("deployments") if isinstance(state.get("deployments"), dict) else {}
    ports: set[int] = set()
    for bucket_name in ("services", "compose"):
        bucket = deployments.get(bucket_name) if isinstance(deployments.get(bucket_name), dict) else {}
        for record in bucket.values():
            if not isinstance(record, dict):
                continue
            if str(record.get("status") or "") != "active":
                continue
            for port in record.get("tcpRelayPorts") or []:
                try:
                    parsed = int(port)
                except (TypeError, ValueError):
                    continue
                if parsed > 0:
                    ports.add(parsed)
    return sorted(ports)


def sync_nomad_tailscale_service_metadata(
    remote: Executor, *, strict: bool = True
) -> str:
    """Publish every ready Nomad client's mesh address as dynamic metadata.

    Static metadata is written by new Luma node installs. This manager-side
    reconciliation migrates already joined nodes immediately, without an SSH
    restart of every Nomad client, and is safe to repeat on each manager update.
    """
    from .nomad_security import SECURITY_ROOT
    profile = remote.sudo_result(f"test -f {SECURITY_ROOT}/cluster.json && cat {SECURITY_ROOT}/cluster.json")
    if profile.code == 0 and profile.output.strip() and json.loads(profile.output).get("aclRequired"):
        return "Static Nomad mesh metadata is managed by reviewed node configurations"
    result = remote.run_result("nomad node status -json", timeout=30)
    if result.code != 0:
        raise LumaError(f"unable to list Nomad nodes for Tailscale metadata sync: {result.output.strip()}")
    try:
        rows = json.loads(result.output)
    except json.JSONDecodeError as exc:
        raise LumaError("Nomad node list returned invalid JSON during Tailscale metadata sync") from exc
    if not isinstance(rows, list):
        raise LumaError("Nomad node list returned an invalid shape during Tailscale metadata sync")

    applied = 0
    skipped = 0
    deferred = 0
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or str(row.get("Status") or "").lower() != "ready":
            continue
        node_id = str(row.get("ID") or "").strip()
        raw_address = str(row.get("Address") or "").strip()
        if not node_id or node_id in seen:
            continue
        seen.add(node_id)
        try:
            address = str(ipaddress.ip_address(raw_address))
        except ValueError:
            skipped += 1
            continue
        command = (
            "nomad node meta apply "
            f"-node-id {shlex.quote(node_id)} "
            f"{shlex.quote('luma_tailscale_ip=' + address)}"
        )
        updated = remote.run_result(command, timeout=30)
        if updated.code != 0:
            if strict:
                raise LumaError(
                    f"unable to publish Tailscale service address for Nomad node {node_id}: "
                    f"{updated.output.strip()}"
                )
            deferred += 1
            continue
        applied += 1
    suffix = f"; {skipped} ready node(s) skipped without a valid mesh address" if skipped else ""
    if deferred:
        suffix += f"; {deferred} unreachable node(s) deferred for the next reconciliation"
    return f"Nomad Tailscale service metadata applied to {applied} ready node(s){suffix}"


def refresh_manager_control_local(config: LumaConfig, node: NodeConfig, domain: str, state: dict[str, object], *, emit: Progress | None = None) -> list[str]:
    remote = LocalExecutor()
    results: list[str] = []
    state["domain"] = domain
    engine = str(config.defaults.get("engine") or "nomad")
    if engine != "nomad":
        raise LumaError("Nomad is the only supported deployment engine")
    tcp_ports = _state_tcp_relay_ports(state)
    manager_node_name = _remember_local_manager_node(state, node, None, remote)
    _step(
        results,
        emit,
        "Prefetch Luma control image",
        lambda: _prefetch_control_image_for_manager_refresh(remote, config, state=state),
    )
    _step(results, emit, "Install Tailscale watchdog", lambda: configure_tailscale_watchdog(remote))
    _step(results, emit, "Limit journald disk use", lambda: configure_journald_limit(remote))
    _step(
        results,
        emit,
        "Sync Nomad Tailscale service metadata",
        lambda: sync_nomad_tailscale_service_metadata(remote, strict=False),
    )
    http_port, https_port = _traefik_ports(config)
    _step(
        results,
        emit,
        "Refresh firewall TCP relay ports",
        lambda: configure_firewall(remote, http_port=http_port, https_port=https_port, tcp_ports=tcp_ports, engine="nomad", nomad_peers=sorted({str(n.get("tailscaleIP")) for n in (state.get("nodes") or {}).values() if isinstance(n, dict) and n.get("tailscaleIP")})),
    )
    if "edge" in node.roles:
        _step(
            results,
            emit,
            "Install Traefik ACME DNS secret",
            lambda: _install_traefik_dns_secret(remote, config, state=state),
        )

        def _deploy_traefik_nomad() -> str:
            from .nomad_render import render_traefik_job
            job = render_traefik_job(
                image=_traefik_image(config),
                nomad_addr=str(state.get("nomadAddr") or config.defaults.get("nomadAddr") or "http://127.0.0.1:4646"),
                acme_email=_acme_email(config),
                cert_resolver=config.cert_resolver,
                http_cert_resolver=_manager_http_cert_resolver(config, state),
                acme_dns_provider=config.acme_dns_provider,
                acme_dns_token_file=TRAEFIK_DNS_TOKEN_FILE if config.acme_dns_provider == "cloudflare" else "",
                acme_domains=config.acme_domains,
                tcp_entrypoints=tcp_ports,
            )
            _deploy_nomad_job(remote, job, "traefik")
            return _wait_nomad_job(remote, "traefik")

        _step(results, emit, "Refresh Traefik ingress", _deploy_traefik_nomad)
    cutover = {"pending": False}
    def install_state() -> str:
        result = install_control_state(remote, state, secret_names=_manager_secret_names(config))
        cutover["pending"] = result.endswith("(legacy cutover pending)")
        return result
    _step(results, emit, "Install control state", install_state)
    _step(results, emit, "Install control config", lambda: install_control_config(remote, config, node))
    _step(results, emit, "Refresh local Control route", lambda: _write_control_route(remote, config, domain, node))
    _step(
        results,
        emit,
        "Refresh Luma control API",
        lambda: deploy_control_stack(
            remote,
            config,
            domain,
            emit=emit,
            node_name=manager_node_name,
            control_image_prepared=True,
            **({"allow_auto_revert": False} if cutover["pending"] else {}),
        ),
        fix="Check luma-control service logs and rerun luma update manager",
    )
    return results


def _manager_canonical_node_name(node: NodeConfig, *, hostname: str, nomad_name: str) -> str:
    configured = str(node.name or "").strip()
    node_host = str(node.host or "").strip()
    host_aliases = {hostname, node_host, "localhost", "127.0.0.1", "::1"}
    if configured and configured not in host_aliases:
        return configured
    if nomad_name and nomad_name != hostname:
        return nomad_name
    return configured or nomad_name or hostname


def _remember_local_manager_node(state: dict[str, object], node: NodeConfig, profile: Profile | None, remote: Executor) -> str:
    hostname = local_host_name(remote)
    nomad_name, node_id = local_nomad_node_info(remote)
    canonical_name = _manager_canonical_node_name(node, hostname=hostname, nomad_name=nomad_name)
    labels = {**(profile.labels if profile else {"region": node.region})}
    roles = profile.roles if profile else node.roles
    for role in roles:
        labels[f"role.{role}"] = "true"
    labels["luma.node.name"] = canonical_name
    if node_id:
        labels["luma.node.id"] = node_id
    region = str(labels.get("region") or node.region or "cn")
    aliases = {
        value
        for value in (hostname, nomad_name, node.host)
        if value and value != canonical_name
    }
    values: dict[str, object] = {
        "region": region,
        "status": "manager",
        "displayName": canonical_name,
        "hostname": hostname,
        "labels": labels,
        "nomadRole": "server",
        "nomadServer": True,
        "aliases": sorted(aliases),
    }
    if node_id:
        values["nodeId"] = node_id
        values["nomadNodeId"] = node_id
    tailscale_ip = _tailscale_ip(remote)
    if tailscale_ip:
        values["tailscaleIP"] = tailscale_ip
    nodes = state.setdefault("nodes", {})
    if not isinstance(nodes, dict):
        nodes = {}
        state["nodes"] = nodes
    current = nodes.get(canonical_name) if isinstance(nodes.get(canonical_name), dict) else {}
    legacy = nodes.get(hostname) if hostname != canonical_name and isinstance(nodes.get(hostname), dict) else {}
    merged_aliases = set(values["aliases"])
    for source in (legacy, current):
        raw_aliases = source.get("aliases") if isinstance(source, dict) else []
        if isinstance(raw_aliases, list):
            merged_aliases.update(str(alias) for alias in raw_aliases if alias and str(alias) != canonical_name)
    values["aliases"] = sorted(merged_aliases)
    nodes[canonical_name] = {**legacy, **current, **values}
    if hostname != canonical_name:
        nodes.pop(hostname, None)
    if node.name and node.name != hostname:
        alias_values = {**values, "displayName": node.name}
        nodes[node.name] = {**(nodes.get(node.name) if isinstance(nodes.get(node.name), dict) else {}), **alias_values}
    return canonical_name


def install_nomad_node(
    node: NodeConfig,
    *,
    role: str,
    region: str,
    node_name: str,
    server_addrs: list[str] | None = None,
    extra_meta: dict[str, str] | None = None,
    emit: Progress | None = None,
    install_docker_first: bool = True,
    egress_proxy: str | None = None,
    tailscale_authkey: str | None = None,
    insecure_registries: list[str] | None = None,
    security: dict[str, Any] | None = None,
) -> list[str]:
    """Install and start a Nomad agent on the local node.

    Auto-detects node facts (Tailscale IP, OS/arch, Apple-Silicon CPU) and
    generates the agent config via nomad_node, so the operator just runs the
    command and types their password once — zero hand-tuning. The shell steps
    mirror steps validated by hand on Linux and macOS nodes.
    NOTE: constructed to match those hand-verified steps; pending a fresh-node
    live test before being wired as the default join path.
    """
    import base64

    from . import nomad_node
    from .nomad_security import ADMIN_ROOT, SECURITY_ROOT, rpc_host
    from .nomad_firewall import install_guard, network_policy

    remote = LocalExecutor()
    results: list[str] = []
    if role == "client" and (not security or security.get("schema") != 1 or not security.get("aclRequired")):
        raise LumaError("secure node join requires a prepared Control with nomad-security-v1 and ACL enabled; finish the manager migration first")
    security = dict(security or {"schema": 1, "aclRequired": True, "nomadVersion": nomad_node.NOMAD_VERSION, "trustedHost": role == "server"})
    if security.get("nomadVersion") != nomad_node.NOMAD_VERSION:
        raise LumaError("new node joins require the reviewed Nomad release; use the security migration plan for legacy nodes")
    old = remote.sudo_result(f"test -f /etc/nomad.d/nomad.hcl && test ! -f {SECURITY_ROOT}/node.json && echo unmanaged-config")
    if "unmanaged-config" in old.output:
        raise LumaError("existing Nomad config has not been migrated; bootstrap/join will not replace its ACL, TLS or storage settings; use luma security prepare-node/apply-node")
    previous = remote.sudo_result(f"test -f {SECURITY_ROOT}/node.json && cat {SECURITY_ROOT}/node.json")
    previous_profile = json.loads(previous.output) if previous.code == 0 and previous.output.strip() else {}
    fresh_manager = role == "server" and not previous_profile
    if previous_profile and previous_profile.get("trustedHost") != bool(security.get("trustedHost")):
        raise LumaError("rejoin would change this node's host-access or TLS profile; prepare a reviewed node bundle instead")
    if install_docker_first:
        _step(
            results,
            emit,
            "Install Docker",
            lambda: install_docker(remote),
            fix="Ensure sudo works and the host can reach the Docker apt/yum mirrors, then rerun bootstrap or `luma node join`.",
        )
    _step(
        results,
        emit,
        "Install and connect Tailscale",
        lambda: setup_tailscale(node, authkey=tailscale_authkey, executor=remote),
        fix="Run: luma node tailscale",
    )

    os_name = nomad_node.detect_os()
    if insecure_registries:
        from .registry_access import configure_join_registries

        _step(
            results, emit, "Configure managed registry access",
            lambda: configure_join_registries(insecure_registries, executor=remote, os_name=os_name),
        )
    arch = os.uname().machine
    tailscale_ip = _tailscale_ip(remote) or ""
    if not tailscale_ip:
        raise LumaError(
            "could not detect this node's Tailscale IPv4; run `luma node tailscale` then rerun"
        )
    cpu_override = nomad_node.detect_cpu_total_compute(os_name, run=_subprocess_capture)
    server_peers = [rpc_host(a) for a in (server_addrs or [])]
    policy = network_policy(
        os_name=os_name, address=tailscale_ip, rpc_peers=server_peers, http_peers=server_peers,
        interface=_mac_mesh_interface(remote, tailscale_ip, peer=server_peers[0] if server_peers else "") if os_name == "darwin" else "",
    )
    if previous_profile:
        saved_network = remote.sudo_result(f"test -f {SECURITY_ROOT}/network.json && cat {SECURITY_ROOT}/network.json")
        if saved_network.code != 0:
            raise LumaError("existing secure node has no network policy; repair it with a reviewed bundle")
        policy = json.loads(saved_network.output)
        if policy.get("address") != tailscale_ip:
            raise LumaError("this node's mesh address changed; prepare a reviewed network migration")
    _step(results, emit, "Establish Nomad network boundary", lambda: install_guard(remote, policy))
    from .nomad_pki import tls_paths
    tls = tls_paths(ADMIN_ROOT / "tls")
    if role == "server":
        _step(results, emit, "Provision Nomad TLS identities", lambda: remote.sudo(shlex.join([sys.executable, "-m", "luma.nomad_admin", "prepare-pki", "--address", tailscale_ip])))
    else:
        bundle = security.get("tlsBundle") or {}
        if not all(bundle.get(key) for key in ("ca", "cert", "key")):
            raise LumaError("Control did not provide the node's authenticated Nomad TLS identity")
        for name in ("ca", "cert", "key"):
            remote.write_secret(str(bundle[name]), str(ADMIN_ROOT / "tls" / (name + ".pem")))
    remote.write_secret(json.dumps({"http": True, "address": tailscale_ip}), str(SECURITY_ROOT / "transport.json"))
    config_hcl = nomad_node.render_agent_config(
        os_name=os_name,
        role=role,
        tailscale_ip=tailscale_ip,
        region=region,
        node_name=node_name,
        server_addrs=server_addrs,
        cpu_total_compute=cpu_override,
        extra_meta=extra_meta,
        trusted_host=bool(security.get("trustedHost")),
        client_enabled=not fresh_manager,
        tls=tls,
    )
    install = nomad_node.install_nomad_commands(os_name=os_name, arch=arch, config_hcl=config_hcl)

    # CN nodes cannot reach releases.hashicorp.com / GitHub directly; route the
    # binary + CNI downloads through the egress proxy when one is provided
    # (workers derive it from the manager's Tailscale IP).
    proxy = f"https_proxy={shlex.quote(egress_proxy)} http_proxy={shlex.quote(egress_proxy)} " if egress_proxy else ""

    def _install_binary() -> str:
        url = install["download_url"]
        version_regex = rf"^Nomad v?{re.escape(nomad_node.NOMAD_VERSION)}([^0-9.]|$)"
        output = remote.sudo(
            "set -e; "
            "if command -v nomad >/dev/null 2>&1 "
            f"&& nomad version 2>/dev/null | head -n 1 | grep -Eq {shlex.quote(version_regex)}; then "
            "echo luma_nomad_binary_present; "
            "elif command -v nomad >/dev/null 2>&1; then "
            "echo 'Nomad binary differs from the reviewed release; use an explicit migration, never an implicit downgrade' >&2; exit 1; "
            "else "
            "work=$(mktemp -d /tmp/luma-nomad-install.XXXXXX); trap 'rm -rf \"$work\"' EXIT; "
            f"{proxy}curl --proto '=https' --tlsv1.2 -fsSL {shlex.quote(url)} -o \"$work/nomad.zip\"; "
            "if command -v sha256sum >/dev/null 2>&1; then actual=$(sha256sum \"$work/nomad.zip\" | cut -d ' ' -f 1); "
            "else actual=$(shasum -a 256 \"$work/nomad.zip\" | cut -d ' ' -f 1); fi; "
            f"test \"$actual\" = {shlex.quote(install['sha256'])} || {{ echo 'Nomad checksum mismatch' >&2; exit 1; }}; "
            "command -v unzip >/dev/null 2>&1 || (apt-get update -qq && apt-get install -y -qq unzip); "
            "unzip -q \"$work/nomad.zip\" nomad -d \"$work\"; install -m 755 \"$work/nomad\" /usr/local/bin/nomad; "
            "echo luma_nomad_binary_installed; "
            "fi"
        )
        if "luma_nomad_binary_present" in output:
            return "Nomad binary already installed"
        return "Nomad binary installed"

    _step(
        results,
        emit,
        "Install Nomad binary",
        _install_binary,
        fix="If HashiCorp downloads fail, set EGRESS_SUBSCRIPTION_URL on a mainland manager and rerun bootstrap.",
    )

    def _write_config() -> str:
        cfg_b64 = base64.b64encode(install["config"].encode("utf-8")).decode("ascii")
        unit_b64 = base64.b64encode(install["service_unit"].encode("utf-8")).decode("ascii")
        cmds = "set -e; umask 077; install -d -m 700 /etc/nomad.d /opt/nomad/data; "
        cmds += f"echo {cfg_b64} | base64 -d > /etc/nomad.d/nomad.hcl; "
        if install["service_kind"] == "systemd":
            cmds += (
                "if [ -f /etc/systemd/system/nomad.service ]; then "
                "cp -a /etc/systemd/system/nomad.service "
                "/etc/systemd/system/nomad.service.luma-backup-$(date +%Y%m%d%H%M%S); "
                "fi; "
            )
            cmds += f"echo {unit_b64} | base64 -d > /etc/systemd/system/nomad.service"
        else:
            cmds += f"echo {unit_b64} | base64 -d > /Library/LaunchDaemons/io.luma.nomad.plist"
        remote.sudo(cmds)
        remote.sudo("nomad config validate /etc/nomad.d")
        return "Nomad config written"

    _step(results, emit, "Write Nomad config", _write_config)

    if os_name != "darwin":
        def _install_cni() -> str:
            # Bridge mode (Linux) requires CNI plugins + bridge netfilter.
            cni_url = nomad_node.cni_plugins_url(arch)
            cni_sha256 = nomad_node.cni_plugins_sha256(arch)
            remote.sudo(
                "set -e; if [ ! -f /opt/cni/bin/bridge ]; then mkdir -p /opt/cni/bin; "
                "work=$(mktemp -d /tmp/luma-cni-install.XXXXXX); trap 'rm -rf \"$work\"' EXIT; "
                f"{proxy}curl --proto '=https' --tlsv1.2 -fsSL {shlex.quote(cni_url)} -o \"$work/cni.tgz\"; "
                f"printf '%s  %s\\n' {shlex.quote(cni_sha256)} \"$work/cni.tgz\" | sha256sum -c -; "
                "tar -C /opt/cni/bin -xzf \"$work/cni.tgz\"; fi; "
                "modprobe bridge; modprobe br_netfilter; "
                "printf '%s\\n' bridge br_netfilter > /etc/modules-load.d/luma-nomad-cni.conf; "
                "printf '%s\\n' 'net.bridge.bridge-nf-call-iptables=1' 'net.bridge.bridge-nf-call-ip6tables=1' > /etc/sysctl.d/99-luma-nomad-cni.conf; "
                "sysctl -p /etc/sysctl.d/99-luma-nomad-cni.conf >/dev/null"
            )
            return "CNI plugins installed"

        _step(results, emit, "Install CNI plugins", _install_cni)

    if role == "client":
        import uuid
        reader = str(security.get("agentToken") or "")
        try:
            uuid.UUID(reader)
        except ValueError:
            raise LumaError("Control did not return a valid scoped Nomad agent credential") from None
        introduction = str(security.get("introToken") or "")
        if not introduction:
            raise LumaError("Control did not return a node introduction identity")
        remote.sudo(f"install -d -m 700 {ADMIN_ROOT}")
        remote.write_secret(reader + "\n", str(ADMIN_ROOT / "agent.token"))
        remote.write_secret(introduction + "\n", "/opt/nomad/data/client/intro_token.jwt")
        remote.write_secret(json.dumps({"schema": 1, "aclRequired": True, "tlsRequired": True, "nomadVersion": nomad_node.NOMAD_VERSION}) + "\n", str(SECURITY_ROOT / "cluster.json"))

    def _start_service() -> str:
        if install["service_kind"] == "systemd":
            # Use `restart`, not `enable --now`. `--now` only does enable+start,
            # and `start` is a no-op on an already-running unit — so re-running
            # bootstrap/join after _write_config rewrote nomad.hcl (changed
            # region / ingress / egress meta, or a new HCL layout from a newer
            # CLI) would leave the live agent serving the OLD config while still
            # reporting success. `restart` re-reads the config on a running unit
            # and also starts a stopped one, matching the macOS unload+load path.
            # A Nomad client restart does not kill running allocations (docker
            # tasks survive and the agent re-attaches).
            remote.sudo(
                "systemctl daemon-reload && systemctl enable nomad && "
                "(systemctl reset-failed nomad || true) && systemctl restart nomad"
            )
        else:
            from .launchd import restart_service
            restart_service(remote, label="io.luma.nomad", plist="/Library/LaunchDaemons/io.luma.nomad.plist")
        return "Nomad agent started"

    _step(
        results,
        emit,
        "Start Nomad agent",
        _start_service,
        fix="Inspect `journalctl -u nomad` (or launchd on macOS), then rerun bootstrap/`luma node join`.",
    )
    if fresh_manager:
        # No client starts before ACL bootstrap. Strict introduction therefore
        # has no first-node exemption and no unauthenticated enrollment window.
        deadline = time.monotonic() + 60
        while True:
            initialized = remote.sudo_result(shlex.join([sys.executable, "-m", "luma.nomad_admin", "bootstrap-manager", "--node", node_name]))
            if initialized.code == 0:
                break
            if time.monotonic() >= deadline:
                raise LumaError("Nomad ACL initialization did not complete; administrator credentials were preserved on this host for recovery")
            time.sleep(2)
        config_hcl = nomad_node.render_agent_config(os_name=os_name, role=role, tailscale_ip=tailscale_ip, region=region, node_name=node_name, server_addrs=server_addrs, cpu_total_compute=cpu_override, extra_meta=extra_meta, trusted_host=True, tls=tls)
        install["config"] = config_hcl
        _write_config()
        _start_service()
    import hashlib
    remote.write_secret(json.dumps({"schema": 1, "node": node_name, "role": role, "aclRequired": True, "nomadVersion": nomad_node.NOMAD_VERSION, "trustedHost": bool(security.get("trustedHost")), "tls": tls, "configSHA256": hashlib.sha256(install["config"].encode()).hexdigest()}) + "\n", str(SECURITY_ROOT / "node.json"))
    _step(
        results,
        emit,
        "Verify Nomad node",
        lambda: verify_local_nomad_node(remote, http_addrs=[tailscale_ip]),
        fix="Wait for Nomad to listen on the Tailscale IP, then rerun the same command. `luma doctor` reports node readiness.",
    )
    _step(results, emit, "Verify Nomad security defaults", lambda: remote.sudo(shlex.join([sys.executable, "-m", "luma.nomad_admin", "verify-node"])))
    return results


def verify_local_nomad_node(remote: Executor | None = None, *, http_addrs: list[str] | None = None) -> str:
    remote = remote or LocalExecutor()
    candidates = ["127.0.0.1"]
    for addr in http_addrs or []:
        value = str(addr or "").strip()
        if value and value not in candidates:
            candidates.append(value)
    probes = " || ".join(
        shlex.join([sys.executable, "-m", "luma.nomad_admin", "local-info", "--address", f"http://{addr}:4646"]) + " >/dev/null 2>&1"
        for addr in candidates
    )
    deadline = time.monotonic() + 30
    while True:
        result = remote.sudo_result(f"({probes}) && echo ready || echo waiting")
        if "ready" in result.output:
            return "Nomad agent ready"
        if time.monotonic() >= deadline:
            break
        time.sleep(3)
    raise LumaError(
        f"Nomad agent did not become ready within 30s on {', '.join(candidates)}. Check `journalctl -u nomad` "
        "(Linux) or /var/log/nomad.log (macOS)."
    )


def _subprocess_capture(cmd: list[str]) -> str | None:
    import subprocess as _sp

    try:
        out = _sp.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, _sp.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _last_command_value(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return ""
    line = lines[-1]
    if line.startswith("[sudo]") and ":" in line:
        return line.split(":", 1)[-1].strip()
    return line


def _tailscale_ip(remote: Executor) -> str | None:
    result = remote.run_result("command -v tailscale >/dev/null 2>&1 && tailscale ip -4 2>/dev/null | head -1")
    if result.code != 0:
        return None
    value = _last_command_value(result.output)
    return value or None


def tailscale_device_id(remote: Executor, address: str) -> str:
    """Return the stable Tailscale device ID for this host's current address."""
    if not address:
        return ""
    try:
        result = remote.run_result("tailscale status --json", timeout=5)
        if result.code == 0:
            status = json.loads(result.output)
            if status["BackendState"] == "Running" and address in status["TailscaleIPs"]:
                device_id = status["Self"]["ID"]
                if isinstance(device_id, str):
                    return device_id
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return ""


def _is_loopback_host(host: str) -> bool:
    return host in {"127.0.0.1", "localhost", "::1"}


def _is_tailscale_manager_addr(manager_addr: str) -> bool:
    host = manager_addr.rsplit(":", 1)[0] if manager_addr.count(":") == 1 else manager_addr
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address in ipaddress.ip_network("100.64.0.0/10")


def local_host_name(remote: Executor | None = None) -> str:
    remote = remote or LocalExecutor()
    result = remote.run_result("hostname -s 2>/dev/null || hostname 2>/dev/null || true")
    return _last_command_value(result.output) or os.uname().nodename


def local_nomad_node_info(remote: Executor | None = None) -> tuple[str, str]:
    remote = remote or LocalExecutor()
    result = remote.sudo_result(shlex.join([sys.executable, "-m", "luma.nomad_admin", "local-info"]))
    if result.code != 0 or not result.output.strip():
        return local_host_name(remote), ""
    try:
        data = json.loads(result.output)
    except json.JSONDecodeError:
        return local_host_name(remote), ""
    node_id = str(data.get("ID") or "").strip()
    meta = data.get("Meta") if isinstance(data.get("Meta"), dict) else {}
    node_name = str(meta.get("luma_node_name") or data.get("Name") or "").strip()
    return node_name or local_host_name(remote), node_id


def _parse_key_values(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    key = ""
    value_parts: list[str] = []
    for part in text.split():
        if "=" in part:
            if key:
                values[key] = " ".join(value_parts)
            key, value = part.split("=", 1)
            value_parts = [value]
        elif key:
            value_parts.append(part)
    if key:
        values[key] = " ".join(value_parts)
    return values


def _docker(remote: Executor, command: str) -> str:
    if _is_darwin(remote):
        return remote.run(command)
    return remote.sudo(command)


def _is_darwin(remote: Executor) -> bool:
    return _uname(remote) == "Darwin"


def _uname(remote: Executor) -> str:
    result = remote.run_result("uname -s")
    if result.code != 0:
        return ""
    return result.output.strip().splitlines()[-1]


def setup_egress(config: LumaConfig, node: NodeConfig, subscription_url: str, *, emit: Progress | None = None, executor: Executor | None = None) -> list[str]:
    remote = executor or RemoteExecutor(node)
    results: list[str] = []
    config_text = minimal_mihomo_config_from_url(subscription_url)
    _step(results, emit, "Configure system DNS", lambda: configure_dns(remote))
    _step(results, emit, "Create egress runtime paths", lambda: prepare_paths(remote))
    _step(results, emit, "Write egress config secret", lambda: remote.write_secret(config_text, f"{ROOT}/egress-gateway/config.yaml"))
    _step(
        results,
        emit,
        "Disable Docker daemon proxy for egress bootstrap",
        lambda: _disable_docker_proxy(remote),
    )
    _step(
        results,
        emit,
        "Pull egress image without Docker daemon proxy",
        lambda: _pull_image(remote, _egress_image(config)),
        fix="Check defaults.images.egressGateway or LUMA_DOCKER_MIRROR points to a reachable image",
    )
    _step(
        results,
        emit,
        "Deploy egress gateway",
        lambda: _deploy_egress_nomad(remote, config),
        fix="Run: luma manager egress",
    )
    _step(
        results,
        emit,
        "Install public port guards",
        lambda: configure_public_port_guards(remote, restrict_nomad_public=(_tailscale_ip(remote) is not None), engine="nomad"),
    )
    _step(
        results,
        emit,
        "Configure Docker daemon proxy",
        lambda: _configure_docker_proxy(remote),
    )
    _step(
        results,
        emit,
        "Refresh core services",
        lambda: _refresh_core_services(remote),
    )
    return results


def _disable_docker_proxy(remote: Executor) -> str:
    remote.sudo(
        "set -euo pipefail; "
        "rm -f /etc/systemd/system/docker.service.d/http-proxy.conf; "
        "systemctl daemon-reload; "
        "systemctl restart docker"
    )
    return "Docker daemon proxy disabled for egress bootstrap"


def _configure_docker_proxy(remote: Executor) -> str:
    remote.sudo(
        "set -euo pipefail; "
        "mkdir -p /etc/systemd/system/docker.service.d; "
        "cat > /etc/systemd/system/docker.service.d/http-proxy.conf <<'EOF'\n"
        "[Service]\n"
        f"Environment=\"HTTP_PROXY={EGRESS_PROXY_URL}\"\n"
        f"Environment=\"HTTPS_PROXY={EGRESS_PROXY_URL}\"\n"
        f"Environment=\"NO_PROXY={EGRESS_NO_PROXY}\"\n"
        "EOF\n"
        "systemctl daemon-reload; "
        "systemctl restart docker"
    )
    return "Docker daemon proxy configured"


def _refresh_core_services(remote: Executor) -> str:
    # Restart each running core job but don't abort the whole refresh if one
    # fails; instead print the failed job names so the caller can surface them
    # rather than silently reporting success on a failed restart.
    output = remote.sudo(
        "for job in traefik egress luma-control; do "
        f"{shlex.quote(sys.executable)} -m luma.nomad_admin exec -- job status \"$job\" >/dev/null 2>&1 || continue; "
        f"{shlex.quote(sys.executable)} -m luma.nomad_admin exec -- job restart -yes \"$job\" >/dev/null 2>&1 || echo \"$job\"; "
        "done"
    )
    failed = [line.strip() for line in output.splitlines() if line.strip()]
    if failed:
        return "Core services refresh failed for: " + ", ".join(failed)
    return "Core services refresh requested"


def _deploy_egress_nomad(remote: Executor, config: LumaConfig) -> list[str]:
    from .nomad_render import render_egress_job

    job = render_egress_job(image=_egress_image(config))
    return [
        _deploy_nomad_job(remote, job, "egress"),
        _wait_nomad_job(remote, "egress"),
    ]
