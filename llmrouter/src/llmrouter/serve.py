"""`llmrouter serve` — the decision engine as an HTTP sidecar.

Zero dependencies (stdlib `http.server`), single-purpose: a gateway that already
owns its transport (LiteLLM custom router, Bifrost routing rule, Envoy ext_authz,
your own proxy) asks *us* which (model, backend) to use and executes the call
itself. This is the integration surface that lets the engine ride alongside
production gateways instead of replacing it.

    POST /decide   {RoutingRequest payload}          -> {Decision payload}
                   {"requests": [payload, ...]}      -> {"decisions": [...]}
                   optional top-level "request_id"   -> echoed in the trace
                                                        + X-Request-Id header
    GET  /stats    routing/session/backend telemetry -> {...}
    GET  /metrics  Prometheus text exposition        -> text/plain
    GET  /ui       live dashboard (HTML, 5s refresh) -> text/html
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
import math
import re
import socket
import sys
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from typing import Any, Mapping

from .adapters import Usage
from .affinity_outcomes import AffinityOutcomeCoordinator, AffinityPlanningContext, AffinityPlan
from .canonical_identity import CANONICAL_V2, DEFAULT_IDENTITY, IdentityConfig

from . import __version__
from .learning import QualityModel
from .outcomes import OutcomeLedger, OutcomeLedgerError, RoutePair
from .router import Router
from .trace import DEFAULT_MAX_BYTES, DEFAULT_MAX_FILES, TraceSink
from .traceview import metrics_text, render_live_html
from .types import Decision, RoutingRequest

MAX_BODY_BYTES = 10 * 1024 * 1024
MAX_BATCH = 256
MAX_JSON_DEPTH = 128
STRICT_V2_PATHS = frozenset(("/decide/v2", "/feedback/v2", "/feedback/v2/final"))
AFFINITY_PATHS = frozenset(("/decide/v2/affinity", "/feedback/v2/affinity",
                            "/feedback/v2/affinity/final"))
AFFINITY_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "::1"))
_AFFINITY_SESSION_REF = re.compile(r"[0-9a-f]{64}", re.ASCII)
_AFFINITY_REQUEST_KEYS = frozenset(("request_id", "session_ref", "messages",
    "workload", "agent_profile", "tools", "retrieved", "tags", "constraints",
    "expected_turns", "expected_gap_s", "expected_generation_s"))
_AFFINITY_CONSTRAINT_KEYS = frozenset(("max_cost_usd", "max_latency_ms",
    "budget_remaining_usd", "residency_tags", "require_tools",
    "allowed_models", "allowed_pairs"))
_AFFINITY_ROLES = frozenset(("system", "developer", "user", "assistant", "tool", "function"))
_AFFINITY_OPTION_TYPES = {
    "session_ttl_s": float, "pending_ttl_s": float, "decision_ttl_s": float,
    "max_sessions": int, "max_pending": int, "max_decisions": int,
    "max_pairs": int, "max_attempts": int,
}
CAPABILITIES = ("allowed_pairs_v1",)
CAPABILITY_HEADER = "X-LLMRouter-Capabilities"
_REQUEST_ID = re.compile(r"[!-~]{1,256}", re.ASCII)
# A server instance authenticates one gateway trust domain via its bearer
# token. Never accept a tenant or scope from an untrusted request field.
_OUTCOME_SCOPE = "authenticated-gateway"
_OUTCOME_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
MAX_SAFE_INTEGER = (1 << 53) - 1
_USAGE_COUNTERS = ("input_tokens", "output_tokens", "cache_read_tokens",
                   "cache_write_tokens")
_OPTIONAL_COUNTERS = ("cache_miss_tokens", "cache_write_1h_tokens")
# Concurrent in-flight requests before shedding load with 503.
MAX_CONCURRENT_REQUESTS = 64
# Bound actual admitted sockets before the HTTP server starts worker threads.
MAX_CONNECTIONS = 256
DEFAULT_READ_TIMEOUT_S = 15.0




def _validate_unicode(value: Any, *, finite_numbers: bool = False) -> None:
    """Reject invalid Unicode and, for v2, nonfinite JSON numbers before mutation."""
    stack = [value]
    try:
        while stack:
            item = stack.pop()
            if isinstance(item, str):
                item.encode("utf-8")
            elif isinstance(item, dict):
                stack.extend(item.keys())
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
            elif finite_numbers and type(item) in (int, float):
                try:
                    finite = math.isfinite(item)
                except OverflowError:
                    finite = False
                if not finite:
                    raise ValueError("payload contains a nonfinite JSON number")
    except UnicodeEncodeError as exc:
        raise ValueError("payload contains invalid Unicode scalar values") from exc


def _check_json_depth(text: str) -> None:
    """Bound container nesting before allocating the decoded JSON tree."""
    depth = 0
    quoted = escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "{[":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError("payload JSON nesting exceeds limit")
        elif char in "}]":
            depth -= 1
    # Full JSON parsing still validates structure, escapes and value syntax.


def _strict_v2_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate raw keys, including differently escaped spellings."""
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("payload contains duplicate JSON object keys")
        obj[key] = value
    return obj


