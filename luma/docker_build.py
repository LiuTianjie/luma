"""Docker Buildx, auth config, and manifest discovery helpers for local builds.

Extracted from ``luma.agent`` so ``luma build local`` and build prerequisites
no longer depend on the node agent runtime.
"""
from __future__ import annotations

import base64
import codecs
import contextlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, Mapping

from .build_capabilities import NATIVE_ARM_BUILD_CAPABILITY, native_arm_build_platform
from .errors import LumaError
from .local import LocalResult
from .service import build_target, slugify


class TaskCanceled(LumaError):
    """Raised when cancellation of a running task or build is requested."""


DEFAULT_BUILDX_CONFIG = Path.home() / ".local" / "state" / "luma" / "buildx"

_MAX_STREAM_OUTPUT_CHARS = 2 * 1024 * 1024
_MAX_STREAM_LINE_CHARS = 64 * 1024
_STREAM_READ_CHUNK_BYTES = 8192

_BUILDX_AVAILABLE: bool | None = None
_COMPOSE_BUILD_ARG_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def _luma_buildx_state_root() -> Path:
    return Path(str(os.environ.get("LUMA_BUILDX_CONFIG") or DEFAULT_BUILDX_CONFIG)).expanduser()


def _docker_binary() -> str | None:
    docker = shutil.which("docker")
    if docker:
        return docker
    for candidate in (
        "/usr/local/bin/docker",
        "/opt/homebrew/bin/docker",
        "/Applications/OrbStack.app/Contents/MacOS/xbin/docker",
        "/Applications/Docker.app/Contents/Resources/bin/docker",
    ):
        if os.path.exists(candidate):
            return candidate
    return None


def _docker_cli_plugin_dirs() -> list[str]:
    # launchd agents run as root, and builds use an isolated DOCKER_CONFIG.
    # Neither can depend on the logged-in user's Docker plugin symlinks.
    directories = [
        os.path.expanduser("~/.docker/cli-plugins"),
        "/usr/local/lib/docker/cli-plugins",
        "/usr/lib/docker/cli-plugins",
        "/usr/libexec/docker/cli-plugins",
        "/opt/homebrew/lib/docker/cli-plugins",
        "/Applications/Docker.app/Contents/Resources/cli-plugins",
        "/Applications/OrbStack.app/Contents/MacOS/xbin",
    ]
    binary = shutil.which("docker-buildx")
    if binary:
        directories.insert(0, str(Path(binary).parent))
    return list(dict.fromkeys(d for d in directories if os.path.isfile(os.path.join(d, "docker-buildx"))))


def _docker_buildx_available() -> bool:
    global _BUILDX_AVAILABLE
    if _BUILDX_AVAILABLE is not None:
        return _BUILDX_AVAILABLE
    _BUILDX_AVAILABLE = bool(_docker_cli_plugin_dirs())
    return _BUILDX_AVAILABLE


class _BoundedOutputBuffer:
    """Keep a bounded tail of streamed command output in memory."""

    def __init__(self, max_chars: int | None = None) -> None:
        limit = _MAX_STREAM_OUTPUT_CHARS if max_chars is None else max_chars
        self.max_chars = max(int(limit), 1)
        self._chunks: deque[str] = deque()
        self._size = 0

    def append(self, text: str) -> None:
        if not text:
            return
        if len(text) >= self.max_chars:
            self._chunks.clear()
            self._chunks.append(text[-self.max_chars :])
            self._size = self.max_chars
            return
        self._chunks.append(text)
        self._size += len(text)
        while self._size > self.max_chars and self._chunks:
            overflow = self._size - self.max_chars
            head = self._chunks[0]
            if len(head) <= overflow:
                self._chunks.popleft()
                self._size -= len(head)
            else:
                self._chunks[0] = head[overflow:]
                self._size -= overflow

    def text(self) -> str:
        return "".join(self._chunks)


def _feed_stream_lines(
    chunk: str,
    line_buffer: list[str],
    line_size: list[int],
    flush_line: Callable[[], None],
) -> None:
    if not chunk:
        return
    start = 0
    length = len(chunk)
    for index, ch in enumerate(chunk):
        if ch in {"\n", "\r"}:
            if index > start:
                segment = chunk[start:index]
                remaining = _MAX_STREAM_LINE_CHARS - line_size[0]
                if remaining > 0:
                    piece = segment[:remaining]
                    line_buffer.append(piece)
                    line_size[0] += len(piece)
            flush_line()
            start = index + 1
    if start < length:
        segment = chunk[start:]
        remaining = _MAX_STREAM_LINE_CHARS - line_size[0]
        if remaining > 0:
            piece = segment[:remaining]
            line_buffer.append(piece)
            line_size[0] += len(piece)


