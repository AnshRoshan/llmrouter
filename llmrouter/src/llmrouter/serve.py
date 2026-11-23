"""`llmrouter serve` — the decision engine as an HTTP sidecar.

Zero dependencies (stdlib `http.server`), single-purpose: a gateway that already
owns its transport (LiteLLM custom router, Bifrost routing rule, Envoy ext_authz,
your own proxy) asks *us* which (model, backend) to use and executes the call
itself. This is the integration surface that lets the engine ride alongside
production gateways instead of replacing them.

    POST /decide   {RoutingRequest payload}          -> {Decision payload}
                   {"requests": [payload, ...]}      -> {"decisions": [...]}
    GET  /stats    routing/session/backend telemetry -> {...}
    GET  /healthz  liveness for load balancers       -> {"ok": true}

Feedback closes the loop here too: when the caller's *next* request includes
`"observed_usage": {"cache_read_tokens": N, "cache_write_tokens": M}` (the
provider counters from the previous turn), the sidecar folds them into session
affinity — the learned-hit-rate machinery works across the HTTP boundary.

Security posture: binds 127.0.0.1 by default; pass --token to require
`Authorization: Bearer <token>`. This is a sidecar, not a public endpoint.

The Decision/Request JSON mirrors the TypeScript `serve.ts` byte-for-byte, so
one gateway client works against either runtime.
"""
from __future__ import annotations

import argparse
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping

from . import __version__
from .learning import QualityModel
from .router import Router
from .trace import TraceSink
from .types import RoutingRequest

MAX_BODY_BYTES = 10 * 1024 * 1024
MAX_BATCH = 256
# Concurrent in-flight requests before shedding load with 503.
MAX_CONCURRENT_REQUESTS = 64


