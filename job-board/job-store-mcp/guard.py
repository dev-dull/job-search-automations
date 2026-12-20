"""Auth, limits and the audit log for the job-store MCP server.

The server is network-facing, and the job-store behind it has no auth of its
own (#87), so these are the only checks between a caller and the board:

- A bearer token in the `Authorization` header, compared in constant time.
  A token anywhere in the URL is never accepted: on a server that can make
  writes with no undo, a URL that leaks into a log is a credential leak.
- A global failed-attempt breaker. After N bad or missing tokens in a window,
  every request gets 429 until the window rolls. Global, not per-IP: behind
  an ingress every caller has the ingress controller's address.
- An hourly cap on destructive writes. The threat it addresses is the
  legitimate user's own agent looping, not an attacker: the job-store has no
  reopen endpoint, so a runaway dismiss can't be undone through the API.
- One JSON audit line per write on stdout. The token is never logged.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass

MIN_TOKEN_LENGTH = 32

log = logging.getLogger("job-store-mcp.auth")


@dataclass(frozen=True)
class Settings:
    token: str
    job_store_url: str
    max_failed_auth: int = 10
    failed_auth_window_sec: int = 300
    max_writes_per_hour: int = 20
    # Paid submissions per rolling 24 hours: -1 uncapped, 0 tool disabled.
    max_submissions_per_day: int = 10
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    port: int = 8080

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        env = os.environ if env is None else env
        token = env.get("MCP_TOKEN", "")
        if len(token) < MIN_TOKEN_LENGTH:
            raise SystemExit(
                f"MCP_TOKEN must be set to at least {MIN_TOKEN_LENGTH} characters "
                "(e.g. `openssl rand -hex 32`); refusing to start without it.")
        url = env.get("JOB_STORE_URL", "")
        if not url:
            raise SystemExit("JOB_STORE_URL must be set to the job-store's base URL.")
        return cls(
            token=token,
            job_store_url=url,
            max_failed_auth=_positive_int(env, "MCP_MAX_FAILED_AUTH", 10),
            failed_auth_window_sec=_positive_int(env, "MCP_FAILED_AUTH_WINDOW_SEC", 300),
            max_writes_per_hour=_positive_int(env, "MCP_MAX_WRITES_PER_HOUR", 20),
            max_submissions_per_day=_cap_int(env, "MCP_MAX_SUBMISSIONS_PER_DAY", 10),
            allowed_hosts=_csv(env.get("MCP_ALLOWED_HOSTS", "")),
            allowed_origins=_csv(env.get("MCP_ALLOWED_ORIGINS", "")),
            port=_positive_int(env, "PORT", 8080),
        )


def _positive_int(env, name, default):
    raw = env.get(name, "")
    if raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {raw!r}") from None
    if value < 1:
        raise SystemExit(f"{name} must be at least 1, got {value}")
    return value


def _cap_int(env, name, default):
    """A cap where -1 means no limit and 0 means none allowed."""
    raw = env.get(name, "")
    if raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {raw!r}") from None
    if value < -1:
        raise SystemExit(f"{name} must be -1 (uncapped), 0 (off) or a positive number, got {value}")
    return value


def _csv(raw):
    return tuple(p.strip() for p in raw.split(",") if p.strip())


class SlidingWindow:
    """Counts events in the last `window` seconds. Thread-safe."""

    def __init__(self, limit: int, window: float, clock=time.monotonic):
        self.limit = limit
        self.window = window
        self._clock = clock
        self._events: deque[float] = deque()
        self._lock = threading.Lock()

    def _trim(self, now):
        while self._events and now - self._events[0] >= self.window:
            self._events.popleft()

    def full(self) -> bool:
        with self._lock:
            self._trim(self._clock())
            return len(self._events) >= self.limit

    def add(self) -> None:
        with self._lock:
            now = self._clock()
            self._trim(now)
            self._events.append(now)

    def remaining(self) -> int:
        with self._lock:
            self._trim(self._clock())
            return max(0, self.limit - len(self._events))

    def reserve(self) -> float | None:
        """Record an event if there's room and return its token (pass it to
        refund); None, with nothing recorded, if the window is full."""
        with self._lock:
            now = self._clock()
            self._trim(now)
            if len(self._events) >= self.limit:
                return None
            self._events.append(now)
            return now

    def try_add(self) -> bool:
        """Record an event if there's room; False (and nothing recorded) if not."""
        return self.reserve() is not None

    def refund(self, token: float) -> None:
        """Give back the reservation `token` (an attempt that cost nothing).
        It removes that reservation, not merely the newest event, so a
        concurrent writer's slot is never given back in its place. Events with
        the same timestamp expire together, so which of them goes is moot."""
        with self._lock:
            try:
                self._events.remove(token)
            except ValueError:
                pass  # already aged out of the window


class BearerAuthMiddleware:
    """ASGI middleware: bearer token, failed-attempt breaker, /healthz open."""

    OPEN_PATHS = ("/healthz",)

    def __init__(self, app, *, token: str, breaker: SlidingWindow):
        self.app = app
        self._token = token.encode()
        self.breaker = breaker

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") in self.OPEN_PATHS:
            return await self.app(scope, receive, send)
        if self.breaker.full():
            return await _json_response(send, 429, {"error": "too many failed auth attempts; try later"})
        if not self._authorized(scope):
            self.breaker.add()
            # Never log the path or headers: either could carry a token.
            client = (scope.get("client") or ("unknown",))[0]
            log.warning("auth failed: method=%s from=%s", scope.get("method"), client)
            return await _json_response(
                send, 401, {"error": "unauthorized"},
                extra_headers=[(b"www-authenticate", b'Bearer realm="job-store-mcp"')])
        return await self.app(scope, receive, send)

    def _authorized(self, scope) -> bool:
        values = [v for k, v in scope.get("headers", []) if k.lower() == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, presented = values[0].partition(b" ")
        if scheme.lower() != b"bearer" or not presented:
            return False
        return hmac.compare_digest(presented.strip(), self._token)


async def _json_response(send, status, payload, extra_headers=()):
    body = json.dumps(payload).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                            *extra_headers]})
    await send({"type": "http.response.body", "body": body})


def audit(tool: str, args: dict, *, ok: bool, client: str | None,
          detail: str | None = None, stream=None, event: str = "write",
          **extra) -> None:
    """One JSON line per write or submission. Arguments are the tool's own
    (job ids, outcome flags, notes, URLs); nothing secret passes through a
    tool call. Posting text is not logged, only its length."""
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "event": event, "tool": tool, "args": args, "ok": ok,
              "client": client, **extra}
    if detail:
        record["detail"] = detail
    print(json.dumps(record, sort_keys=True), file=stream or sys.stdout, flush=True)
