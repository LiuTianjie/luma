// Shared HTTP helpers for the Control /v1 API.
//
// Dashboard API calls authenticate with the browser's HttpOnly session cookie
// (signed in with a passkey or the management token), parse JSON with the same
// error contract, and long-running actions stream NDJSON. This module centralizes
// those three concerns so the per-resource API files stay thin.

// Pages receive a credential string. A signed-in browser holds a session marker,
// never the management token: the cookie travels with same-origin requests and
// no Authorization header is sent. Each sign-in gets a fresh marker so cached
// snapshots never cross sessions.
const SESSION_PREFIX = "session:";
export const UNAUTHORIZED_EVENT = "luma:unauthorized";

export class ApiError extends Error {
  readonly status: number;
  readonly code?: string;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

export function notifyUnauthorized(): void {
  if (typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
    window.dispatchEvent(new CustomEvent(UNAUTHORIZED_EVENT));
  }
}

export function sessionCredential(): string {
  return `${SESSION_PREFIX}${Date.now().toString(36)}`;
}

export function isSessionCredential(token: string): boolean {
  return token.startsWith(SESSION_PREFIX);
}

export function authHeaders(token: string, json = false): Record<string, string> {
  const headers: Record<string, string> = isSessionCredential(token) ? {} : { Authorization: `Bearer ${token}` };
  if (json) headers["Content-Type"] = "application/json";
  return headers;
}

// Parse a response body as JSON, throwing a useful error on a non-2xx status or
// unparseable payload. Mirrors the contract the Control server uses: errors carry
// an `error` string.
export async function readJson<T = Record<string, unknown>>(response: Response): Promise<T> {
  const text = await response.text();
  if (response.status === 401) notifyUnauthorized();
  let payload: Record<string, unknown> = {};
  try {
    payload = text ? JSON.parse(text) : {};
  } catch {
    const message = `Invalid response format (HTTP ${response.status}): ${text.slice(0, 100)}`;
    if (!response.ok) throw new ApiError(message, response.status);
    throw new Error(message);
  }
  if (!response.ok) {
    const errorInfo = payload.errorInfo && typeof payload.errorInfo === "object" ? (payload.errorInfo as { code?: unknown }) : null;
    const code = typeof errorInfo?.code === "string" ? errorInfo.code : undefined;
    throw new ApiError(String(payload.error || `HTTP ${response.status}`), response.status, code);
  }
  return payload as T;
}

export async function apiGet<T = Record<string, unknown>>(path: string, token: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(path, { headers: authHeaders(token), signal });
  return readJson<T>(response);
}

export class GrafanaReadError extends Error {
  readonly status: number;

  constructor(status: number) {
    super(`Grafana HTTP ${status}`);
    this.status = status;
  }
}

// Use Grafana's session rotation protocol before repeating a read once.
// One AbortSignal bounds the original read, rotation and retry together.
export async function grafanaGet<T>(path: string, token: string, signal: AbortSignal): Promise<T> {
  if (!path.startsWith("/grafana/")) throw new Error("Expected a local Grafana path");
  const options = { headers: authHeaders(token), signal };
  let response = await fetch(path, options);
  if (response.status === 401) {
    const failure = await response.clone().json().catch(() => null);
    if (failure?.messageId === "session.token.rotate") {
      const rotated = await fetch("/grafana/api/user/auth-tokens/rotate", { ...options, method: "POST" });
      if (!rotated.ok) throw new GrafanaReadError(rotated.status);
      response = await fetch(path, options);
    }
  }
  if (!response.ok) throw new GrafanaReadError(response.status);
  return readJson<T>(response);
}

export async function apiPost<T = Record<string, unknown>>(path: string, token: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(path, {
    method: "POST",
    headers: authHeaders(token, true),
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });
  return readJson<T>(response);
}

export type NdjsonOptions = {
  // Status value that marks the terminal frame carrying the result (default "done").
  doneStatus?: string;
  // Status value that marks a failure frame (default "fail").
  failStatus?: string;
  // Error thrown when the response has no readable body.
  unavailableMessage?: string;
};

// Consume an NDJSON stream, invoking `onEvent` for each JSON line. Resolves with the
// `result` field of the terminal `{status: doneStatus}` frame, and throws on a
// `{status: failStatus}` frame. A stream that ends without any terminal frame is
// treated as truncated (e.g. Control restarted mid-deploy) and throws instead of
// silently resolving — callers only use this for step-shaped streams, never for
// line-shaped log tails, which keep their own tolerant readers.
export async function consumeNdjson<T = unknown>(
  response: Response,
  onEvent: (event: Record<string, unknown>) => void,
  opts: NdjsonOptions = {},
): Promise<T> {
  const doneStatus = opts.doneStatus ?? "done";
  const failStatus = opts.failStatus ?? "fail";
  if (!response.ok) {
    const payload = await readJson(response);
    throw new Error(String(payload.error || `HTTP ${response.status}`));
  }
  if (!response.body) throw new Error(opts.unavailableMessage ?? "stream is unavailable");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let result: unknown = null;
  let sawTerminal = false;
  const handleLine = (line: string) => {
    if (!line.trim()) return;
    const event = JSON.parse(line) as Record<string, unknown>;
    onEvent(event);
    if (event.status === failStatus) {
      sawTerminal = true;
      throw new Error(String(event.message || "stream failed"));
    }
    if (event.status === doneStatus) {
      sawTerminal = true;
      result = event.result;
    }
  };
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n");
      buffer = lines.pop() || "";
      for (const line of lines) handleLine(line);
    }
    buffer += decoder.decode();
    handleLine(buffer);
  } finally {
    // Release the underlying connection on every exit path (fail frame, malformed
    // line, network cut); after a clean EOF this cancel is a no-op.
    reader.cancel().catch(() => {});
  }
  if (!sawTerminal) throw new Error("stream ended before completion");
  return result as T;
}