def _strict_v2_constant(_value: str) -> None:
    # json.loads otherwise accepts non-JSON NaN/Infinity numeric literals.
    raise ValueError("payload contains a nonfinite JSON number")


def _counter(value: Any, name: str) -> int:
    """Accept the same non-negative JSON integers as JavaScript Number."""
    if (type(value) not in (int, float) or not (0 <= value <= MAX_SAFE_INTEGER)
            or int(value) != value):
        raise ValueError(f"observed_usage.{name} must be a non-negative safe integer")
    return int(value)


def _parse_usage(raw: Any) -> Usage | None:
    if raw is None or raw == {}:
        return None
    if not isinstance(raw, dict):
        raise ValueError("observed_usage must be a JSON object")
    # Missing/null legacy counters have always meant zero. Never coerce strings,
    # booleans, negative or fractional counters into false cache observations.
    counters = {name: _counter(raw.get(name) if raw.get(name) is not None else 0, name)
                for name in _USAGE_COUNTERS}
    for name in _OPTIONAL_COUNTERS:
        if raw.get(name) is not None:
            counters[name] = _counter(raw[name], name)
    if counters.get("cache_write_1h_tokens", 0) > counters["cache_write_tokens"]:
        raise ValueError("observed_usage.cache_write_1h_tokens exceeds cache_write_tokens")
    return Usage(**counters, billable_counters_known=any(
        raw.get(name) is not None for name in _USAGE_COUNTERS))


def _parse_request_id(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if type(value) in (int, float) and -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER:
        if int(value) == value:
            value = str(int(value))
    if not isinstance(value, str) or not _REQUEST_ID.fullmatch(value):
        raise ValueError("request_id must be a visible ASCII string of at most 256 characters or a safe integer")
    return value


def _parse_request(payload: Mapping[str, Any], router: Router) -> tuple[RoutingRequest, Usage | None, str | None]:
    """Preflight every row before mutating affinity or writing trace events."""
    if not isinstance(payload, dict):
        raise ValueError("batch items must be JSON objects")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("payload needs a non-empty 'messages' array")
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("messages must contain JSON objects")
        if "role" in message and not isinstance(message["role"], str):
            raise ValueError("message.role must be a string when supplied")
        content = message.get("content", "")
        if not isinstance(content, (str, list)):
            raise ValueError("message.content must be a string or array")
        if isinstance(content, list) and any(not isinstance(block, (dict, str)) for block in content):
            raise ValueError("message content blocks must be objects or strings")
    for name in ("session_id", "agent_profile", "client_id", "workload"):
        if payload.get(name) is not None and not isinstance(payload[name], str):
            raise ValueError(f"{name} must be a string")
    for name in ("tools", "retrieved", "tags"):
        if payload.get(name) is not None and not isinstance(payload[name], list):
            raise ValueError(f"{name} must be an array")
    if any(not isinstance(tool, dict) for tool in (payload.get("tools") or [])):
        raise ValueError("tools must contain JSON objects")
    for name in ("retrieved", "tags"):
        if any(not isinstance(value, str) for value in (payload.get(name) or [])):
            raise ValueError(f"{name} must contain strings")
    for name in ("expected_turns", "expected_gap_s", "expected_generation_s"):
        _validate_number(payload.get(name), name)
    constraints = payload.get("constraints")
    if constraints is not None:
        if not isinstance(constraints, dict):
            raise ValueError("constraints must be a JSON object")
        for name in ("max_cost_usd", "max_latency_ms", "budget_remaining_usd"):
            _validate_number(constraints.get(name), f"constraints.{name}")
        for name in ("residency_tags", "allowed_models"):
            if constraints.get(name) is not None:
                if not isinstance(constraints[name], list) or any(
                    not isinstance(value, str) for value in constraints[name]
                ):
                    raise ValueError(f"constraints.{name} must be an array of strings")
        if constraints.get("require_tools") is not None and not isinstance(
                constraints["require_tools"], bool):
            raise ValueError("constraints.require_tools must be boolean")
    # Request construction validates canonical digest frames before any
    # batch row mutates. The operator config never comes from payload fields.
    req = RoutingRequest.from_payload(payload, identity=router.identity)
    router.engine.validate_allowed_pairs(req)
    return (req, _parse_usage(payload.get("observed_usage")),
            _parse_request_id(payload.get("request_id")))


def _validate_number(value: Any, name: str) -> None:
    if value is not None and (
        type(value) not in (int, float) or not (0 <= value <= MAX_SAFE_INTEGER)
    ):
        raise ValueError(f"{name} must be a non-negative finite number")


def _validate_affinity_mode(host: str, token: str | None, identity: IdentityConfig,
                            state_configured: bool, stateless_outcomes: bool) -> None:
    if host not in AFFINITY_LOOPBACK_HOSTS:
        raise ValueError("authoritative affinity v2 requires literal loopback host")
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,512}", token):
        raise ValueError("authoritative affinity v2 requires a bearer token")
    if identity.scheme != CANONICAL_V2:
        raise ValueError("authoritative affinity v2 requires canonical-v2 operator identity")
    if state_configured or stateless_outcomes:
        raise ValueError("authoritative affinity v2 forbids --state and --outcomes-v2")


