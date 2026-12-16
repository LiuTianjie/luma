from __future__ import annotations

import gzip
import http.client
import json
import socket
import ssl
import threading
import zlib
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterator

from ..build_capabilities import REQUIRED_BUILD_CAPABILITY, normalize_build_capabilities, repository_build_requirements
from ..errors import ControlRequestError, LumaError
from ..repo_paths import normalize_repo_relative_path


class _InvalidControlResponse(LumaError):
    """The response arrived, but its representation is invalid."""


class _NoControlRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Redirecting an authenticated request can disclose management/agent
        # credentials or replace the source of privileged agent tasks.
        return None


class ControlClient:
    def __init__(self, endpoint: str, token: str, *, insecure: bool = False, resolve_ip: str | None = None):
        parsed = urllib.parse.urlparse(endpoint)
        if parsed.scheme != "https":
            raise LumaError("control endpoint must use https")
        if not parsed.hostname:
            raise LumaError("control endpoint must include a hostname")
        if resolve_ip and not insecure:
            raise LumaError("--resolve-ip requires --insecure; use DNS for verified TLS")
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.insecure = insecure
        self.resolve_ip = resolve_ip
        self._host_header = parsed.netloc
        # A resolver or socket may outlive the caller deadline. Bound these
        # workers per client so repeated outages cannot grow threads unbounded.
        self._request_slots = threading.BoundedSemaphore(4)

    def request(
        self,
        method: str,
        path: str,
        body: Dict[str, Any] | None = None,
        *,
        timeout: int = 30,
        headers: Dict[str, str] | None = None,
    ) -> Dict[str, Any]:
        # Only reads and the explicitly read-only workflow check are replayable.
        # A lost response to a build/deploy submission does not prove rejection.
        safe = method.upper() in {"GET", "HEAD"} or (
            method.upper() == "POST" and path == "/v1/workflows/check"
        )
        started = time.monotonic()
        deadline = started + timeout
        for attempt in range(1, 4 if safe else 2):
            try:
                return self._request_before_deadline(method, path, body, deadline=deadline, headers=headers)
            except (LumaError, OSError, http.client.HTTPException) as exc:
                if isinstance(exc, _InvalidControlResponse):
                    raise
                cause = exc.__cause__ if isinstance(exc, LumaError) else exc
                if isinstance(cause, urllib.error.URLError) and not isinstance(cause, urllib.error.HTTPError):
                    cause = cause.reason
                transient = (
                    isinstance(cause, urllib.error.HTTPError) and cause.code in {408, 429, 502, 503, 504}
                ) or (
                    isinstance(cause, (OSError, http.client.HTTPException))
                    and not isinstance(cause, urllib.error.HTTPError)
                    and (not isinstance(cause, ssl.SSLError) or isinstance(cause, ssl.SSLEOFError))
                )
                if not transient:
                    raise
                delay = 0.5 * 2 ** (attempt - 1)
                if not safe or attempt == 3 or time.monotonic() + delay >= deadline:
                    route = urllib.parse.urlsplit(path).path
                    raise ControlRequestError(
                        f"{exc} [{method.upper()} {route}; attempts={attempt}; "
                        f"elapsed={time.monotonic() - started:.1f}s]"
                    ) from exc
                time.sleep(delay)
        raise AssertionError("unreachable")

    def _request_before_deadline(self, method, path, body, *, deadline, headers):
        # Socket timeouts measure inactivity, not elapsed request time (including
        # DNS, TLS, headers and body). Wait on a bounded daemon worker instead.
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self._request_slots.acquire(timeout=remaining):
            raise TimeoutError("control API request deadline exceeded")
        completed = threading.Event()
        result = []

        def perform():
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("control API request deadline exceeded")
                result.append((True, self._request_once(
                    method, path, body, timeout=remaining, headers=headers, deadline=deadline,
                )))
            except BaseException as exc:
                result.append((False, exc))
            finally:
                self._request_slots.release()
                completed.set()

        worker = threading.Thread(target=perform, daemon=True, name="luma-control-request")
        try:
            worker.start()
        except BaseException:
            self._request_slots.release()
            raise
        if not completed.wait(max(0, deadline - time.monotonic())):
            # Never replay a mutation: a timed-out request may have reached the
            # server. The worker owns and eventually closes its response.
            raise TimeoutError("control API request deadline exceeded")
        success, value = result[0]
        if not success:
            raise value
        if time.monotonic() >= deadline:
            raise TimeoutError("control API request deadline exceeded")
        return value

    def _request_once(
        self,
        method: str,
        path: str,
        body: Dict[str, Any] | None = None,
        *,
        timeout: float = 30,
        headers: Dict[str, str] | None = None,
        deadline: float | None = None,
    ) -> Dict[str, Any]:
        with self._open(method, path, body, timeout=timeout, headers=headers, deadline=deadline) as response:
            raw_bytes = self._read_response(response, deadline)
            content_encoding = response.headers.get("Content-Encoding")
            if isinstance(content_encoding, str) and content_encoding.lower() == "gzip":
                try:
                    raw_bytes = gzip.decompress(raw_bytes)
                except (OSError, EOFError, zlib.error) as exc:
                    raise _InvalidControlResponse("control API returned invalid gzip data") from exc
            raw = raw_bytes.decode("utf-8", errors="replace")
        if not raw:
            return {}
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise _InvalidControlResponse(
                "control API returned a non-JSON response "
                "(is the endpoint pointed at the Luma control plane?)"
            ) from exc
        if not isinstance(payload, dict):
            raise _InvalidControlResponse("control API returned invalid JSON")
        return payload

    @staticmethod
    def _read_response(response, deadline):
        chunks = []
        # read1 returns available bytes without waiting to fill a large buffer,
        # allowing abandoned slow responses to close promptly.
        read = getattr(response, "read1", None)
        if read is None:
            return response.read()
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("control API request deadline exceeded")
            chunk = read(65536)
            if not chunk:
                remaining = getattr(response, "length", None)
                if isinstance(remaining, int) and remaining > 0:
                    raise http.client.IncompleteRead(b"".join(chunks), remaining)
                return b"".join(chunks)
            chunks.append(chunk)

    def upload_bytes(
        self,
        path: str,
        raw_bytes: bytes,
        *,
        content_type: str = "application/gzip",
        timeout: int = 120,
    ) -> Dict[str, Any]:
        request_headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": content_type,
            "Accept": "application/json",
        }
        if self.resolve_ip:
            request_headers["Host"] = self._host_header
        req = urllib.request.Request(
            self._request_url(path),
            data=raw_bytes,
            method="POST",
            headers=request_headers,
        )
        try:
            handlers: list[Any] = [_NoControlRedirect()]
            if self.insecure:
                handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
            with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                err_payload = json.loads(detail)
                message = err_payload.get("error") or detail
            except ValueError:
                message = detail or f"HTTP {exc.code}"
            raise LumaError(f"control API error ({exc.code}): {message}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LumaError(f"control API upload failed: {exc}") from exc
        if not raw:
            return {}
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise LumaError("control API returned non-JSON response") from exc
        if not isinstance(payload, dict):
            raise LumaError("control API returned invalid JSON")
        return payload

    def stream(
        self,
        method: str,
        path: str,
        body: Dict[str, Any] | None = None,
        *,
        timeout: int = 30,
        headers: Dict[str, str] | None = None,
    ) -> Iterator[Dict[str, Any]]:
        response = self._open(method, path, body, timeout=timeout, headers=headers)
        with response:
            line_iter = iter(response)
            while True:
                try:
                    raw_line = next(line_iter)
                except StopIteration:
                    break
                except (TimeoutError, socket.timeout) as exc:
                    raise LumaError(_timeout_message(path, timeout)) from exc
                except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                    # A mid-stream connection drop / read timeout must surface as
                    # a clean LumaError, not a raw traceback the CLI can't format.
                    raise LumaError(f"control API stream interrupted: {exc}") from exc
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except ValueError as exc:
                    raise LumaError(
                        "control API returned an invalid stream line "
                        "(is the endpoint pointed at the Luma control plane?)"
                    ) from exc
                if not isinstance(payload, dict):
                    raise LumaError("control API returned invalid stream JSON")
                yield payload

    def _open(
        self,
        method: str,
        path: str,
        body: Dict[str, Any] | None = None,
        *,
        timeout: int = 30,
        headers: Dict[str, str] | None = None,
        deadline: float | None = None,
    ) -> Any:
        data = json.dumps(body or {}).encode("utf-8") if body is not None else None
        request_headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        for name, value in (headers or {}).items():
            normalized_name = str(name or "").strip()
            if not normalized_name or normalized_name.lower() in {"authorization", "host", "content-type"}:
                raise LumaError(f"control request header cannot be overridden: {normalized_name or '<empty>'}")
            request_headers[normalized_name] = str(value)
        if self.resolve_ip:
            request_headers["Host"] = self._host_header
        req = urllib.request.Request(
            self._request_url(path),
            data=data,
            method=method,
            headers=request_headers,
        )
        try:
            handlers: list[Any] = [_NoControlRedirect()]
            if self.insecure:
                handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
            return urllib.request.build_opener(*handlers).open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            with exc:
                detail = self._read_response(exc, deadline).decode("utf-8", errors="replace")
            if exc.code == 404 and path == "/v1/nodes/agent-token":
                raise LumaError(
                    "control API does not support node-agent credentials yet. "
                    "Update the manager control plane first: run `luma update manager` on the manager."
                ) from exc
            raise LumaError(f"control API error {exc.code}: {detail}") from exc
        except (TimeoutError, socket.timeout) as exc:
            raise LumaError(_timeout_message(path, timeout)) from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise LumaError(f"control API unavailable: {exc}") from exc

    def _request_url(self, path: str) -> str:
        if not self.resolve_ip:
            return self.endpoint + path
        parsed = urllib.parse.urlparse(self.endpoint)
        port = f":{parsed.port}" if parsed.port else ""
        netloc = f"{self.resolve_ip}{port}"
        return urllib.parse.urlunparse((parsed.scheme, netloc, path, "", "", ""))

    def verify_login(self) -> Dict[str, Any]:
        return self.request("POST", "/v1/auth/login/verify", {})

    def health(self) -> Dict[str, Any]:
        result = self.request("GET", "/v1/health")
        self._build_queue_supported = "build-queue-v1" in (result.get("capabilities") or [])
        return result

    def status(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/status")






    def dashboard(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/dashboard")

    def service_events(self, name: str) -> Dict[str, Any]:
        query = urllib.parse.urlencode({"service": name})
        return self.request("GET", f"/v1/dashboard/runtime-events?{query}")

    @staticmethod
    def _service_logs_query(name: str, *, tail: int, allocation: str, previous: bool, cursor: str = "") -> str:
        values = {"service": name, "tail": str(tail)}
        if allocation:
            values["allocation"] = allocation
        if previous:
            values["previous"] = "true"
        if cursor:
            values["cursor"] = cursor
        return urllib.parse.urlencode(values)

    def service_logs(self, name: str, *, tail: int = 120, allocation: str = "", previous: bool = False) -> Dict[str, Any]:
        query = self._service_logs_query(name, tail=tail, allocation=allocation, previous=previous)
        return self.request("GET", f"/v1/dashboard/logs?{query}", timeout=60)

    def query_logs(self, name: str, *, query: Dict[str, Any]) -> Dict[str, Any]:
        params = urllib.parse.urlencode({**query, "app": name})
        return self.request("GET", f"/v1/logs/query?{params}", timeout=15)

    def app_alerts(self, name: str, *, query: Dict[str, Any]) -> Dict[str, Any]:
        params = urllib.parse.urlencode({**query, "app": name})
        return self.request("GET", f"/v1/alerting/incidents?{params}")

    def service_log_events(self, name: str, *, tail: int = 120, allocation: str = "", previous: bool = False) -> Iterator[Dict[str, Any]]:
        """Follow with byte cursors; stop after eight reconnects without progress.

        Resume state is opaque and scoped by the server to this service. Never
        deduplicate log text: identical lines can be legitimate separate events.
        """
        cursor = ""
        failures = 0
        emitted_lines = False
        while True:
            query = self._service_logs_query(name, tail=tail, allocation=allocation, previous=previous, cursor=cursor)
            connected_at = time.monotonic()
            try:
                for event in self.stream("GET", f"/v1/dashboard/logs/stream?{query}", timeout=60):
                    next_cursor = event.get("cursor")
                    if isinstance(next_cursor, str) and next_cursor:
                        if next_cursor != cursor:
                            failures = 0
                        cursor = next_cursor
                    if "line" in event:
                        emitted_lines = True
                    yield event
                    if event.get("status") == "error" or event.get("type") == "error":
                        return
                reason = "Log stream closed"
            except LumaError as exc:
                if not self._retryable_log_stream_error(exc):
                    raise
                reason = "Log stream connection interrupted"
            if emitted_lines and not cursor:
                raise LumaError("Control did not provide log resume cursors; update the manager before reconnecting --follow")
            if time.monotonic() - connected_at >= 30:
                failures = 0
            if failures >= 8:
                raise LumaError("log stream could not reconnect after 8 attempts; check Control connectivity and run logs --follow again")
            delay = min(0.5 * (2 ** failures), 15.0)
            failures += 1
            yield {"status": "reconnecting", "message": f"{reason}; reconnecting in {delay:g}s ({failures}/8)",
                   "retryInSeconds": delay, "cursor": cursor}
            # time.sleep is interrupted by Ctrl-C, including during backoff.
            time.sleep(delay)

    @staticmethod
    def _retryable_log_stream_error(exc: LumaError) -> bool:
        cause = exc.__cause__
        if isinstance(cause, urllib.error.HTTPError):
            return cause.code in {408, 429, 500, 502, 503, 504}
        if isinstance(cause, urllib.error.URLError):
            return not isinstance(cause.reason, ssl.SSLCertVerificationError)
        return isinstance(cause, (TimeoutError, ConnectionError, OSError, http.client.HTTPException)) and not isinstance(cause, ssl.SSLCertVerificationError)

    def restart_application(self, *, stack: str, service: str = "", mode: str = "", timeout: int = 120) -> Dict[str, Any]:
        body: Dict[str, Any] = {"stack": stack, "service": service, "mode": mode}
        return self.request("POST", "/v1/applications/restart", body, timeout=timeout)

    def list_regions(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/regions")

    def create_region(self, *, name: str, egress: str = "proxy", exposures: list[str] | None = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name, "egress": egress}
        if exposures is not None:
            body["exposures"] = exposures
        return self.request("POST", "/v1/regions", body)

    def update_region(self, *, name: str, egress: str | None = None, exposures: list[str] | None = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name}
        if egress is not None:
            body["egress"] = egress
        if exposures is not None:
            body["exposures"] = exposures
        return self.request("POST", "/v1/regions/update", body)

    def remove_region(self, *, name: str) -> Dict[str, Any]:
        return self.request("POST", "/v1/regions/remove", {"name": name})

    def set_node_public_ingress(self, *, node: str, enabled: bool, public_ip: str = "") -> Dict[str, Any]:
        body: Dict[str, Any] = {"node": node, "enabled": enabled}
        if public_ip:
            body["publicIp"] = public_ip
        # Enabling waits for the node's Traefik rollout to become healthy.
        return self.request("POST", "/v1/nodes/public-ingress", body, timeout=900)

    def list_dns_zones(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/dns/zones")

    def add_dns_zone(self, *, name: str, provider: str, credentials: Dict[str, str] | None = None, same_as: str = "", update: bool = False) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name, "provider": provider, "update": update}
        if same_as:
            body["sameAs"] = same_as
        if credentials:
            body["credentials"] = credentials
        return self.request("POST", "/v1/dns/zones", body, timeout=60)

    def check_dns_zone(self, *, name: str) -> Dict[str, Any]:
        return self.request("POST", "/v1/dns/zones/check", {"name": name}, timeout=60)

    def remove_dns_zone(self, *, name: str) -> Dict[str, Any]:
        return self.request("POST", "/v1/dns/zones/remove", {"name": name})

    def register_node(self, *, node_name: str, region: str, tailscale_ip: str = "") -> Dict[str, Any]:
        return self.request(
            "POST",
            "/v1/nodes/register",
            {"nodeName": node_name, "region": region, **({"tailscaleIP": tailscale_ip} if tailscale_ip else {})},
        )

    def label_node(
        self,
        *,
        node_name: str,
        region: str,
        registered_name: str | None = None,
        node_id: str | None = None,
        tailscale_ip: str | None = None,
        tailscale_name: str | None = None,
        tailscale_device_id: str = "",
        enrollment_token: str = "",
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"nodeName": node_name, "region": region}
        if registered_name and registered_name != node_name:
            body["registeredName"] = registered_name
        if node_id:
            body["nodeId"] = node_id
        if tailscale_ip:
            body["tailscaleIP"] = tailscale_ip
        if tailscale_name:
            body["tailscaleName"] = tailscale_name
        if tailscale_device_id:
            body["tailscaleDeviceId"] = tailscale_device_id
        if enrollment_token:
            body["enrollmentToken"] = enrollment_token
        return self.request("POST", "/v1/nodes/label", body, timeout=120)

    def unregister_node(self, *, node_name: str, enrollment_token: str = "") -> Dict[str, Any]:
        return self.request("POST", "/v1/nodes/unregister", {"nodeName": node_name, **({"enrollmentToken": enrollment_token} if enrollment_token else {})})

    def join_nomad_node(
        self,
        *,
        node_name: str,
        region: str | None = None,
        server_addr: str | None = None,
        timeout: int = 1200,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"nodeName": node_name, "timeout": timeout}
        if region:
            body["region"] = region
        if server_addr:
            body["serverAddr"] = server_addr
        return self.request("POST", "/v1/nodes/nomad-join", body, timeout=max(int(timeout), 60) + 30)

    def issue_agent_token(self, *, node_name: str, node_id: str | None = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"nodeName": node_name}
        if node_id:
            body["nodeId"] = node_id
        return self.request("POST", "/v1/nodes/agent-token", body)

    def lease_agent_task(
        self,
        *,
        node_name: str,
        node_id: str = "",
        os_name: str = "",
        arch: str = "",
        version: str = "",
        capabilities: list[str] | None = None,
        metrics: Dict[str, Any] | None = None,
        container_stats: list[Dict[str, Any]] | None = None,
        diagnostics: Dict[str, Any] | None = None,
        timeout: int = 30,
        nomad_credential_accessor: str = "",
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "nodeName": node_name,
            "nodeId": node_id,
            "os": os_name,
            "arch": arch,
            "version": version,
            "capabilities": capabilities or [],
            # Durable lease and telemetry work can continue after the idle
            # wait ends. Reserve response time within the total deadline.
            "waitSeconds": min(max(timeout - 15, 0), 30),
            "activeTaskId": "",  # This endpoint is polled only by the idle serial agent.
        }
        if metrics:
            body["metrics"] = metrics
        if container_stats is not None:
            body["containerStats"] = container_stats
        if diagnostics is not None:
            body["diagnostics"] = diagnostics
        if nomad_credential_accessor:
            body["nomadCredentialAccessor"] = nomad_credential_accessor
        return self.request(
            "POST",
            "/v1/node-agent/lease",
            body,
            timeout=timeout,
        )

    def heartbeat_agent(
        self,
        *,
        node_name: str,
        node_id: str = "",
        active_task_id: str = "",
        os_name: str = "",
        arch: str = "",
        version: str = "",
        capabilities: list[str] | None = None,
        metrics: Dict[str, Any] | None = None,
        container_stats: list[Dict[str, Any]] | None = None,
        diagnostics: Dict[str, Any] | None = None,
        timeout: int = 15,
        nomad_credential_accessor: str = "",
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "nodeName": node_name,
            "nodeId": node_id,
            "os": os_name,
            "arch": arch,
            "version": version,
            "capabilities": capabilities or [],
        }
        if active_task_id:
            body["activeTaskId"] = active_task_id
        if metrics:
            body["metrics"] = metrics
        if container_stats is not None:
            body["containerStats"] = container_stats
        if diagnostics is not None:
            body["diagnostics"] = diagnostics
        if nomad_credential_accessor:
            body["nomadCredentialAccessor"] = nomad_credential_accessor
        return self.request(
            "POST",
            "/v1/node-agent/heartbeat",
            body,
            timeout=timeout,
        )

    def complete_agent_task(
        self,
        *,
        task_id: str,
        node_name: str,
        node_id: str = "",
        status: str,
        message: str = "",
        result: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/v1/node-agent/tasks/complete",
            {
                "taskId": task_id,
                "nodeName": node_name,
                "nodeId": node_id,
                "status": status,
                "message": message,
                "result": result or {},
            },
        )

    def progress_agent_task(
        self,
        *,
        task_id: str,
        node_name: str,
        node_id: str = "",
        events: list[Dict[str, Any]] | None = None,
        batch_sequence: int | None = None,
        timeout: int = 5,
    ) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/v1/node-agent/tasks/progress",
            {
                "taskId": task_id,
                "nodeName": node_name,
                "nodeId": node_id,
                **({"batchSequence": batch_sequence} if batch_sequence is not None else {}),
                "events": events or [],
            },
            timeout=timeout,
        )

    def update_fleet(self, *, install_ref: str = "", include_all: bool = False, include_manager: bool = False, timeout: int = 900) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/v1/fleet/update",
            {
                "installRef": install_ref,
                "includeAll": include_all,
                "includeManager": include_manager,
                "timeout": timeout,
            },
            timeout=max(int(timeout), 60) * 20,
        )

    def deploy(
        self,
        *,
        manifest: str,
        source_name: str,
        skip_dns: bool = False,
        skip_orchestrator: bool = False,
        env_secrets: Dict[str, str] | None = None,
        timeout: int = 1800,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "manifest": manifest,
            "sourceName": source_name,
            "skipDns": skip_dns,
            "skipOrchestrator": skip_orchestrator,
        }
        if env_secrets is not None:
            body["envSecrets"] = env_secrets
        return self.request(
            "POST",
            "/v1/deployments",
            body,
            timeout=timeout,
        )

    def deploy_events(
        self,
        *,
        manifest: str,
        source_name: str,
        skip_dns: bool = False,
        skip_orchestrator: bool = False,
        env_secrets: Dict[str, str] | None = None,
        timeout: int = 1800,
    ) -> Iterator[Dict[str, Any]]:
        body: Dict[str, Any] = {
            "manifest": manifest,
            "sourceName": source_name,
            "skipDns": skip_dns,
            "skipOrchestrator": skip_orchestrator,
        }
        if env_secrets is not None:
            body["envSecrets"] = env_secrets
        return self.stream(
            "POST",
            "/v1/deployments/stream",
            body,
            timeout=timeout,
        )

    def deploy_compose(
        self,
        *,
        manifest: str,
        compose_content: str,
        source_name: str,
        skip_dns: bool = False,
        skip_orchestrator: bool = False,
        env_secrets: Dict[str, str] | None = None,
        timeout: int = 1800,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "manifest": manifest,
            "composeContent": compose_content,
            "sourceName": source_name,
            "skipDns": skip_dns,
            "skipOrchestrator": skip_orchestrator,
        }
        if env_secrets is not None:
            body["envSecrets"] = env_secrets
        return self.request(
            "POST",
            "/v1/compose-deployments",
            body,
            timeout=timeout,
        )

    def deploy_compose_events(
        self,
        *,
        manifest: str,
        compose_content: str,
        source_name: str,
        skip_dns: bool = False,
        skip_orchestrator: bool = False,
        env_secrets: Dict[str, str] | None = None,
        timeout: int = 1800,
    ) -> Iterator[Dict[str, Any]]:
        body: Dict[str, Any] = {
            "manifest": manifest,
            "composeContent": compose_content,
            "sourceName": source_name,
            "skipDns": skip_dns,
            "skipOrchestrator": skip_orchestrator,
        }
        if env_secrets is not None:
            body["envSecrets"] = env_secrets
        return self.stream(
            "POST",
            "/v1/compose-deployments/stream",
            body,
            timeout=timeout,
        )

    def build_deploy(
        self,
        *,
        repo_url: str = "",
        build_node: str = "",
        provider_id: str = "",
        repository: str = "",
        ref: str = "",
        region: str = "",
        exposure: str = "",
        domain: str = "",
        port: int | None = None,
        platform: str = "",
        context: str = "",
        dockerfile: str = "",
        registry_host: str = "",
        proxy_mode: str = "auto",
        require_build_capabilities: list[str] | None = None,
        manifest: str = "",
        compose_sidecar: str = "",
        env_secrets: Dict[str, str] | None = None,
        timeout: int = 2400,
    ) -> Dict[str, Any]:
        require_build_capabilities = repository_build_requirements(require_build_capabilities, fallback_manifest=bool(manifest.strip()))
        if require_build_capabilities:
            self._require_build_capabilities()
        if proxy_mode == "direct":
            self._require_build_proxy_mode()
        if compose_sidecar:
            compose_sidecar = normalize_repo_relative_path(
                compose_sidecar, label="composeSidecar"
            )
            self._require_repository_compose_sidecar()
        return self.request("POST", "/v1/builds", self._with_build_queue(self._build_body(locals())), timeout=timeout)

    def build_deploy_events(
        self,
        *,
        repo_url: str = "",
        build_node: str = "",
        provider_id: str = "",
        repository: str = "",
        ref: str = "",
        region: str = "",
        exposure: str = "",
        domain: str = "",
        port: int | None = None,
        platform: str = "",
        context: str = "",
        dockerfile: str = "",
        registry_host: str = "",
        proxy_mode: str = "auto",
        require_build_capabilities: list[str] | None = None,
        manifest: str = "",
        compose_sidecar: str = "",
        env_secrets: Dict[str, str] | None = None,
        timeout: int = 2400,
    ) -> Iterator[Dict[str, Any]]:
        require_build_capabilities = repository_build_requirements(require_build_capabilities, fallback_manifest=bool(manifest.strip()))
        if require_build_capabilities:
            self._require_build_capabilities()
        if proxy_mode == "direct":
            self._require_build_proxy_mode()
        if compose_sidecar:
            compose_sidecar = normalize_repo_relative_path(
                compose_sidecar, label="composeSidecar"
            )
            self._require_repository_compose_sidecar()
        return self.stream("POST", "/v1/builds/stream", self._with_build_queue(self._build_body(locals())), timeout=timeout)

    def check_build_capabilities(self, *, required: list[str], build_node: str = "") -> Dict[str, Any]:
        """Read-only preflight; execution still checks the live agent and result."""
        required = normalize_build_capabilities(required)
        if required:
            self._require_build_capabilities()
        build = self.status().get("build")
        if not isinstance(build, dict):
            raise LumaError("Control did not return the Builder configuration")
        node_name = build_node or str(build.get("defaultNode") or "")
        nodes = build.get("nodes")
        record = next((item for item in nodes if isinstance(item, dict) and item.get("name") == node_name), None) if isinstance(nodes, list) else None
        if not record or record.get("ready") is not True:
            raise LumaError(f"builder {node_name or '(default)'} is not declared and ready")
        capabilities = record.get("storageCapabilities")
        advertised = {item for item in capabilities if isinstance(item, str)} if isinstance(capabilities, list) else set()
        missing = sorted(set(required) - advertised)
        if missing:
            raise LumaError(f"builder {node_name} does not support required build capabilities: {', '.join(missing)}; update the builder node agent before building")
        return {"buildNode": node_name, "buildCapabilities": required}

    def _require_build_capabilities(self) -> None:
        capabilities = self.health().get("capabilities")
        if not isinstance(capabilities, list) or REQUIRED_BUILD_CAPABILITY not in capabilities:
            raise LumaError(
                "Luma Control does not support required build capabilities; "
                "update the manager before using --require-build-capability"
            )

    def _require_repository_compose_sidecar(self) -> None:
        capabilities = self.health().get("capabilities") or []
        if not isinstance(capabilities, list) or "repository-compose-sidecar-v1" not in {
            str(item) for item in capabilities
        }:
            raise LumaError(
                "Luma Control does not support explicit Compose sidecar selection; "
                "update the manager before running this import"
            )

    def _require_build_proxy_mode(self) -> None:
        capabilities = self.health().get("capabilities") or []
        if not isinstance(capabilities, list) or "build-proxy-mode-v1" not in {
            str(item) for item in capabilities
        }:
            raise LumaError(
                "Luma Control does not support explicit direct builder networking; "
                "update the manager before using --proxy-mode direct"
            )

    @staticmethod
    def _build_body(values: Dict[str, Any]) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if values.get("repo_url"):
            body["repoUrl"] = values["repo_url"]
        if values.get("build_node"):
            body["buildNode"] = values["build_node"]
        if values.get("provider_id"):
            body["providerId"] = values["provider_id"]
        if values.get("repository"):
            body["repository"] = values["repository"]
        optional = {
            "ref": values.get("ref"),
            "region": values.get("region"),
            "exposure": values.get("exposure"),
            "domain": values.get("domain"),
            "platform": values.get("platform"),
            "context": values.get("context"),
            "dockerfile": values.get("dockerfile"),
            "registryHost": values.get("registry_host"),
            "manifest": values.get("manifest"),
            "composeSidecar": values.get("compose_sidecar"),
        }
        for key, value in optional.items():
            if value:
                body[key] = value
        required = repository_build_requirements(values.get("require_build_capabilities"), fallback_manifest=bool(values.get("manifest")))
        if required:
            body["requireBuildCapabilities"] = required
        proxy_mode = str(values.get("proxy_mode") or "auto").strip().lower()
        if proxy_mode not in {"auto", "direct"}:
            raise LumaError("proxy mode must be auto or direct")
        if proxy_mode == "direct":
            # Keep both representations so upgraded Control can retain the
            # user's intent and can distinguish explicit empty from omission.
            body["proxyMode"] = "direct"
            body["proxy"] = ""
        if values.get("port"):
            body["port"] = int(values["port"])
        if values.get("env_secrets") is not None:
            body["envSecrets"] = values["env_secrets"]
        return body

    @staticmethod
    def _query_path(path: str, query: Dict[str, Any] | None = None) -> str:
        return path + ("?" + urllib.parse.urlencode(query) if query else "")

    def list_builds(self, *, query: Dict[str, Any] | None = None) -> Dict[str, Any]:
        return self.request("GET", self._query_path("/v1/builds", query))

    def history(self, *, query: Dict[str, Any] | None = None) -> Dict[str, Any]:
        return self.request("GET", self._query_path("/v1/history", query))

    def history_detail(self, kind: str, record_id: str, *, query: Dict[str, Any] | None = None) -> Dict[str, Any]:
        path = "/v1/history/" + urllib.parse.quote(kind, safe="") + "/" + urllib.parse.quote(record_id, safe="")
        return self.request("GET", self._query_path(path, query))

    def list_workflows(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/workflows")

    def get_workflow(self, name: str) -> Dict[str, Any]:
        return self.request("GET", f"/v1/workflows/{urllib.parse.quote(name, safe='')}")

    def check_workflow(self, body: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self.request("POST", "/v1/workflows/check", body)
        except LumaError as exc:
            if "control API error 404" in str(exc):
                raise LumaError("Luma Control does not support automatic workflow checks; update the manager before deploying with this CLI") from exc
            raise

    def record_workflow(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("POST", "/v1/workflows", body)

    def _with_build_queue(self, body: Dict[str, Any]) -> Dict[str, Any]:
        if not hasattr(self, "_build_queue_supported"):
            self._build_queue_supported = "build-queue-v1" in (self.health().get("capabilities") or [])
        if not self._build_queue_supported:
            return body
        queued = {**body, "queue": True}
        workflow = getattr(self, "_queued_workflow", None)
        if isinstance(workflow, dict):
            queued["workflow"] = workflow
        return queued

    def prepare_local_build(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("POST", "/v1/builds/local/prepare", self._with_build_queue(body))

    def complete_local_build(
        self,
        build_id: str,
        *,
        build_result: Dict[str, Any],
        env_secrets: Dict[str, str] | None = None,
        timeout: int = 2400,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"buildResult": build_result}
        if env_secrets is not None:
            body["envSecrets"] = env_secrets
        return self.request(
            "POST",
            f"/v1/builds/local/{urllib.parse.quote(build_id, safe='')}/complete",
            self._with_build_queue(body),
            timeout=timeout,
        )

    def fail_local_build(self, build_id: str, message: str) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/v1/builds/local/{urllib.parse.quote(build_id, safe='')}/fail",
            {"message": str(message)},
        )

    def get_build(self, build_id: str, *, query: Dict[str, Any] | None = None, timeout: float = 30) -> Dict[str, Any]:
        return self.request("GET", self._query_path(f"/v1/builds/{urllib.parse.quote(build_id, safe='')}", query), timeout=timeout)

    def retry_build(self, build_id: str, *, timeout: int = 2400, env_secrets: Dict[str, str] | None = None, require_build_capabilities: list[str] | None = None) -> Dict[str, Any]:
        required = normalize_build_capabilities(require_build_capabilities)
        if required:
            self._require_build_capabilities()
        body: Dict[str, Any] = {}
        if required:
            body["requireBuildCapabilities"] = required
        if env_secrets is not None:
            body["envSecrets"] = env_secrets
        return self.request("POST", f"/v1/builds/{urllib.parse.quote(build_id, safe='')}/retry", self._with_build_queue(body), timeout=timeout)

    def cancel_build(self, build_id: str) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/v1/builds/{urllib.parse.quote(build_id, safe='')}/cancel",
            {},
        )

    def configure_build(
        self,
        *,
        node: str = "",
        nodes: list[str] | None = None,
        default_node: str = "",
        registry_host: str | None = None,
        push_host: str | None = None,
        local_registry_host: str | None = None,
        registry_namespace: str | None = None,
        direct_egress_nodes: list[str] | None = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if node:
            body["node"] = node
        if nodes is not None:
            body["nodes"] = nodes
        if default_node:
            body["defaultNode"] = default_node
        if registry_host is not None:
            body["registryHost"] = registry_host
        if push_host is not None:
            body["pushHost"] = push_host
        if local_registry_host is not None:
            body["localRegistryHost"] = local_registry_host
        if registry_namespace is not None:
            body["registryNamespace"] = registry_namespace
        if direct_egress_nodes is not None:
            body["directEgressNodes"] = direct_egress_nodes
        return self.request("POST", "/v1/builds/config", body)

    def registry_serve(
        self,
        *,
        node: str,
        port: int = 5000,
        image: str = "",
        name: str = "",
        domain: str = "",
        username: str = "",
        password: str = "",
        activate: bool = True,
        timeout: int = 1800,
    ) -> Dict[str, Any]:
        return self.request("POST", "/v1/registry/serve", self._registry_serve_body(locals()), timeout=timeout)

    def registry_serve_events(
        self,
        *,
        node: str,
        port: int = 5000,
        image: str = "",
        name: str = "",
        domain: str = "",
        username: str = "",
        password: str = "",
        activate: bool = True,
        timeout: int = 1800,
    ) -> Iterator[Dict[str, Any]]:
        return self.stream("POST", "/v1/registry/serve/stream", self._registry_serve_body(locals()), timeout=timeout)

    @staticmethod
    def _registry_serve_body(values: Dict[str, Any]) -> Dict[str, Any]:
        body: Dict[str, Any] = {"node": values["node"], "port": int(values.get("port") or 5000)}
        for src, dst in (
            ("image", "image"),
            ("name", "name"),
            ("domain", "domain"),
            ("username", "username"),
            ("password", "password"),
        ):
            if values.get(src):
                body[dst] = str(values[src])
        body["activate"] = bool(values.get("activate", True))
        return body

    def remove_service(
        self,
        *,
        name: str,
        skip_dns: bool = False,
        skip_orchestrator: bool = False,
        delete_storage: bool = False,
        dry_run: bool = False,
        timeout: int = 300,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "name": name,
            "skipDns": skip_dns,
            "skipOrchestrator": skip_orchestrator,
            "deleteStorage": delete_storage,
            "dryRun": dry_run,
        }
        return self.request("POST", "/v1/services/remove", body, timeout=timeout)

    def rollback_service(
        self,
        *,
        name: str,
        version: int | None = None,
        timeout: int = 120,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name}
        if version is not None:
            body["version"] = version
        return self.request("POST", "/v1/services/rollback", body, timeout=timeout)

    def service_history(self, *, name: str, timeout: int = 60) -> Dict[str, Any]:
        return self.request("POST", "/v1/services/history", {"name": name}, timeout=timeout)

    def list_secrets(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/secrets")

    def set_secret(self, *, name: str, value: str, scope: str = "") -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name, "value": value}
        if scope:
            body["scope"] = scope
        return self.request("POST", "/v1/secrets", body)

    def remove_secret(self, *, name: str, scope: str = "") -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name}
        if scope:
            body["scope"] = scope
        return self.request("POST", "/v1/secrets/remove", body)

    def list_registries(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/registries")

    def set_registry(self, *, host: str, username: str, password: str) -> Dict[str, Any]:
        return self.request("POST", "/v1/registries", {"host": host, "username": username, "password": password})

    def remove_registry(self, *, host: str) -> Dict[str, Any]:
        return self.request("POST", "/v1/registries/remove", {"host": host})

    def registry_inventory(self, *, refresh: bool = False, timeout: int = 900) -> Dict[str, Any]:
        suffix = "?refresh=true" if refresh else ""
        return self.request(
            "GET",
            f"/v1/registry/inventory{suffix}",
            timeout=timeout,
            headers={"Accept-Encoding": "gzip"},
        )

    def registry_policy(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/registry/policy")

    def set_registry_policy(self, policy: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("POST", "/v1/registry/policy", policy)

    def preview_registry_deletion(self, manifests: list[Dict[str, str]], *, manual_override: bool = False, timeout: int = 900) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/v1/registry/deletions/preview",
            {"manifests": manifests, "manualOverride": bool(manual_override)},
            timeout=timeout,
        )

    def create_registry_deletion(self, manifests: list[Dict[str, str]], *, manual_override: bool = False, timeout: int = 900) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/v1/registry/deletions",
            {"manifests": manifests, "confirm": "delete", "manualOverride": bool(manual_override)},
            timeout=timeout,
        )

    def registry_deletion_action(self, deletion_id: str, action: str, *, force: bool = False, timeout: int = 4200) -> Dict[str, Any]:
        if action not in {"cancel", "execute", "restore"}:
            raise LumaError("registry deletion action must be cancel, execute, or restore")
        encoded = urllib.parse.quote(str(deletion_id), safe="")
        return self.request("POST", f"/v1/registry/deletions/{encoded}/{action}", {"force": bool(force)}, timeout=timeout)

    def registry_gc(self, *, preview: bool = True, force: bool = False, timeout: int = 4200) -> Dict[str, Any]:
        path = "/v1/registry/gc/preview" if preview else "/v1/registry/gc"
        return self.request("POST", path, {"force": bool(force)}, timeout=timeout)

    def create_passkey_enrollment(self, *, name: str = "") -> Dict[str, Any]:
        return self.request("POST", "/v1/auth/enrollments", {"name": name} if name else {})

    def list_passkeys(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/auth/passkeys")

    def remove_passkey(self, passkey_id: str) -> Dict[str, Any]:
        return self.request("POST", "/v1/auth/passkeys/remove", {"id": passkey_id})

    def set_require_passkey(self, enabled: bool) -> Dict[str, Any]:
        return self.request("POST", "/v1/auth/settings", {"requirePasskey": enabled})

    def list_browser_sessions(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/auth/sessions")

    def revoke_browser_sessions(self, *, session_id: str = "") -> Dict[str, Any]:
        return self.request("POST", "/v1/auth/sessions/revoke", {"id": session_id} if session_id else {"all": True})

    def rbac_me(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/rbac/me")

    def list_rbac_users(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/rbac/users")

    def create_rbac_user(
        self,
        *,
        username: str,
        role: str,
        display_name: str = "",
        email: str = "",
        app_scopes: list[str] | None = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"username": username, "role": role}
        if display_name:
            body["displayName"] = display_name
        if email:
            body["email"] = email
        if app_scopes is not None:
            body["appScopes"] = list(app_scopes)
        return self.request("POST", "/v1/rbac/users", body)

    def update_rbac_user(
        self,
        user_id: str,
        *,
        display_name: str | None = None,
        email: str | None = None,
        role: str | None = None,
        app_scopes: list[str] | None = None,
        status: str | None = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if display_name is not None:
            body["displayName"] = display_name
        if email is not None:
            body["email"] = email
        if role is not None:
            body["role"] = role
        if app_scopes is not None:
            body["appScopes"] = list(app_scopes)
        if status is not None:
            body["status"] = status
        return self.request("POST", f"/v1/rbac/users/{urllib.parse.quote(str(user_id), safe='')}", body)

    def invite_rbac_user(self, user_id: str, *, name: str = "") -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/v1/rbac/users/{urllib.parse.quote(str(user_id), safe='')}/invite",
            {"name": name} if name else {},
        )

    def disable_rbac_user(self, user_id: str) -> Dict[str, Any]:
        return self.request("POST", f"/v1/rbac/users/{urllib.parse.quote(str(user_id), safe='')}/disable", {})

    def enable_rbac_user(self, user_id: str) -> Dict[str, Any]:
        return self.request("POST", f"/v1/rbac/users/{urllib.parse.quote(str(user_id), safe='')}/enable", {})

    def list_rbac_tokens(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/rbac/tokens")

    def create_rbac_token(
        self,
        *,
        name: str,
        user_id: str = "",
        kind: str = "user",
        role: str = "",
        app_scopes: list[str] | None = None,
        permissions: list[str] | None = None,
        expires_in_days: float | None = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name, "kind": kind}
        if user_id:
            body["userId"] = user_id
        if role:
            body["role"] = role
        if app_scopes is not None:
            body["appScopes"] = list(app_scopes)
        if permissions is not None:
            body["permissions"] = list(permissions)
        if expires_in_days is not None:
            body["expiresInDays"] = expires_in_days
        return self.request("POST", "/v1/rbac/tokens", body)

    def revoke_rbac_token(self, token_id: str) -> Dict[str, Any]:
        return self.request("POST", f"/v1/rbac/tokens/{urllib.parse.quote(str(token_id), safe='')}/revoke", {})

    def cdn_check(self) -> Dict[str, Any]:
        return self.request("POST", "/v1/cdn/check", {}, timeout=60)

    def cdn_status(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/cdn")

    def cdn_purge(self, domain: str, paths: list[str]) -> Dict[str, Any]:
        return self.request("POST", "/v1/cdn/purge", {"domain": domain, "paths": paths}, timeout=60)

    def cdn_remove(self, domain: str) -> Dict[str, Any]:
        return self.request("POST", "/v1/cdn/remove", {"domain": domain}, timeout=60)

    def list_git_providers(self) -> Dict[str, Any]:
        return self.request("GET", "/v1/git-providers")

    def set_git_provider(
        self,
        *,
        provider_type: str,
        account: str,
        token: str,
        base_url: str = "",
        clone_base_url: str = "",
        username: str = "",
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"type": provider_type, "account": account, "token": token}
        if base_url:
            body["baseUrl"] = base_url
        if clone_base_url:
            body["cloneBaseUrl"] = clone_base_url
        if username:
            body["username"] = username
        return self.request("POST", "/v1/git-providers", body)

    def remove_git_provider(self, *, provider_id: str) -> Dict[str, Any]:
        return self.request("POST", "/v1/git-providers/remove", {"id": provider_id})

    def list_git_provider_repositories(self, *, provider_id: str) -> Dict[str, Any]:
        return self.request("GET", f"/v1/git-providers/{urllib.parse.quote(provider_id, safe='')}/repositories")

    def list_git_provider_refs(self, *, provider_id: str, repository: str) -> Dict[str, Any]:
        owner, _, repo = repository.partition("/")
        if not owner or not repo:
            raise LumaError("repository must be owner/repo")
        return self.request(
            "GET",
            f"/v1/git-providers/{urllib.parse.quote(provider_id, safe='')}/repositories/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}/refs",
        )


def _timeout_message(path: str, timeout: int) -> str:
    message = f"control API timed out after {timeout:g}s waiting for {path}"
    if path == "/v1/deployments":
        message += (
            "; the manager may still be applying the deployment. "
            "Check `nomad job status <service>` and luma-control allocation logs, "
            "or retry with `luma deploy <service.yaml> --timeout 3600`."
        )
    return message
