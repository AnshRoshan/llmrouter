"""Bounded, synthetic loopback HTTP fixture; no actual provider or pricing data.

Provider/model strings in callers are only used for SDK protocol compatibility.
Every execution endpoint is a local test server and every key is a fixture.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

MOCK_KEY = "llmrouter-local-fixture-key"
SIDECAR_TOKEN = "llmrouter-loopback-test-token"
FLEET_PATH = Path(__file__).resolve().parent / "fixtures" / "local-fleet.json"
MAX_BODY = 1024 * 1024
MAX_CALLS = 256
MAX_CAPTURE_BYTES = 16 * 1024
MAX_CAPTURE_CALLS = 8
# What a usage hook counts for a call that succeeds: disjoint input buckets, and
# the 1h writes, a part of the writes.
HOOK_COUNTERS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens")
UsageHook = Callable[[str, int, int], dict[str, int]]


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def system_prefix(messages: list[dict[str, Any]]) -> tuple[str, int]:
    """Opaque ID and toy token count of the exact system prefix."""
    prefix = [m["content"] for m in messages if m["role"] == "system"]
    return (hashlib.sha256(_json_bytes(prefix)).hexdigest(),
            sum(max(1, len(s.split())) for s in prefix))


class _ProviderHandler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *args: Any) -> None:
        pass

    def _json(self, status: int, value: Any, *, retry_now: bool = False) -> None:
        raw = _json_bytes(value)
        self.send_response(status)
        if retry_now:
            self.send_header("Retry-After", "0")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        fixture = self.server.fixture
        with fixture._lock:
            fixture._arrivals += 1
        if self.path != "/v1/chat/completions":
            self._json(404, {"error": {"message": "unknown fixture route"}})
            return
        if self.headers.get("Authorization") != f"Bearer {MOCK_KEY}":
            self._json(401, {"error": {"message": "fixture authorization required"}})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= (MAX_CAPTURE_BYTES if fixture._capture_requests else MAX_BODY):
                raise ValueError
            captured_headers = None
            if fixture._capture_requests:
                # The optional golden witness records only bounded synthetic
                # requests, separately from the normal counters/usage rows.
                captured_headers = {}
                header_bytes = 0
                for key, value in self.headers.items():
                    name = key.lower()
                    header_bytes += len(name) + len(value)
                    if name in captured_headers or header_bytes > MAX_CAPTURE_BYTES:
                        # Do not hide an earlier duplicate value when checking
                        # forbidden markers. Only capture mode imposes this.
                        raise ValueError
                    captured_headers[name] = value
            raw = self.rfile.read(size)
            if fixture._capture_requests and len(raw) != size:
                raise ValueError
            data = json.loads(raw)
            model = data["model"]
            messages = data["messages"]
            stream = data.get("stream", False)
            if (not isinstance(model, str) or not isinstance(messages, list)
                    or type(stream) is not bool or not messages):
                raise ValueError
            if any(not isinstance(m, dict) or not isinstance(m.get("role"), str)
                   or not isinstance(m.get("content"), str) for m in messages):
                raise ValueError
        except (ValueError, KeyError, TypeError, UnicodeError):
            self._json(400, {"error": {"message": "invalid fixture chat request"}})
            return

        # Toy deterministic counters, never claimed to be tokenizer or real
        # provider usage: split on whitespace, one backend-local cache for the
        # exact system prefix, and no cache-write billing. Simulated read
        # bucket is disjoint from ordinary input. Failure counters are zero.
        total_input = sum(max(1, len(m["content"].split())) for m in messages)
        prefix_id, prefix_tokens = system_prefix(messages)
        content = f"fixture response from {fixture.backend_id}"
        output_tokens = len(content.split())
        with fixture._lock:
            if (len(fixture._calls) >= MAX_CALLS
                    or fixture._capture_requests and len(fixture._requests) >= MAX_CAPTURE_CALLS):
                self._json(429, {"error": {"message": "fixture call limit"}})
                return
            redirect = fixture._redirects.popleft() if fixture._redirects else None
            status = 307 if redirect is not None else (
                fixture._failures.popleft() if fixture._failures else 200)
            if fixture._usage_hook is not None:
                buckets = (fixture._usage_hook(prefix_id, prefix_tokens, total_input)
                           if status == 200 else dict.fromkeys(HOOK_COUNTERS, 0))
                reads = buckets["cache_read_tokens"]
            else:
                reads = (prefix_tokens if status == 200 and prefix_tokens >= 32
                         and prefix_id in fixture._cache else 0)
                if status == 200 and prefix_tokens >= 32:
                    fixture._cache.add(prefix_id)
                buckets = {"input_tokens": total_input - reads if status == 200 else 0,
                           "cache_read_tokens": reads, "cache_write_tokens": 0}
            record = {
                "backend": fixture.backend_id, "model": model, "stream": stream,
                "status": status, **buckets,
                "output_tokens": output_tokens if status == 200 else 0,
            }
            fixture._calls.append(record)
            if captured_headers is not None:
                fixture._requests.append((raw, captured_headers))
            ordinal = len(fixture._calls)
            hold = fixture._holds.popleft() if fixture._holds else None
            pause = (fixture._stream_holds.popleft()
                     if stream and status == 200 and fixture._stream_holds else None)
        if hold is not None:
            # Tests may cancel after the actual HTTP request arrives, before
            # response delivery. Bound the wait even if the test aborts.
            hold.wait(timeout=5)
        if redirect is not None:
            self.send_response(307)
            self.send_header("Location", redirect)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if status != 200:
            self._json(status, {"error": {
                "message": "synthetic local provider unavailable",
                "type": "server_error", "code": "fixture_unavailable",
            }}, retry_now=(status == 429))
            return
        usage = {
            "prompt_tokens": total_input, "completion_tokens": output_tokens,
            "total_tokens": total_input + output_tokens,
            "prompt_tokens_details": {"cached_tokens": reads},
        }
        response_id = f"chatcmpl-{fixture.backend_id}-{ordinal}"
        common = {"id": response_id, "model": model, "created": 0}
        if not stream:
            try:
                self._json(200, {**common, "object": "chat.completion", "usage": usage,
                                  "choices": [{"index": 0, "message": {
                                      "role": "assistant", "content": content,
                                  }, "finish_reason": "stop"}]})
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        # Use actual wire-format SSE, not LiteLLM's internal mock_response.
        for delta, reason in [
            ({"role": "assistant", "content": ""}, None),
            ({"content": content[:len(content) // 2]}, None),
            ({"content": content[len(content) // 2:]}, None),
            ({}, "stop"),
        ]:
            chunk = {**common, "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
            self.wfile.write(b"data: " + _json_bytes(chunk) + b"\n\n")
            self.wfile.flush()
            if pause and delta.get("content"):
                # Leave the response open until the consumer closes early.
                # Bound the wait and avoid writing to a disconnected client.
                paused, release = pause
                paused.set()
                release.wait(timeout=10)
                paused.clear()
                return
        stream_options = data.get("stream_options")
        if isinstance(stream_options, dict) and stream_options.get("include_usage") is True:
            self.wfile.write(b"data: " + _json_bytes({
                **common, "object": "chat.completion.chunk", "choices": [],
                "usage": usage,
            }) + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class LocalProvider:
    """Single mocked provider/backend, listening only on IPv4 loopback.

    `usage_hook(prefix_id, prefix_tokens, total_input)` replaces the toy cache
    and returns HOOK_COUNTERS. It is called for successful calls only.
    capture_requests is an opt-in in-memory synthetic wire witness (bounded
    separately); the default mock retains no request bodies or headers.
    """

    def __init__(self, backend_id: str, usage_hook: UsageHook | None = None, *, capture_requests: bool = False):
        self.backend_id = backend_id
        self._usage_hook = usage_hook
        if type(capture_requests) is not bool:
            raise ValueError("capture_requests must be a boolean")
        self._capture_requests = capture_requests
        self._requests: list[tuple[bytes, dict[str, str]]] = []
        self._lock = threading.Lock()
        self._calls: list[dict[str, Any]] = []
        self._arrivals = 0
        self._redirects: deque[str] = deque()
        self._failures: deque[int] = deque()
        self._holds: deque[threading.Event] = deque()
        self._stream_holds: deque[tuple[threading.Event, threading.Event]] = deque()
        self._cache: set[str] = set()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
        self._server.fixture = self
        self._server.daemon_threads = True
        self.api_base = f"http://127.0.0.1:{self._server.server_port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def calls(self) -> list[dict[str, Any]]:
        """Snapshots containing model, backend, status and fixture-only counts."""
        with self._lock:
            return [dict(c) for c in self._calls]

    @property
    def request_observations(self) -> list[tuple[bytes, dict[str, str]]]:
        """Only explicit synthetic wire captures; never added to calls/exported counters."""
        with self._lock:
            return [(raw, dict(headers)) for raw, headers in self._requests]

    @property
    def arrivals(self) -> int:
        """Counts every wire POST, including unauthorized redirects."""
        with self._lock:
            return self._arrivals

    def redirect_next(self, target: str) -> None:
        # Fixture-only, literal loopback target.
        if not target.startswith("http://127.0.0.1:"):
            raise ValueError("redirect fixture requires loopback target")
        with self._lock:
            self._redirects.append(target)

    def hold_next(self) -> threading.Event:
        event = threading.Event()
        with self._lock:
            self._holds.append(event)
        return event

    def hold_next_stream(self) -> tuple[threading.Event, threading.Event]:
        """Return (paused, release) for the first non-empty SSE text delta."""
        pause = threading.Event(), threading.Event()
        with self._lock:
            self._stream_holds.append(pause)
        return pause

    def fail_next(self, status: int = 503) -> None:
        if not 400 <= status <= 599:
            raise ValueError("fixture failure must be a 4xx/5xx response")
        with self._lock:
            self._failures.append(status)

    def __enter__(self) -> "LocalProvider":
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class SidecarProcess:
    """Start the actual installed core CLI on a private ephemeral port."""

    def __init__(self, fleet_path: str | Path, trace_path: str | Path, *, outcomes_v2: bool = False,
                 extra_flags: tuple[str, ...] = ()):
        self.fleet_path = Path(fleet_path).resolve()
        self.trace_path = Path(trace_path).resolve()
        self.token = SIDECAR_TOKEN
        self.outcomes_v2 = outcomes_v2
        self.extra_flags = tuple(extra_flags)
        self._process: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> "SidecarProcess":
        # Release the reserved ephemeral port only immediately before start.
        # The health probe checks process liveness before accepting it.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        self.endpoint = f"http://127.0.0.1:{port}/decide"
        env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "SYSTEMROOT", "WINDIR")
               if k in os.environ}
        env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"})
        self._process = subprocess.Popen([
            sys.executable, "-B", "-m", "llmrouter", "serve", "--host", "127.0.0.1",
            "--port", str(port), "--token", self.token,
            "--fleet-config", str(self.fleet_path),
            "--trace", str(self.trace_path), "--trace-redact",
            *(["--outcomes-v2"] if self.outcomes_v2 else []),
            *self.extra_flags,
        ], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        opener = build_opener(ProxyHandler({}))
        health_url = self.endpoint.removesuffix("/decide") + "/healthz"
        deadline = time.monotonic() + 20
        try:
            while time.monotonic() < deadline:
                if self._process.poll() is not None:
                    raise RuntimeError(f"fixture sidecar exited ({self._process.returncode})")
                try:
                    with opener.open(Request(health_url, headers={
                        "Authorization": "Bearer " + self.token,
                    }), timeout=0.25) as response:
                        body = json.loads(response.read(MAX_BODY))
                        if (body.get("ok") is True
                                and "allowed_pairs_v1" in body.get("capabilities", [])):
                            return self
                except (URLError, TimeoutError, ValueError):
                    pass
                time.sleep(0.05)
            raise RuntimeError("fixture sidecar did not become ready")
        except BaseException:
            self.__exit__()
            raise

    def decision_rows(self) -> list[dict[str, Any]]:
        """CLI sidecar trace decisions; the synthetic prompt text is redacted."""
        if not self.trace_path.exists():
            return []
        rows = []
        for line in self.trace_path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("event") == "decision":
                rows.append(row)
        return rows

    def __exit__(self, *_: Any) -> None:
        if self._process is not None:
            if self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait(timeout=3)
            self._process = None