def _parse_affinity_request(payload: Mapping[str, Any], router: Router) -> tuple[RoutingRequest, str, str]:
    # The trusted gateway must translate supported content to this narrow
    # shape. Do not silently discard an unknown cache-affecting field.
    if not set(payload) <= _AFFINITY_REQUEST_KEYS:
        raise ValueError("invalid affinity plan")
    rid, ref = payload.get("request_id"), payload.get("session_ref")
    if (not isinstance(rid, str) or not _OUTCOME_ID.fullmatch(rid)
            or not isinstance(ref, str) or not _AFFINITY_SESSION_REF.fullmatch(ref)):
        raise ValueError("invalid affinity plan")
    constraints = payload.get("constraints")
    if (not isinstance(constraints, dict)
            or not set(constraints) <= _AFFINITY_CONSTRAINT_KEYS
            or "allowed_pairs" not in constraints):
        raise ValueError("invalid affinity plan")
    messages = payload.get("messages")
    if not isinstance(messages, list) or any(
        not isinstance(message, dict) or set(message) != {"role", "content"}
        or not isinstance(message["role"], str) or message["role"] not in _AFFINITY_ROLES
        for message in messages
    ):
        raise ValueError("invalid affinity plan")
    request, _, _ = _parse_request(payload, router)
    if request.constraints.allowed_pairs is None:
        raise ValueError("invalid affinity plan")
    return request, rid, ref


def add_affinity_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--authoritative-affinity-v2", action="store_true",
        help="private literal-loopback, final-delivery-only affinity (requires canonical-v2 and token; no state)")
    for name, kind in _AFFINITY_OPTION_TYPES.items():
        parser.add_argument("--affinity-" + name.replace("_", "-"), type=kind,
                            default=None, help="authoritative affinity v2 coordinator bound")