def _run_process_streaming(
    command: list[str],
    *,
    env: Dict[str, str] | None = None,
    timeout: int | None = None,
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    heartbeat_interval: float | None = None,
    heartbeat_message: str = "Process is still running",
) -> LocalResult:
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        start_new_session=True,
    )
    output_buffer = _BoundedOutputBuffer()
    line_buffer: list[str] = []
    line_size = [0]
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    started_at = time.monotonic()
    deadline = started_at + timeout if timeout else None
    last_progress_at = started_at

    def flush_line() -> None:
        nonlocal last_progress_at
        text = "".join(line_buffer).strip()
        line_buffer.clear()
        line_size[0] = 0
        if text and on_line:
            on_line(text)
            last_progress_at = time.monotonic()

    def kill_process_group() -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass

    try:
        stream = process.stdout
        fd = stream.fileno() if stream is not None else None
        while stream is not None and fd is not None:
            now = time.monotonic()
            if cancel_event is not None and cancel_event.is_set():
                kill_process_group()
                flush_line()
                output_buffer.append("\nprocess canceled")
                return LocalResult(code=130, output=output_buffer.text().strip())
            if deadline and now > deadline:
                kill_process_group()
                flush_line()
                message = f"process timed out after {timeout}s"
                output_buffer.append("\n" + message)
                return LocalResult(code=124, output=output_buffer.text().strip())
            if (
                on_line is not None
                and heartbeat_interval is not None
                and heartbeat_interval > 0
                and now - last_progress_at >= heartbeat_interval
            ):
                on_line(
                    f"{heartbeat_message} ({max(1, int(now - started_at))}s elapsed)"
                )
                last_progress_at = now
            ready, _, _ = select.select([fd], [], [], 0.2)
            if ready:
                try:
                    raw = os.read(fd, _STREAM_READ_CHUNK_BYTES)
                except OSError:
                    break
                if not raw:
                    break
                chunk = decoder.decode(raw)
                output_buffer.append(chunk)
                _feed_stream_lines(chunk, line_buffer, line_size, flush_line)
                continue
            if process.poll() is not None:
                while True:
                    try:
                        raw = os.read(fd, _STREAM_READ_CHUNK_BYTES)
                    except OSError:
                        raw = b""
                    if not raw:
                        break
                    chunk = decoder.decode(raw)
                    output_buffer.append(chunk)
                    _feed_stream_lines(chunk, line_buffer, line_size, flush_line)
                break
        trailing = decoder.decode(b"", final=True)
        if trailing:
            output_buffer.append(trailing)
            _feed_stream_lines(trailing, line_buffer, line_size, flush_line)
        flush_line()
        return LocalResult(code=process.wait(), output=output_buffer.text())
    finally:
        if process.poll() is None:
            kill_process_group()
        if process.stdout is not None:
            process.stdout.close()


def _write_docker_auth_configs(
    config_dir: Path, registry_auths: list[Dict[str, Any] | None]
) -> None:
    auths: Dict[str, Dict[str, str]] = {}
    for registry_auth in registry_auths:
        if not registry_auth:
            continue
        username = str(registry_auth.get("username") or "")
        password = str(registry_auth.get("password") or "")
        server = str(
            registry_auth.get("serveraddress")
            or registry_auth.get("serverAddress")
            or ""
        )
        if not username or not password or not server:
            continue
        auth = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode(
            "ascii"
        )
        auths[server] = {"auth": auth}
    config: Dict[str, Any] = {}
    if auths:
        config["auths"] = auths
    plugin_dirs = _docker_cli_plugin_dirs()
    if plugin_dirs:
        config["cliPluginsExtraDirs"] = plugin_dirs
    if not config:
        return
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_dir / "config.json"
    config_file.write_text(json.dumps(config), encoding="utf-8")
    try:
        os.chmod(config_file, 0o600)
    except OSError:
        pass


def _write_docker_auth_config(
    config_dir: Path, registry_auth: Dict[str, Any] | None
) -> None:
    _write_docker_auth_configs(config_dir, [registry_auth])


def _safe_image_repo(value: str) -> str:
    repo = str(value or "").strip().lower().strip("/")
    if not repo or not re.fullmatch(r"[a-z0-9]([a-z0-9._/-]*[a-z0-9])?", repo):
        raise LumaError(f"invalid image repository: {value}")
    return repo


def _safe_registry_host(value: str) -> str:
    host = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]+(:\d+)?", host):
        raise LumaError(f"invalid registry host: {value}")
    return host


def _safe_repo_subpath(root: Path, rel: str) -> Path:
    candidate = (root / rel).resolve()
    root_resolved = root.resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        raise LumaError(f"path escapes repository: {rel}")
    return candidate