class _Handler(BaseHTTPRequestHandler):
    server: "_Sidecar"

    # ---- plumbing --------------------------------------------------------- #
    def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
        if self.server.verbose:
            super().log_message(fmt, *args)

    def _send(self, status: int, obj: Mapping[str, Any]) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        token = self.server.token
        if token is None:
            return True
        got = self.headers.get("authorization", "")
        # Constant-time comparison: a plain `==` leaks the token one
        # byte-timing at a time — the same authz class LiteLLM was burned on.
        return hmac.compare_digest(got.encode(), f"Bearer {token}".encode())

    # ---- routes ----------------------------------------------------------- #
    def do_GET(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler API
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        if self.path == "/healthz":
            return self._send(200, {
                "ok": True,
                "engine": "llmrouter",
                "version": __version__,
                "models": len(self.server.router.prices),
                "backends": len(self.server.router.backends),
            })
        if self.path == "/stats":
            return self._send(200, self.server.router.stats())
        return self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler API
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        if self.path != "/decide":
            return self._send(404, {"error": "not found"})
        if not self.server.slots.acquire(blocking=False):
            return self._send(503, {"error": "sidecar saturated; retry shortly"})
        try:
            return self._decide()
        finally:
            self.server.slots.release()

    def _decide(self) -> None:
        try:
            length = int(self.headers.get("content-length") or 0)
            if length <= 0 or length > MAX_BODY_BYTES:
                return self._send(400, {"error": "body must be 10MB or less"})
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                return self._send(400, {"error": "body must be a JSON object"})
        except (ValueError, json.JSONDecodeError, RecursionError) as exc:
            # RecursionError: deeply-nested JSON would otherwise take down the
            # handler thread with an unhandled 500.
            return self._send(400, {"error": f"invalid JSON: {exc}"})

        # Batch form: {"requests": [RoutingRequest, ...]} -> {"decisions":
        # [Decision, ...]}. One round-trip for gateways scoring a fan-out
        # (retry probes, A/B shards, the eval harness). Single-request form
        # is unchanged, so existing gateway clients keep working.
        if "requests" in payload:
            return self._decide_batch(payload)

        return self._decide_one(payload)

    def _decide_one(self, payload: Mapping[str, Any]) -> None:
        try:
            req = RoutingRequest.from_payload(payload)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            return self._send(400, {"error": str(exc)})

        try:
            with self.server.lock:
                # Feed the previous turn's provider counters in first, so THIS
                # decision already sees the learned hit rate.
                usage = payload.get("observed_usage")
                if usage:
                    from .adapters import Usage
                    self.server.router.note_usage(
                        req,
                        Usage(
                            input_tokens=int(usage.get("input_tokens", 0) or 0),
                            output_tokens=int(usage.get("output_tokens", 0) or 0),
                            cache_read_tokens=int(usage.get("cache_read_tokens", 0) or 0),
                            cache_write_tokens=int(usage.get("cache_write_tokens", 0) or 0),
                        ),
                    )
                decision = self.server.router.decide(req)
                # Pin the session for THIS turn so the next one is sticky —
                # the caller executes; we keep the affinity memory.
                self.server.router.note_decision(req, decision)
        except RuntimeError as exc:  # every candidate filtered out
            return self._send(422, {"error": str(exc)})
        return self._send(200, decision.to_payload())

    def _decide_batch(self, payload: Mapping[str, Any]) -> None:
        requests = payload.get("requests")
        if not isinstance(requests, list) or not requests:
            return self._send(400, {"error": '"requests" must be a non-empty array'})
        if len(requests) > MAX_BATCH:
            return self._send(400, {"error": f"batch is limited to {MAX_BATCH} requests"})
        decisions: list[Mapping[str, Any]] = []
        try:
            with self.server.lock:
                for item in requests:
                    if not isinstance(item, dict):
                        return self._send(400, {"error": "batch items must be JSON objects"})
                    try:
                        req = RoutingRequest.from_payload(item)
                    except (ValueError, KeyError, TypeError, AttributeError) as exc:
                        return self._send(400, {"error": str(exc)})
                    decision = self.server.router.decide(req)
                    self.server.router.note_decision(req, decision)
                    decisions.append(decision.to_payload())
        except RuntimeError as exc:
            # All-or-nothing: a batch is one scoring pass for the caller's
            # fan-out, so a dead fleet fails the batch rather than half-filling.
            return self._send(422, {"error": str(exc)})
        return self._send(200, {"decisions": decisions})


class _Sidecar(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, router: Router, host: str, port: int,
                 token: str | None, verbose: bool,
                 max_concurrent: int = MAX_CONCURRENT_REQUESTS) -> None:
        super().__init__((host, port), _Handler)
        self.router = router
        self.token = token
        self.verbose = verbose
        # SessionStore and BackendHealth are plain dicts — one lock keeps the
        # decide+learn critical section honest under ThreadingHTTPServer.
        self.lock = threading.Lock()
        # Resource-exhaustion guard: ThreadingHTTPServer would otherwise spawn
        # an unbounded thread per connection. Over the cap we answer 503 and
        # shed load rather than queue (the gateway retries us, not waits).
        self.slots = threading.BoundedSemaphore(max_concurrent)


def build_router(quality_model_path: str | None = None,
                 state_path: str | None = None,
                 trace_path: str | None = None) -> Router:
    """Decision-capable router over the bundled defaults (no keys, no network)."""
    quality_model = (QualityModel.load(quality_model_path)
                     if quality_model_path else None)
    state_store = None
    if state_path:
        from .store import FileStateStore
        # autosave every decision: sidecar traffic is low-rate and durable
        # affinity is the entire point of running one.
        state_store = FileStateStore(state_path, autosave_every=1)
    trace = TraceSink(trace_path) if trace_path else None
    return Router.pure(quality_model=quality_model, state_store=state_store,
                       trace=trace)


#: Interfaces that are safe without a token (local-only). Bifrost's
#: CVE-2026-90898 and LiteLLM's `sk-1234` installs were both "management API
#: with no auth on a non-loopback interface" — refuse that combination.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def create_server(router: Router, host: str = "127.0.0.1", port: int = 8787,
                  token: str | None = None, verbose: bool = False,
                  max_concurrent: int = MAX_CONCURRENT_REQUESTS) -> _Sidecar:
    if host not in LOOPBACK_HOSTS and not token:
        raise ValueError(
            f"refusing to bind {host!r} without --token: an unauthenticated "
            "decide-sidecar on a non-loopback interface is an open routing "
            "API (the Bifrost CVE-2026-90898 class). Bind 127.0.0.1 or pass "
            "a token."
        )
    return _Sidecar(router, host, port, token, verbose, max_concurrent)


def cmd_serve(args: argparse.Namespace) -> int:
    router = build_router(args.quality_model, args.state, args.trace)
    httpd = create_server(router, args.host, args.port, args.token, args.verbose)
    where = f"http://{args.host}:{args.port}"
    print(f"llmrouter decide-sidecar on {where}  "
          f"(POST {where}/decide, GET {where}/stats, GET {where}/healthz)"
          + ("  [auth: bearer token required]" if args.token else "")
          + (f"  [trace: {args.trace}]" if args.trace else ""))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        if args.state:
            router.save_state()
        router.close_trace()
        httpd.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry (`python -m llmrouter.serve`); normally reached via
    `python -m llmrouter serve` in cli.main."""
    parser = argparse.ArgumentParser(prog="llmrouter serve")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--token", default=None)
    parser.add_argument("--quality-model", default=None)
    parser.add_argument("--state", default=None)
    parser.add_argument("--trace", default=None,
                        help="append every decision/usage/feedback event to "
                             "this JSONL flight-recorder file")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    return cmd_serve(args)


__all__ = ["build_router", "create_server", "cmd_serve", "MAX_BODY_BYTES",
           "MAX_BATCH", "MAX_CONCURRENT_REQUESTS", "LOOPBACK_HOSTS"]