class _Handler(BaseHTTPRequestHandler):
    server: "_Sidecar"

    # ---- plumbing --------------------------------------------------------- #
    def setup(self) -> None:
        super().setup()
        # A socket timeout alone is per read; a slow client can keep it alive
        # by dripping bytes. One bounded watchdog per admitted connection
        # enforces an absolute header+body deadline as well.
        self._read_lock = threading.Lock()
        self._read_done = False
        self._read_expired = False
        self._read_deadline = time.monotonic() + self.server.read_timeout_s
        self._read_timer = threading.Timer(
            self.server.read_timeout_s, self._expire_read)
        self._read_timer.daemon = True
        self._read_timer.start()

    def _expire_read(self) -> None:
        with self._read_lock:
            if self._read_done:
                return
            self._read_expired = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _end_read(self) -> bool:
        with self._read_lock:
            # A delayed timer thread cannot accidentally admit an already
            # expired payload. Do not apply state after the total deadline.
            if not self._read_done and time.monotonic() >= self._read_deadline:
                self._read_expired = True
            self._read_done = True
            self._read_timer.cancel()
            allowed = not self._read_expired
        # Join outside the lock so an in-flight expiration callback finishes.
        # A canceled timer cannot outlive the connection admission permit.
        self._read_timer.join()
        return allowed

    def finish(self) -> None:
        self._end_read()
        super().finish()

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
        if self.server.verbose:
            super().log_message(fmt, *args)

    def _send(self, status: int, obj: Mapping[str, Any], *,
              content_type: str = "application/json",
              include_capabilities: bool = False,
              request_id: str | None = None) -> None:
        # http.server.send_header does not reject response splitting. Keep
        # header names fixed and enforce the request-ID contract at the wire
        # boundary as well as at input preflight. Never silently rewrite an
        # opaque identifier: an unexpected unsafe value is an internal error.
        header_request_id = None
        if request_id is not None:
            if not isinstance(request_id, str):
                return self._send(500, {"error": "invalid response header"})
            header_request_id = request_id.replace("\r", "").replace("\n", "")
            if header_request_id != request_id or not _REQUEST_ID.fullmatch(header_request_id):
                return self._send(500, {"error": "invalid response header"})
        body = (json.dumps(obj).encode("utf-8")
                if content_type == "application/json" else str(obj).encode("utf-8"))
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(body)))
        if include_capabilities:
            self.send_header(CAPABILITY_HEADER, ",".join(self.server.capabilities))
        if header_request_id is not None:
            self.send_header("X-Request-Id", header_request_id)
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        token = self.server.token
        if not token:
            return True
        got = self.headers.get("authorization", "")
        # Constant-time comparison: a plain `==` leaks the token one
        # byte-timing at a time — the same authz class LiteLLM was burned on.
        return hmac.compare_digest(got.encode(), f"Bearer {token}".encode())

    # ---- routes ----------------------------------------------------------- #
    def do_GET(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler API
        if not self._end_read():
            return
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        if self.path.split("?", 1)[0] == "/healthz":
            return self._send(200, {
                "ok": True,
                "engine": "llmrouter",
                "version": __version__,
                "models": len(self.server.router.prices),
                "backends": len(self.server.router.backends),
                "capabilities": list(self.server.capabilities),
            })
        # The private coordinator does not share the router's legacy counters,
        # session store or cost metrics. Do not display their misleading zeros.
        if self.server.affinity_coordinator is not None:
            return self._send(404, {"error": "not found"})
        if self.path.split("?", 1)[0] == "/stats":
            return self._send(200, self.server.router.stats())
        if self.path.split("?", 1)[0] == "/metrics":
            # Prometheus scrape endpoint: the same stats() snapshot in text
            # exposition format, so Grafana/anything can poll it.
            return self._send(200, metrics_text(self.server.router.stats()),
                              content_type="text/plain; version=0.0.4")
        if self.path.split("?", 1)[0] == "/ui":
            # Live dashboard: server-rendered from stats(), meta-refresh 5s,
            # zero JS. Same bearer gate as every other route.
            return self._send(
                200,
                render_live_html(self.server.router.stats(), __version__),
                content_type="text/html; charset=utf-8")
        return self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler API
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        path = self.path.split("?", 1)[0]
        if self.server.affinity_coordinator is not None:
            allowed = path in AFFINITY_PATHS
        else:
            allowed = path == "/decide" or (
                self.server.outcome_ledger is not None and path in STRICT_V2_PATHS)
        if not allowed:
            return self._send(404, {"error": "not found"})
        if not self.server.slots.acquire(blocking=False):
            return self._send(503, {"error": "sidecar saturated; retry shortly"})
        try:
            return self._decide(path)
        finally:
            self.server.slots.release()

    def _decide(self, path: str) -> None:
        # Python's stdlib server does not decode chunked request bodies.
        # Reject ambiguous/missing lengths without reading an unbounded body.
        lengths = self.headers.get_all("content-length", [])
        if (self.headers.get("transfer-encoding") is not None or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,20}", lengths[0].strip())):
            return self._send(400, {"error": "body requires a single valid content-length"})
        length = int(lengths[0])
        if length <= 0 or length > MAX_BODY_BYTES:
            return self._send(400, {"error": "body must be 10MB or less"})
        try:
            raw = self.rfile.read(length)
        except (TimeoutError, OSError):
            # Timed-out/disconnected clients cannot cause a partial decision.
            self.close_connection = True
            return
        if not self._end_read():
            return
        if len(raw) != length:
            return self._send(400, {"error": "incomplete request body"})
        strict_v2 = (path in STRICT_V2_PATHS or path in AFFINITY_PATHS or
                     (path == "/decide" and self.server.router.identity.scheme == CANONICAL_V2))
        try:
            text = raw.decode("utf-8-sig")
            # A shared resource bound must not depend on a runtime's JSON
            # decoder recursion behavior (which can change between versions).
            _check_json_depth(text)
            if strict_v2:
                payload = json.loads(text, object_pairs_hook=_strict_v2_object,
                                     parse_constant=_strict_v2_constant)
            else:
                # Compatibility: retain the legacy duplicate-key and numeric
                # parsing rules, subject to the common HTTP depth limit.
                payload = json.loads(text)
            _validate_unicode(payload, finite_numbers=strict_v2)
            if not isinstance(payload, dict):
                if strict_v2:
                    raise ValueError("body must be a JSON object")
                return self._send(400, {"error": "body must be a JSON object"})
        except (ValueError, json.JSONDecodeError, RecursionError) as exc:
            if strict_v2:
                # Do not reflect parser fragments, identifiers, or prompt
                # material in clients' errors/logs.
                return self._send(400, {"error": "invalid JSON or request body"})
            return self._send(400, {"error": f"invalid JSON: {exc}"})

        if self.server.affinity_coordinator is not None:
            if path == "/decide/v2/affinity":
                return self._decide_affinity(payload)
            if path == "/feedback/v2/affinity":
                return self._feedback_affinity(payload)
            if path == "/feedback/v2/affinity/final":
                return self._final_affinity(payload)
            return self._send(404, {"error": "not found"})

        if path == "/decide/v2":
            return self._decide_v2(payload)
        if path == "/feedback/v2":
            return self._feedback_v2(payload)
        if path == "/feedback/v2/final":
            return self._feedback_final_v2(payload)
        if path != "/decide":
            return self._send(404, {"error": "not found"})

        # Batch form: {"requests": [RoutingRequest, ...]} -> {"decisions":
        # [Decision, ...]}. One round-trip for gateways scoring a fan-out
        # (retry probes, A/B shards, the eval harness). Single-request form
        # is unchanged, so existing gateway clients keep working.
        if "requests" in payload:
            return self._decide_batch(payload)

        return self._decide_one(payload)

    def _decide_affinity(self, payload: Mapping[str, Any]) -> None:
        coordinator = self.server.affinity_coordinator
        assert coordinator is not None
        router = self.server.router
        try:
            req, rid, ref = _parse_affinity_request(payload, router)
        except (ValueError, TypeError, KeyError, AttributeError):
            return self._send(400, {"error": "invalid_plan"})
        if not req.constraints.allowed_pairs:
            return self._send(422, {"error": "unroutable"})
        decision: Decision | None = None

        def select(ctx: AffinityPlanningContext) -> AffinityPlan:
            nonlocal decision
            # The HMAC ref and coordinator's private sid never enter any
            # resolver registry, response or trace. Only score a detached copy.
            scoped_req = replace(req, session_id=ctx.session_key[4:])
            decision = router.engine.decide_detached(scoped_req, ctx.session)
            return AffinityPlan(
                RoutePair(decision.model_id, decision.backend_id),
                [RoutePair(c.model_id, c.backend_id) for c in decision.candidates],
                decision.workload, decision.workload_source,
                decision.workload_confidence, router.engine.estimate_prefix_tokens(scoped_req),
            )

        try:
            with self.server.lock:
                issued = coordinator.issue(
                    _OUTCOME_SCOPE, session_ref=ref, request_id=rid,
                    prompt_fingerprint=req.prompt_fingerprint(),
                    invalidators_hash=req.invalidators_fingerprint(), select=select,
                )
                assert decision is not None
                result = decision.to_payload()
                # Do not reveal the coordinator's re-HMACed session key.
                result.pop("sticky_key", None)
                result.pop("session_key", None)
                result.update(request_id=rid, decision_id=issued.decision.decision_id,
                              reused_session=issued.reused_session, session_learning=True,
                              learning_applied=False)
                trace = router._trace
                if trace is not None:
                    trace.write("outcome_plan", {
                        "mode": "authoritative_affinity_v2", "request_id": rid,
                        "decision_id": issued.decision.decision_id,
                        "planned": issued.decision.planned.to_payload(),
                        "authorized_pair_count": len(issued.decision.authorized_pairs),
                        "reused_session": issued.reused_session,
                        "session_learning": True, "learning_applied": False,
                    })
        except OutcomeLedgerError as exc:
            return self._send(exc.status, {"error": exc.code})
        except (RuntimeError, ValueError):
            return self._send(422, {"error": "unroutable"})
        except Exception:
            return self._send(500, {"error": "affinity_error"})
        return self._send(200, result, include_capabilities=True, request_id=rid)

    def _feedback_affinity(self, payload: Mapping[str, Any]) -> None:
        coordinator = self.server.affinity_coordinator
        assert coordinator is not None
        try:
            with self.server.lock:
                receipt = coordinator.record(_OUTCOME_SCOPE, payload)
                trace = self.server.router._trace
                if trace is not None and receipt.should_forward:
                    trace.write("outcome", {
                        **receipt.event.to_payload(), "mode": "authoritative_affinity_v2",
                        "planned": receipt.decision.planned.to_payload(),
                        "learning_applied": False,
                    })
        except OutcomeLedgerError as exc:
            return self._send(exc.status, {"error": exc.code})
        except Exception:
            return self._send(500, {"error": "affinity_error"})
        return self._send(200, {**receipt.to_payload(), "learning_applied": False},
                          include_capabilities=True)

    def _final_affinity(self, payload: Mapping[str, Any]) -> None:
        coordinator = self.server.affinity_coordinator
        assert coordinator is not None
        try:
            with self.server.lock:
                final = coordinator.finalize(_OUTCOME_SCOPE, payload)
                receipt, result = final.receipt, final.to_payload()
                trace = self.server.router._trace
                if trace is not None and receipt.should_forward:
                    fields = {
                        **receipt.final.to_payload(), **result,
                        "mode": "authoritative_affinity_v2",
                        "planned": receipt.decision.planned.to_payload(),
                    }
                    if receipt.served_attempt is not None:
                        fields["actual"] = receipt.served_attempt.actual.to_payload()
                        fields["served_attempt_event_id"] = receipt.served_attempt.event_id
                    # Usage belongs only to the accepted attempt trace row.
                    trace.write("outcome_final", fields)
        except OutcomeLedgerError as exc:
            return self._send(exc.status, {"error": exc.code})
        except Exception:
            return self._send(500, {"error": "affinity_error"})
        return self._send(200, result,
                          include_capabilities=True)

    def _decide_v2(self, payload: Mapping[str, Any]) -> None:
        ledger = self.server.outcome_ledger
        assert ledger is not None
        # A v2 plan is not an execution or v1 usage update. Keep it single,
        # explicitly allowlisted, authenticated and session-stateless.
        if any(key in payload for key in ("requests", "observed_usage", "scope")):
            return self._send(400, {"error": "invalid_plan"})
        rid = payload.get("request_id")
        if not isinstance(rid, str) or not _OUTCOME_ID.fullmatch(rid):
            return self._send(400, {"error": "invalid_plan"})
        try:
            req, _, _ = _parse_request(payload, self.server.router)
            if req.constraints.allowed_pairs is None:
                return self._send(400, {"error": "invalid_plan"})
        except (ValueError, KeyError, TypeError, AttributeError):
            return self._send(400, {"error": "invalid_plan"})
        try:
            with self.server.lock:
                router = self.server.router
                # Do not read/pin session affinity or persist a planned route.
                # Outcome reports alone do not identify the final served result.
                decision = router.engine.decide(req, session=None, stateless=True)
                planned = RoutePair(decision.model_id, decision.backend_id)
                issued = ledger.issue(
                    _OUTCOME_SCOPE, request_id=rid, planned=planned,
                    authorized_pairs=[
                        RoutePair(c.model_id, c.backend_id) for c in decision.candidates
                    ],
                )
                if router._trace is not None:
                    router._trace.write("outcome_plan", {
                        "request_id": rid, "decision_id": issued.decision_id,
                        "planned": planned.to_payload(),
                        "authorized_pair_count": len(issued.authorized_pairs),
                        "session_learning": False,
                    })
        except OutcomeLedgerError as exc:
            return self._send(exc.status, {"error": exc.code})
        except RuntimeError:
            return self._send(422, {"error": "unroutable"})
        return self._send(200, {
            **decision.to_payload(), "request_id": rid,
            "decision_id": issued.decision_id, "session_learning": False,
        }, include_capabilities=True, request_id=rid)

    def _feedback_v2(self, payload: Mapping[str, Any]) -> None:
        ledger = self.server.outcome_ledger
        assert ledger is not None
        try:
            # Protect trace serialization from interleaving with legacy
            # decisions; ledger acceptance itself is atomic under its lock.
            with self.server.lock:
                receipt = ledger.record(_OUTCOME_SCOPE, payload)
                trace = self.server.router._trace
                if trace is not None and receipt.should_forward:
                    trace.write("outcome", {
                        **receipt.event.to_payload(),
                        "planned": receipt.decision.planned.to_payload(),
                        "learning_applied": False,
                    })
        except OutcomeLedgerError as exc:
            return self._send(exc.status, {"error": exc.code})
        # Never imply durable or final-served learning from a single attempt.
        return self._send(200, {**receipt.to_payload(), "learning_applied": False},
                          include_capabilities=True)

    def _feedback_final_v2(self, payload: Mapping[str, Any]) -> None:
        ledger = self.server.outcome_ledger
        assert ledger is not None
        try:
            with self.server.lock:
                receipt = ledger.finalize(_OUTCOME_SCOPE, payload)
                trace = self.server.router._trace
                if trace is not None and receipt.should_forward:
                    fields = {
                        **receipt.final.to_payload(),
                        "planned": receipt.decision.planned.to_payload(),
                        "learning_applied": False,
                    }
                    if receipt.served_attempt is not None:
                        # Refer to the already recorded actual attempt; never
                        # count its normalized usage/cost a second time.
                        fields["actual"] = receipt.served_attempt.actual.to_payload()
                        fields["served_attempt_event_id"] = receipt.served_attempt.event_id
                    trace.write("outcome_final", fields)
        except OutcomeLedgerError as exc:
            return self._send(exc.status, {"error": exc.code})
        except Exception:
            return self._send(500, {"error": "outcome_error"})
        # Final-served authority is recorded, but stateless v2 does not have a
        # bound session generation. No pin, affinity, cost or health update.
        return self._send(200, {**receipt.to_payload(), "learning_applied": False},
                          include_capabilities=True)

    def _apply(self, req: RoutingRequest, usage: Usage | None,
               request_id: str | None) -> Mapping[str, Any]:
        # A decision is a plan, not proof of execution. Legacy feedback is
        # for the previous pinned turn. Unknown sessions are unpriced coverage
        # only. Learn exactly once BEFORE computing the next decision.
        router = self.server.router
        if usage is not None:
            router.note_usage(req, usage)
        trace = router._trace
        try:
            if trace is not None and request_id is not None:
                trace.annotate(request_id=request_id)
            decision = router.decide(req)
        finally:
            # Annotation is scoped to this decision only, never future usage
            # or another request if no decision was emitted. The historical
            # sink may not implement this (custom sinks still work).
            if trace is not None:
                clear = getattr(trace, "clear_annotation", None)
                if clear is not None:
                    clear()
        router.note_decision(req, decision)
        return decision.to_payload()

    def _decide_one(self, payload: Mapping[str, Any]) -> None:
        try:
            req, usage, request_id = _parse_request(payload, self.server.router)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            return self._send(400, {"error": ("invalid request"
                if self.server.router.identity.scheme == CANONICAL_V2 else str(exc))})
        try:
            with self.server.lock:
                decision = self._apply(req, usage, request_id)
        except RuntimeError as exc:  # every candidate filtered out
            return self._send(422, {"error": ("unroutable"
                if self.server.router.identity.scheme == CANONICAL_V2 else str(exc))})
        return self._send(200, decision, include_capabilities=True, request_id=request_id)

    def _decide_batch(self, payload: Mapping[str, Any]) -> None:
        requests = payload.get("requests")
        if not isinstance(requests, list) or not requests:
            return self._send(400, {"error": '"requests" must be a non-empty array'})
        if len(requests) > MAX_BATCH:
            return self._send(400, {"error": f"batch is limited to {MAX_BATCH} requests"})
        try:
            prepared = [_parse_request(item, self.server.router) for item in requests]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            return self._send(400, {"error": ("invalid request"
                if self.server.router.identity.scheme == CANONICAL_V2 else str(exc))})
        try:
            with self.server.lock:
                decisions = [self._apply(*row) for row in prepared]
        except RuntimeError as exc:
            # No partial response; accepted prefix operations may already
            # have updated state. A batch is not a transaction.
            return self._send(422, {"error": ("unroutable"
                if self.server.router.identity.scheme == CANONICAL_V2 else str(exc))})
        return self._send(200, {"decisions": decisions},
                          include_capabilities=True)


class _Sidecar(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        # HTTPServer.server_bind performs synchronous reverse DNS via
        # socket.getfqdn() before listen(), even for a numeric loopback bind.
        # The sidecar needs only the actual bound address; an unavailable DNS
        # resolver must not prevent a private local listener from starting.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def __init__(self, router: Router, host: str, port: int,
                 token: str | None, verbose: bool,
                 max_concurrent: int = MAX_CONCURRENT_REQUESTS,
                 outcome_ledger: OutcomeLedger | None = None,
                 max_connections: int = MAX_CONNECTIONS,
                 read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
                 affinity_coordinator: AffinityOutcomeCoordinator | None = None) -> None:
        if host == "::1":
            self.address_family = socket.AF_INET6
        super().__init__((host, port), _Handler)
        self.router = router
        self.read_timeout_s = read_timeout_s
        self.connection_slots = threading.BoundedSemaphore(max_connections)
        self.token = token
        self.verbose = verbose
        self.outcome_ledger = outcome_ledger
        self.affinity_coordinator = affinity_coordinator
        self.capabilities = (CAPABILITIES
            + (("authoritative_affinity_v2",) if affinity_coordinator is not None else ())
            + (("outcomes_v2", "outcomes_final_v2") if outcome_ledger is not None else ())
            + (("canonical_identity_v2",) if router.identity.scheme == CANONICAL_V2 else ()))
        # SessionStore and BackendHealth are plain dicts — one lock keeps the
        # decide+learn critical section honest under ThreadingHTTPServer.
        self.lock = threading.Lock()
        # Separate decision concurrency from admitted socket/worker count.
        # The former answers 503; excess connections are closed before a
        # request is parsed, just like Node's maxConnections behavior.
        self.slots = threading.BoundedSemaphore(max_concurrent)

    def process_request(self, request: socket.socket, client_address) -> None:
        if not self.connection_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.settimeout(self.read_timeout_s)
            super().process_request(request, client_address)
        except BaseException:
            self.connection_slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connection_slots.release()

    def handle_error(self, request, client_address) -> None:
        # Socket aborts and deadlines are expected under load, not reasons to
        # echo a traceback containing request-derived values.
        error = sys.exc_info()[1]
        if self.verbose and not isinstance(error, (ConnectionError, TimeoutError)):
            print(f"sidecar handler failed ({type(error).__name__})", file=sys.stderr)


def build_router(quality_model_path: str | None = None,
                 state_path: str | None = None,
                 trace_path: str | None = None,
                 trace_max_bytes: int = DEFAULT_MAX_BYTES,
                 trace_max_files: int = DEFAULT_MAX_FILES,
                 trace_sample_rate: int = 1,
                 trace_redact: bool = False,
                 fleet_config_path: str | None = None,
                 identity: IdentityConfig = DEFAULT_IDENTITY) -> Router:
    """Build an optional operator fleet, otherwise the bundled decision defaults."""
    quality_model = (QualityModel.load(quality_model_path)
                     if quality_model_path else None)
    state_store = None
    if state_path:
        from .store import FileStateStore
        # autosave every decision: sidecar traffic is low-rate and durable
        # affinity is the entire point of running one.
        state_store = FileStateStore(state_path, autosave_every=1)
    trace = None
    if trace_path:
        trace = TraceSink(trace_path, max_bytes=trace_max_bytes,
                          max_files=trace_max_files,
                          sample_rate=trace_sample_rate, redact=trace_redact)
    if fleet_config_path is not None:
        from .fleet_config import load_fleet
        prices, backends = load_fleet(fleet_config_path)
        return Router(prices=prices, backends=backends,
                      quality_model=quality_model, state_store=state_store,
                      trace=trace, identity=identity)
    return Router.pure(quality_model=quality_model, state_store=state_store,
                       trace=trace, identity=identity)


#: Interfaces that are safe without a token (local-only). Bifrost's
#: CVE-2026-90898 and LiteLLM's `sk-1234` installs were both "management API
#: with no auth on a non-loopback interface" — refuse that combination.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def create_server(router: Router, host: str = "127.0.0.1", port: int = 8787,
                  token: str | None = None, verbose: bool = False,
                  max_concurrent: int = MAX_CONCURRENT_REQUESTS,
                  outcome_ledger: OutcomeLedger | None = None,
                  max_connections: int = MAX_CONNECTIONS,
                  read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
                  affinity_options: Mapping[str, Any] | None = None) -> _Sidecar:
    if type(max_connections) is not int or not 1 <= max_connections <= 65536:
        raise ValueError("max_connections must be an integer between 1 and 65536")
    if (type(read_timeout_s) not in (int, float) or not .05 <= read_timeout_s <= 3600
            or not math.isfinite(read_timeout_s)):
        raise ValueError("read_timeout_s must be a number between 0.05 and 3600")
    affinity_coordinator = None
    if affinity_options is not None:
        _validate_affinity_mode(host, token, router.identity, router._state_store is not None,
                                outcome_ledger is not None)
        if len(router.sessions) or router._decisions or router._last_decision is not None:
            raise ValueError("authoritative affinity v2 requires a fresh decision engine")
        # Construct and own a single coordinator. Never share it with legacy
        # v1 or the stateless v2 ledger and never accept a client scope.
        affinity_coordinator = AffinityOutcomeCoordinator(_OUTCOME_SCOPE, **affinity_options)
    if outcome_ledger is not None and not token:
        raise ValueError("outcomes v2 requires an authenticated gateway token")
    if host not in LOOPBACK_HOSTS and not token:
        raise ValueError(
            f"refusing to bind {host!r} without --token: an unauthenticated "
            "decide-sidecar on a non-loopback interface is an open routing "
            "API (the Bifrost CVE-2026-90898 class). Bind 127.0.0.1 or pass "
            "a token."
        )
    return _Sidecar(router, host, port, token, verbose, max_concurrent, outcome_ledger,
                    max_connections, read_timeout_s, affinity_coordinator)