def _safe_repo_path_from(base: Path, root: Path, rel: str) -> Path:
    value = str(rel or "").strip()
    if not value:
        raise LumaError("repository path is required")
    path = Path(value)
    if path.is_absolute():
        raise LumaError(f"path escapes repository: {rel}")
    candidate = (base / path).resolve()
    root_resolved = root.resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        raise LumaError(f"path escapes repository: {rel}")
    return candidate


def _auth_for_host(registry_auth: Dict[str, Any] | None, host: str) -> Dict[str, Any] | None:
    if not registry_auth:
        return None
    return {
        "username": registry_auth.get("username"),
        "password": registry_auth.get("password"),
        "serveraddress": host,
    }


def _buildx_driver_opt(value: str) -> str:
    # buildx parses --driver-opt as CSV. For comma-containing env values, pass
    # literal CSV quotes through to buildx; backslash-comma is not enough and
    # gets parsed as separate invalid k=v fragments on some buildx versions.
    if "," not in value and '"' not in value:
        return value
    return '"' + value.replace('"', '""') + '"'


def _buildx_config_root(env: Mapping[str, str] | None) -> Path | None:
    value = str((env or {}).get("BUILDX_CONFIG") or "").strip()
    return Path(value) if value else None


def _buildx_registry_marker_path(name: str, env: Mapping[str, str] | None) -> Path | None:
    root = _buildx_config_root(env)
    return root / f".{name}.luma-registry" if root is not None else None


def _buildx_registry_marker_matches(
    name: str,
    *,
    registry_host: str,
    env: Mapping[str, str] | None,
) -> bool:
    if not registry_host:
        return True
    marker = _buildx_registry_marker_path(name, env)
    if marker is None:
        return False
    try:
        return marker.read_text(encoding="utf-8").strip() == registry_host
    except OSError:
        return False


def _write_buildx_registry_marker(
    name: str,
    *,
    registry_host: str,
    env: Mapping[str, str] | None,
) -> None:
    if not registry_host:
        return
    marker = _buildx_registry_marker_path(name, env)
    if marker is None:
        raise LumaError("BUILDX_CONFIG is required for internal registry builds")
    marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(marker.parent, 0o700)
    tmp = marker.with_name(f".{marker.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(registry_host + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, marker)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _buildx_environment(
    docker_config: Path, *, buildx_config_root: Path | None = None
) -> dict[str, str]:
    """Keep registry auth ephemeral while persisting non-secret Buildx state."""
    env = dict(os.environ)
    env["DOCKER_CONFIG"] = str(docker_config)
    root = Path(
        str(
            buildx_config_root
            or os.environ.get("LUMA_BUILDX_CONFIG")
            or DEFAULT_BUILDX_CONFIG
        )
    ).expanduser()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    env["BUILDX_CONFIG"] = str(root)
    env.setdefault("BUILDX_NO_DEFAULT_ATTESTATIONS", "1")
    return env