def cmd_serve(args: argparse.Namespace) -> int:
    identity = IdentityConfig(getattr(args, "identity_scheme", "legacy-v1"),
                              getattr(args, "identity_namespace", None))
    affinity_enabled = getattr(args, "authoritative_affinity_v2", False)
    affinity_options = {name: value for name in _AFFINITY_OPTION_TYPES
        if (value := getattr(args, "affinity_" + name, None)) is not None}
    if affinity_enabled:
        # Fail before opening or loading any legacy state/trace file.
        _validate_affinity_mode(args.host, args.token, identity, args.state is not None,
                                getattr(args, "outcomes_v2", False))
    elif affinity_options:
        raise ValueError("affinity bounds require --authoritative-affinity-v2")
    router = build_router(
        args.quality_model, args.state, args.trace,
        trace_max_bytes=int(args.trace_max_mb * 1024 * 1024),
        trace_max_files=args.trace_files,
        trace_sample_rate=args.trace_sample,
        trace_redact=args.trace_redact,
        fleet_config_path=getattr(args, "fleet_config", None),
        identity=identity,
    )
    outcome_ledger = (OutcomeLedger(
        ttl_s=args.outcomes_ttl_s, max_decisions=args.outcomes_max_decisions,
        max_pairs=args.outcomes_max_pairs, max_attempts=args.outcomes_max_attempts,
    ) if getattr(args, "outcomes_v2", False) else None)
    httpd = create_server(router, args.host, args.port, args.token, args.verbose,
                          outcome_ledger=outcome_ledger,
                          max_connections=getattr(args, "max_connections", MAX_CONNECTIONS),
                          read_timeout_s=getattr(args, "read_timeout_s", DEFAULT_READ_TIMEOUT_S),
                          affinity_options=affinity_options if affinity_enabled else None)
    host_display = "[::1]" if args.host == "::1" else args.host
    where = f"http://{host_display}:{args.port}"
    routes = ("(POST /decide/v2/affinity, /feedback/v2/affinity, "
              "/feedback/v2/affinity/final; GET /healthz; process-local)"
              if affinity_enabled else
              f"(POST {where}/decide, GET {where}/stats, GET {where}/metrics, "
              f"GET {where}/ui, GET {where}/healthz)")
    print(f"llmrouter decide-sidecar on {where}  " + routes
          + ("  [auth: bearer token required]" if args.token else "")
          + (f"  [trace: {args.trace}]" if args.trace else "")
          + ("  [outcomes v2: /decide/v2, /feedback/v2, /feedback/v2/final; stateless]" if outcome_ledger else ""),
          flush=True)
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
    parser.add_argument("--fleet-config", default=None, metavar="FILE",
                        help="explicit operator fleet JSON (no bundled defaults)")
    parser.add_argument("--identity-scheme", choices=("legacy-v1", "canonical-v2"),
                        default="legacy-v1")
    parser.add_argument("--identity-namespace", default=None,
                        help="trusted operator namespace for canonical-v2")
    parser.add_argument("--state", default=None)
    parser.add_argument("--trace", default=None,
                        help="append every decision/usage/feedback event to "
                             "this JSONL flight-recorder file")
    parser.add_argument("--trace-max-mb", type=float, default=32.0,
                        dest="trace_max_mb",
                        help="rotate the trace past this many MB (default 32)")
    parser.add_argument("--trace-files", type=int, default=10,
                        dest="trace_files",
                        help="gzipped history segments to keep (default 10)")
    parser.add_argument("--trace-sample", type=int, default=1,
                        dest="trace_sample",
                        help="trace every Nth decision when N > 1")
    parser.add_argument("--trace-redact", action="store_true",
                        dest="trace_redact",
                        help="replace prompt text with a sha256 prefix")
    parser.add_argument("--max-connections", type=int, default=MAX_CONNECTIONS)
    parser.add_argument("--read-timeout-s", type=float, default=DEFAULT_READ_TIMEOUT_S)
    parser.add_argument("--outcomes-v2", action="store_true",
                        help="enable authenticated stateless decision/attempt feedback v2")
    parser.add_argument("--outcomes-ttl-s", type=float, default=3600)
    parser.add_argument("--outcomes-max-decisions", type=int, default=1024)
    parser.add_argument("--outcomes-max-pairs", type=int, default=64)
    parser.add_argument("--outcomes-max-attempts", type=int, default=16)
    add_affinity_arguments(parser)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    return cmd_serve(args)


__all__ = ["build_router", "create_server", "cmd_serve", "MAX_BODY_BYTES",
           "MAX_BATCH", "MAX_CONCURRENT_REQUESTS", "MAX_CONNECTIONS",
           "DEFAULT_READ_TIMEOUT_S", "LOOPBACK_HOSTS"]