def _buildx_builder_proxy_matches(
    docker: str,
    name: str,
    *,
    proxy: str,
    no_proxy: str,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return whether BuildKit's persisted container env matches this build."""
    inspect = subprocess.run(
        [
            docker,
            "inspect",
            "--format",
            "{{json .Config.Env}}",
            f"buildx_buildkit_{name}0",
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
        env=env,
        timeout=30,
    )
    if inspect.returncode != 0:
        return False
    try:
        container_env = json.loads(inspect.stdout)
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(container_env, list):
        return False
    options: dict[str, str] = {}
    for item in container_env:
        if not isinstance(item, str):
            return False
        key, separator, value = item.partition("=")
        if separator and key.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"}:
            options[key.upper()] = value

    proxy_keys = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
    if not proxy:
        return all(key not in options for key in proxy_keys)
    return (
        options.get("HTTP_PROXY") == proxy
        and options.get("HTTPS_PROXY") == proxy
        and options.get("NO_PROXY") == no_proxy
    )


def _ensure_buildx_builder(
    docker: str,
    *,
    proxy: str = "",
    no_proxy: str = "",
    registry_host: str = "",
    insecure: bool = True,
    recreate: bool = False,
    env: Mapping[str, str] | None = None,
) -> str:
    name = "luma-builder-egress" if proxy else "luma-builder"
    marker_value = (registry_host if insecure else f"tls:{registry_host}") if registry_host else ""
    if recreate:
        subprocess.run(
            [docker, "buildx", "rm", "-f", name],
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            env=env,
            timeout=60,
        )
    inspect = subprocess.run(
        [docker, "buildx", "inspect", name],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
        env=env,
        timeout=30,
    )
    needs_create = inspect.returncode != 0
    if not needs_create and (
        not _buildx_builder_proxy_matches(
            docker,
            name,
            proxy=proxy,
            no_proxy=no_proxy,
            env=env,
        )
        or not _buildx_registry_marker_matches(name, registry_host=marker_value, env=env)
    ):
        remove = subprocess.run(
            [docker, "buildx", "rm", "-f", name],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            env=env,
            timeout=60,
        )
        if remove.returncode != 0:
            details = "\n".join(part for part in (inspect.stdout.strip(), remove.stdout.strip()) if part)
            raise LumaError(f"failed to reconfigure buildx builder {name}:\n{details}")
        needs_create = True
    if needs_create:
        create_cmd = [docker, "buildx", "create", "--name", name, "--driver", "docker-container", "--driver-opt", "network=host"]
        buildkit_config: tempfile.NamedTemporaryFile[str] | None = None
        if registry_host and insecure:
            registry_host = _safe_registry_host(registry_host)
            buildkit_config = tempfile.NamedTemporaryFile(
                mode="w",
                prefix="luma-buildkitd-",
                suffix=".toml",
                encoding="utf-8",
            )
            buildkit_config.write(
                f'[registry."{registry_host}"]\n'
                "  http = true\n"
                "  insecure = true\n"
            )
            buildkit_config.flush()
            create_cmd += ["--buildkitd-config", buildkit_config.name]
        if registry_host and _buildx_config_root(env) is not None:
            subprocess.run(
                [docker, "rm", "-f", f"buildx_buildkit_{name}0"],
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                env=env,
                timeout=60,
            )
        if proxy:
            create_cmd += [
                "--driver-opt", f"env.HTTP_PROXY={proxy}",
                "--driver-opt", f"env.HTTPS_PROXY={proxy}",
                "--driver-opt", _buildx_driver_opt(f"env.NO_PROXY={no_proxy}"),
            ]
        create_cmd.append("--bootstrap")
        try:
            create = subprocess.run(
                create_cmd,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
                env=env,
                timeout=180,
            )
        finally:
            if buildkit_config is not None:
                buildkit_config.close()
        if create.returncode != 0:
            raise LumaError(f"failed to create buildx builder:\n{create.stdout.strip()}")
        verify = subprocess.run(
            [docker, "buildx", "inspect", name],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            env=env,
            timeout=60,
        )
        if verify.returncode != 0:
            details = "\n".join(part for part in (create.stdout.strip(), verify.stdout.strip()) if part)
            raise LumaError(f"failed to create buildx builder:\n{details}")
        if not _buildx_builder_proxy_matches(
            docker,
            name,
            proxy=proxy,
            no_proxy=no_proxy,
            env=env,
        ):
            raise LumaError(f"failed to create buildx builder {name} with the requested network settings")
        _write_buildx_registry_marker(name, registry_host=marker_value, env=env)
    return name


def _verify_native_build_platform(
    docker: str, expected: str, *, env: Mapping[str, str] | None = None, endpoint: str = ""
) -> None:
    connection = ["--host" if "://" in endpoint or endpoint.startswith("/") else "--context", endpoint] if endpoint else []
    result = subprocess.run(
        [docker, *connection, "info", "--format", "{{.OSType}}/{{.Architecture}}"],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False, timeout=30, env=env,
    )
    value = result.stdout.strip().lower()
    os_name, _, arch = value.partition("/")
    arch = {"aarch64": "arm64", "x86_64": "amd64"}.get(arch, arch)
    actual = native_arm_build_platform([f"{os_name}/{arch}"]) or f"{os_name}/{arch}"
    if result.returncode != 0 or actual != expected:
        raise LumaError(f"native build requires Docker engine {expected}; reported {value or 'unknown'}; ARM builds cannot use emulation")


def _verify_native_arm_builder(
    docker: str, builder: str, expected: str, *, env: Mapping[str, str] | None = None
) -> None:
    result = subprocess.run(
        [docker, "buildx", "inspect", builder],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False, timeout=30, env=env,
    )
    drivers = re.findall(r"^Driver:\s*(\S+)", result.stdout, re.M)
    endpoints = re.findall(r"^Endpoint:\s*(\S+)", result.stdout, re.M)
    if result.returncode != 0 or drivers not in (["docker"], ["docker-container"]) or not endpoints:
        raise LumaError("ARM builds require a verifiable native Docker builder; use Luma's managed builder on an ARM node")
    for endpoint in set(endpoints):
        _verify_native_build_platform(docker, expected, env=env, endpoint=endpoint)


def _buildx_missing_builder_error(output: str, builder: str) -> bool:
    lowered = output.lower()
    if "no builder" not in lowered:
        return False
    return not builder or builder.lower() in lowered


def _docker_buildx_build(
    *,
    docker: str,
    builder: str,
    docker_config: Path,
    push_host: str,
    registry_host: str,
    repo: str,
    sha: str,
    context_dir: Path,
    dockerfile_path: Path,
    platform: str,
    proxy: str,
    build_timeout: int,
    build_args: Mapping[str, str] | None = None,
    target: str = "",
    insecure: bool = True,
    build_contexts: Mapping[str, Path] | None = None,
    progress: Callable[[Dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    buildx_config_root: Path | None = None,
) -> str:
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCanceled("build canceled")
    tag_sha = f"{push_host}/{repo}:{sha}"
    tag_latest = f"{push_host}/{repo}:latest"
    from .control.resources import (
        DEFAULT_CLOUD_REGISTRY_NO_PROXY_SUFFIXES,
        _merge_no_proxy,
        _no_proxy_entries_for_registry,
    )

    no_proxy = _merge_no_proxy(
        "localhost,127.0.0.1,::1,100.64.0.0/10",
        *_no_proxy_entries_for_registry(push_host),
        *_no_proxy_entries_for_registry(registry_host),
    )
    cloud_docker_v2 = (not insecure) and any(
        push_host.lower().split(":", 1)[0].endswith(suffix)
        for suffix in DEFAULT_CLOUD_REGISTRY_NO_PROXY_SUFFIXES
    )
    env = _buildx_environment(
        docker_config, buildx_config_root=buildx_config_root
    )
    if cloud_docker_v2:
        env["BUILDX_NO_DEFAULT_ATTESTATIONS"] = "1"
    proxy_build_args: list[str] = []
    if proxy:
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy
        env["NO_PROXY"] = no_proxy
        proxy_build_args = [
            "--build-arg", f"HTTP_PROXY={proxy}",
            "--build-arg", f"HTTPS_PROXY={proxy}",
            "--build-arg", f"NO_PROXY={no_proxy}",
        ]
    declared_build_args = [
        item
        for name, value in sorted((build_args or {}).items())
        for item in ("--build-arg", f"{name}={value}")
    ]
    declared_build_contexts = [
        item
        for name, path in sorted((build_contexts or {}).items())
        for item in ("--build-context", f"{name}={path}")
    ]
    command = [
        docker, "buildx", "build",
        "--builder", builder,
        "--platform", platform,
        *(["--target", target] if target else []),
        *declared_build_contexts,
        *declared_build_args,
        *proxy_build_args,
        "--output",
        "type=image,push=true"
        + (",oci-mediatypes=false" if cloud_docker_v2 else "")
        + (",registry.insecure=true" if insecure else ""),
        "-t", tag_sha,
        "-t", tag_latest,
        "-f", str(dockerfile_path),
        str(context_dir),
    ]

    def on_build_line(line: str) -> None:
        if progress:
            progress({"type": "output", "line": line})

    def run_build() -> LocalResult:
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCanceled("build canceled")
        native_arm = native_arm_build_platform([platform])
        if native_arm:
            _verify_native_arm_builder(docker, builder, native_arm, env=env)
            if progress:
                progress({"type": "output", "line": f"Verified native ARM builder: {builder} ({native_arm})"})
        return _run_process_streaming(
            command,
            env=env,
            timeout=build_timeout,
            on_line=on_build_line,
            cancel_event=cancel_event,
            heartbeat_interval=15.0,
            heartbeat_message="Docker image build is still running",
        )

    result = run_build()
    if result.code == 130 or (cancel_event is not None and cancel_event.is_set()):
        raise TaskCanceled("build canceled")
    if result.code == 124:
        raise LumaError(f"docker buildx build timed out after {build_timeout}s")
    if result.code != 0 and _buildx_missing_builder_error(result.output or "", builder):
        if progress:
            progress({"type": "output", "line": "Buildx builder is missing; recreating it and retrying once."})
        _ensure_buildx_builder(
            docker,
            proxy=proxy or "",
            no_proxy=no_proxy,
            registry_host=registry_host,
            insecure=insecure,
            recreate=True,
            env=env,
        )
        result = run_build()
        if result.code == 124:
            raise LumaError(f"docker buildx build timed out after {build_timeout}s")
    if result.code != 0:
        output = (result.output or "").strip()
        if _buildx_missing_builder_error(output, builder):
            raise LumaError(
                "docker buildx builder could not be initialized. "
                "Luma tried to recreate it automatically, but Docker still reports it missing. "
                f"Original output:\n{output}"
            )
        raise LumaError(f"docker buildx build failed:\n{output}")
    return f"{registry_host}/{repo}:{sha}"


def _looks_like_compose_luma_manifest(path: Path) -> bool:
    name = path.name.lower()
    return bool(
        re.fullmatch(r".+\.compose\.luma\.ya?ml", name)
        or re.fullmatch(r"docker-compose\.luma\.ya?ml", name)
        or re.fullmatch(r".+\.luma\.compose\.ya?ml", name)
    )


def _find_luma_deployment_manifest(repo: Path) -> tuple[str, Path] | None:
    repo_root = repo.resolve()
    service_patterns = (".luma.yml", ".luma.yaml", "luma.yml", "luma.yaml", "*.luma.yml", "*.luma.yaml")
    compose_patterns = (
        "luma.compose.yml",
        "luma.compose.yaml",
        ".luma.compose.yml",
        ".luma.compose.yaml",
        "*.luma.compose.yml",
        "*.luma.compose.yaml",
        "*.compose.luma.yml",
        "*.compose.luma.yaml",
        "docker-compose.luma.yml",
        "docker-compose.luma.yaml",
    )
    matches: dict[Path, str] = {}
    for kind, patterns in (("service", service_patterns), ("compose", compose_patterns)):
        for pattern in patterns:
            for path in repo_root.rglob(pattern):
                if not path.is_file() or ".git" in path.parts:
                    continue
                if kind == "service" and _looks_like_compose_luma_manifest(path):
                    continue
                matches[path.resolve()] = kind
    if not matches:
        return None

    def rel(path: Path) -> Path:
        return path.relative_to(repo_root)

    ranked = sorted(
        ((kind, path) for path, kind in matches.items()),
        key=lambda item: (len(rel(item[1]).parts), str(rel(item[1]))),
    )
    best_depth = len(rel(ranked[0][1]).parts)
    best = [item for item in ranked if len(rel(item[1]).parts) == best_depth]
    if len(best) > 1:
        names = ", ".join(str(rel(path)) for _, path in best)
        raise LumaError(f"multiple Luma deployment manifests found at the same priority: {names}")
    return ranked[0]


def _select_luma_compose_manifest(repo: Path, value: str) -> Path:
    """Resolve and structurally validate an explicitly selected Compose sidecar."""

    import yaml

    from .compose import load_compose_deployment
    from .repo_paths import normalize_repo_relative_path

    selected = normalize_repo_relative_path(value, label="composeSidecar")
    repo_root = repo.resolve()
    unresolved = repo_root.joinpath(*selected.split("/"))
    try:
        sidecar_path = unresolved.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise LumaError(f"selected composeSidecar does not exist: {selected}") from exc
    if sidecar_path != repo_root and repo_root not in sidecar_path.parents:
        raise LumaError("selected composeSidecar escapes the repository")
    if not sidecar_path.is_file() or unresolved.suffix not in {".yml", ".yaml"}:
        raise LumaError("selected composeSidecar must be a YAML file")

    try:
        raw = yaml.safe_load(sidecar_path.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise LumaError(f"selected composeSidecar is not valid YAML: {selected}") from exc
    if not isinstance(raw, dict):
        raise LumaError("selected composeSidecar must contain a YAML mapping")

    compose_value = raw.get("compose", "docker-compose.yml")
    if not isinstance(compose_value, str) or not compose_value.strip():
        raise LumaError("selected composeSidecar requires string field: compose")
    compose_path = _safe_repo_path_from(
        sidecar_path.parent, repo_root, compose_value
    )
    if not compose_path.is_file():
        raise LumaError(
            f"selected composeSidecar references a missing Compose file: {compose_value}"
        )

    try:
        load_compose_deployment(
            sidecar_path,
            allow_build_services=True,
        )
    except LumaError as exc:
        raise LumaError(f"selected composeSidecar is invalid: {exc}") from exc
    return sidecar_path


def _compose_build_spec(body: Dict[str, Any]) -> Dict[str, Any] | None:
    raw = body.get("build")
    if raw is None:
        return None
    if isinstance(raw, str):
        return {"context": raw}
    if not isinstance(raw, dict):
        raise LumaError("compose service build must be a string or mapping")
    return dict(raw)


def _compose_build_args(spec: Mapping[str, Any]) -> Dict[str, str]:
    """Return checked-in, non-secret Compose build arguments."""

    raw = spec.get("args")
    if raw is None:
        return {}
    pairs: list[tuple[str, Any]] = []
    if isinstance(raw, dict):
        pairs = [(str(name), value) for name, value in raw.items()]
    elif isinstance(raw, list):
        for index, item in enumerate(raw):
            if not isinstance(item, str) or "=" not in item:
                raise LumaError(
                    f"compose build args[{index}] must be a literal NAME=value entry"
                )
            name, value = item.split("=", 1)
            pairs.append((name, value))
    else:
        raise LumaError("compose build args must be a mapping or list")
    if len(pairs) > 64:
        raise LumaError("compose build args exceed the supported limit")

    result: Dict[str, str] = {}
    for name, value in pairs:
        if not _COMPOSE_BUILD_ARG_NAME.fullmatch(name):
            raise LumaError(f"compose build arg name is invalid: {name}")
        if value is None:
            raise LumaError(
                f"compose build arg {name} must declare a literal value"
            )
        if isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, (str, int, float)):
            rendered = str(value)
        else:
            raise LumaError(f"compose build arg {name} must be a scalar value")
        if len(rendered) > 4096 or any(char in rendered for char in "\x00\r\n"):
            raise LumaError(f"compose build arg {name} has an invalid value")
        result[name] = rendered
    return result


def _build_platform_parts(value: Any) -> list[str]:
    return sorted({part.strip().lower() for part in str(value or "").split(",") if part.strip()})


def _deployment_target_build_platform(
    payload: Mapping[str, Any],
    *,
    node: Any = "",
    region: Any = "",
    requested: Any = "",
) -> str:
    by_node = payload.get("targetPlatformsByNode")
    by_region = payload.get("targetPlatformsByRegion")
    if not isinstance(by_node, dict):
        by_node = {}
    if not isinstance(by_region, dict):
        by_region = {}
    if not by_node and not by_region:
        return str(requested or "linux/amd64").strip() or "linux/amd64"

    target: set[str] = set()
    target_node = str(node or "").strip()
    target_region = str(region or "").strip()
    if target_node:
        platform = str(by_node.get(target_node) or "").strip()
        if not platform:
            raise LumaError(
                f"cannot resolve a ready deployment target architecture for node {target_node}"
            )
        target.add(platform)
    elif target_region:
        raw = by_region.get(target_region)
        values = raw if isinstance(raw, list) else [raw] if raw else []
        target.update(str(value).strip() for value in values if str(value).strip())
        if not target:
            raise LumaError(
                f"cannot resolve a ready deployment target architecture for region {target_region}"
            )
    else:
        raise LumaError(
            "deployment target node or region is required to select the build architecture"
        )

    requested_parts = set(_build_platform_parts(requested))
    if requested_parts and not target.issubset(requested_parts):
        raise LumaError(
            "requested build platform does not cover deployment target architecture: "
            f"requested {','.join(sorted(requested_parts))}; target {','.join(sorted(target))}"
        )
    return ",".join(sorted(target))


def _build_compose_images(
    *,
    src: Path,
    sidecar_path: Path,
    docker: str,
    docker_config: Path,
    registry_host: str,
    push_host: str,
    repo: str,
    sha: str,
    proxy: str,
    build_timeout: int,
    payload: Dict[str, Any],
    progress: Callable[[Dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    allow_repo_overrides: bool = True,
    flatten_services: bool = False,
    insecure: bool = True,
    buildx_builder: str = "",
    buildx_config_root: Path | None = None,
) -> Dict[str, Any]:
    import yaml

    sidecar_text = sidecar_path.read_text(encoding="utf-8")
    sidecar = yaml.safe_load(sidecar_text) or {}
    if not isinstance(sidecar, dict):
        raise LumaError("luma.compose.yml must contain a YAML mapping")
    compose_value = str(sidecar.get("compose") or "docker-compose.yml").strip() or "docker-compose.yml"
    compose_path = _safe_repo_path_from(sidecar_path.parent, src, compose_value)
    if not compose_path.is_file():
        raise LumaError(f"Compose file not found in repository: {compose_value}")
    compose_data = yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
    if not isinstance(compose_data, dict):
        raise LumaError("docker-compose.yml must contain a YAML mapping")
    services = compose_data.get("services")
    if not isinstance(services, dict) or not services:
        raise LumaError("docker-compose.yml requires a non-empty services mapping")
    sidecar_services = sidecar.get("services") if isinstance(sidecar.get("services"), dict) else {}
    root_node = str(sidecar.get("node") or "").strip()
    root_region = str(payload.get("region") or sidecar.get("region") or "").strip()

    build_services: list[tuple[str, Dict[str, Any], Dict[str, Any], str]] = []
    build_source_images: Dict[str, str] = {}
    for service_name, service_body in services.items():
        if not isinstance(service_body, dict):
            raise LumaError(f"compose service {service_name} must be a mapping")
        spec = _compose_build_spec(service_body)
        if spec is not None:
            build_target(spec)
            if "x-luma-git-contexts" in spec:
                raise LumaError(
                    "build.x-luma-git-contexts requires a remote build; "
                    "use luma builder submit with the saved Git provider instead of luma build local"
                )
            sidecar_service = sidecar_services.get(service_name)
            if not isinstance(sidecar_service, dict):
                sidecar_service = {}
            platform = _deployment_target_build_platform(
                payload,
                node=sidecar_service.get("node") or root_node,
                region=sidecar_service.get("region") or root_region,
                requested=payload.get("platform") or spec.get("platform") or service_body.get("platform"),
            )
            build_services.append((str(service_name), service_body, spec, platform))
            declared_image = str(service_body.get("image") or "").strip()
            if declared_image:
                build_source_images[str(service_name)] = declared_image
        elif not isinstance(service_body.get("image"), str) or not service_body.get("image"):
            raise LumaError(f"compose service {service_name} requires image or build")

    from .control.resources import _merge_no_proxy, _no_proxy_entries_for_registry

    no_proxy = _merge_no_proxy(
        "localhost,127.0.0.1,::1,100.64.0.0/10",
        *_no_proxy_entries_for_registry(push_host),
        *_no_proxy_entries_for_registry(registry_host),
    )
    buildx_env = _buildx_environment(
        docker_config, buildx_config_root=buildx_config_root
    )
    builder = str(buildx_builder or "").strip() or _ensure_buildx_builder(
        docker,
        proxy=proxy or "",
        no_proxy=no_proxy,
        registry_host=registry_host,
        insecure=insecure,
        env=buildx_env,
    )
    images: Dict[str, str] = {}
    shared_image_replacements: Dict[str, str] = {}
    ambiguous_shared_images: set[str] = set()
    single_build = len(build_services) == 1
    for service_name, service_body, spec, platform in build_services:
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCanceled("build canceled")
        context_rel = str(payload.get("context") or spec.get("context") or ".").strip() or "."
        context_dir = _safe_repo_path_from(compose_path.parent, src, context_rel)
        dockerfile_rel = str(payload.get("dockerfile") or spec.get("dockerfile") or "Dockerfile").strip() or "Dockerfile"
        dockerfile_path = _safe_repo_path_from(context_dir, src, dockerfile_rel)
        if not dockerfile_path.is_file():
            raise LumaError(f"Dockerfile not found in repository: {dockerfile_rel}")
        repo_override = (
            str(spec.get("repo") or spec.get("x-luma-repo") or "").strip()
            if allow_repo_overrides
            else ""
        )
        sep = "-" if flatten_services else "/"
        image_repo = _safe_image_repo(repo_override or (repo if single_build else f"{repo}{sep}{slugify(service_name)}"))
        image = _docker_buildx_build(
            docker=docker,
            builder=builder,
            docker_config=docker_config,
            push_host=push_host,
            registry_host=registry_host,
            repo=image_repo,
            sha=sha,
            context_dir=context_dir,
            dockerfile_path=dockerfile_path,
            platform=platform,
            proxy=proxy,
            build_timeout=build_timeout,
            build_args=_compose_build_args(spec),
            target=build_target(spec),
            insecure=insecure,
            progress=progress,
            cancel_event=cancel_event,
            buildx_config_root=buildx_config_root,
        )
        service_body["image"] = image
        service_body.pop("build", None)
        images[service_name] = image
        source_image = build_source_images.get(service_name, "")
        if source_image:
            previous = shared_image_replacements.get(source_image)
            if previous and previous != image:
                ambiguous_shared_images.add(source_image)
            else:
                shared_image_replacements[source_image] = image

    built_service_names = set(images)
    for service_name, service_body in services.items():
        if str(service_name) in built_service_names or not isinstance(service_body, dict):
            continue
        source_image = str(service_body.get("image") or "").strip()
        if not source_image or source_image in ambiguous_shared_images:
            continue
        replacement = shared_image_replacements.get(source_image)
        if replacement:
            service_body["image"] = replacement

    result = {
        "kind": "compose",
        "buildCapabilities": [NATIVE_ARM_BUILD_CAPABILITY],
        "manifest": sidecar_text,
        "composeContent": yaml.safe_dump(compose_data, sort_keys=False, allow_unicode=False),
        "images": images,
        "imageAliases": {
            source_image: replacement
            for source_image, replacement in shared_image_replacements.items()
            if source_image not in ambiguous_shared_images
        },
        "image": next(iter(images.values()), ""),
        "sha": sha,
        "message": f"Built and pushed {len(images)} compose image(s)" if images else "Compose images already declared",
    }
    selected_sidecar = str(payload.get("composeSidecar") or "")
    if selected_sidecar:
        result["composeSidecar"] = selected_sidecar
    return result
