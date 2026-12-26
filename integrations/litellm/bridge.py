"""Opt-in LiteLLM SDK RoutingPlugin adapter; no gateway or credential ownership.

See README.md for the trust boundary and supported API. Only the authenticated
application creates AuthorizationScope, never an unfiltered client request.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from importlib.metadata import version
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

import httpx

MAX_REQUEST_BYTES = 1024 * 1024
MAX_DECISION_BYTES = 256 * 1024
MAX_MESSAGES = 1024
MAX_ID_CHARS = 256
SUPPORTED_LITELLM_VERSION = "1.115.1"
Pair = tuple[str, str]  # (llmrouter model_id, backend_id)
OUTCOME_CAPABILITIES = frozenset(("allowed_pairs_v1", "outcomes_v2", "outcomes_final_v2"))
AFFINITY_CAPABILITIES = frozenset(("allowed_pairs_v1", "canonical_identity_v2", "authoritative_affinity_v2"))
_AFFINITY_PLAN_PATH = "/decide/v2/affinity"
_AFFINITY_ATTEMPT_PATH = "/feedback/v2/affinity"
_AFFINITY_FINAL_PATH = "/feedback/v2/affinity/final"
_AFFINITY_RECORD_STATUSES = frozenset(("bootstrapped", "recorded"))
_AFFINITY_FINAL_STATUSES = _AFFINITY_RECORD_STATUSES | frozenset((
    "replayed", "stale_generation", "not_succeeded", "ambiguous_winner",
    "session_changed", "expired_session", "route_mismatch",
))
_AFFINITY_LEARNING_STATUSES = frozenset((
    "applied", "missing_usage", "missing_cache_misses", "no_cache_observation",
))
_STATELESS_CAPS = OUTCOME_CAPABILITIES - {"allowed_pairs_v1"}
_OUTCOME_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
_MAX_SAFE_INTEGER = (1 << 53) - 1


@dataclass(frozen=True)
class _Plan:
    pair: Pair
    decision_id: str
    reused_session: bool = False


def _json_body(payload: Mapping[str, Any]) -> bytes:
    try:
        body = json.dumps(payload, allow_nan=False, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise RoutingDenied("invalid routing payload") from None
    if len(body) > MAX_REQUEST_BYTES:
        raise RoutingDenied("routing payload exceeds size limit")
    return body


class RoutingDenied(RuntimeError):
    """No authorized mapping/route; do not fall back to an unfiltered group."""


class RoutingUnavailable(RuntimeError):
    """Sidecar failed; fail closed, without response bodies or credentials."""


def _identifier(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= MAX_ID_CHARS
            and all(33 <= ord(c) <= 126 for c in value)
            and "*" not in value)


def _provider_endpoint(value: object) -> bool:
    """Explicit canonical operator endpoint; no request destination override."""
    if (not isinstance(value, str) or not value
            or any(c.isspace() or ord(c) < 32 for c in value)
            or "?" in value or "#" in value):
        return False
    try:
        url = urlsplit(value)
        return (url.scheme in ("http", "https") and bool(url.hostname)
                and url.username is None and url.password is None
                and url.port != 0
                and (url.scheme == "https" or url.hostname in ("127.0.0.1", "::1")))
    except ValueError:
        return False


def _safe_sdk_session(session: object) -> bool:
    # Dedicated host owns this documented LiteLLM process-global session;
    # the bridge must never replace it in a running/shared SDK.
    return (isinstance(session, httpx.AsyncClient) and not session.is_closed
            and session.follow_redirects is False and session.trust_env is False)


def _number(value: object, *, positive: bool = False) -> bool:
    return (type(value) in (int, float) and 0 <= value <= 1e12
            and (not positive or value > 0) and math.isfinite(value))


@dataclass(frozen=True)
class Route:
    model_id: str
    backend_id: str
    deployment_model: str

    def __post_init__(self) -> None:
        if not all(_identifier(x) for x in (self.model_id, self.backend_id,
                                            self.deployment_model)):
            raise ValueError("route identifiers must be explicit nonempty names")
        provider, sep, model = self.deployment_model.partition("/")
        if not sep or not provider or not model or provider != provider.lower():
            raise ValueError("route must use an explicit provider/model name")

    @property
    def pair(self) -> Pair:
        return (self.model_id, self.backend_id)


@dataclass(frozen=True)
class AuthorizationScope:
    """Created by the gateway after authentication and eligibility checks.

    Model/backend pairs are explicit and authoritative. Estimated routing
    cost/latency hints are optional, not spend reservations or untrusted
    request parameters. Authenticate and reserve spend outside this adapter.
    The host must authorize session ownership before supplying a session ID.
    """
    tenant_id: str = field(repr=False)
    allowed_pairs: frozenset[Pair]
    session_id: str | None = field(default=None, repr=False)
    max_cost_usd: float | None = None
    budget_remaining_usd: float | None = None
    max_latency_ms: float | None = None
    residency_tags: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not _identifier(self.tenant_id):
            raise ValueError("trusted tenant ID is required")
        if self.session_id is not None and not _identifier(self.session_id):
            raise ValueError("invalid trusted session ID")
        if type(self.allowed_pairs) is not frozenset or not self.allowed_pairs:
            raise ValueError("non-empty immutable eligible pair allowlist required")
        if any(type(p) is not tuple or len(p) != 2 or
               not all(_identifier(x) for x in p) for p in self.allowed_pairs):
            raise ValueError("invalid eligible pair")
        for bound in (self.max_cost_usd, self.budget_remaining_usd,
                      self.max_latency_ms):
            if bound is not None and not _number(bound):
                raise ValueError("invalid non-negative routing constraint")
        if type(self.residency_tags) is not frozenset or not all(
            _identifier(x) for x in self.residency_tags
        ):
            raise ValueError("residency tags must be an immutable set")


@dataclass(frozen=True)
class SidecarClient:
    endpoint: str
    token: str | None = field(default=None, repr=False)
    deadline_s: float = 0.75
    # Injected only by trusted host code (e.g. httpx.MockTransport in tests).
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)
    _exact_pairs_verified: bool = field(default=False, init=False, repr=False)
    _outcomes_verified: bool = field(default=False, init=False, repr=False)
    _affinity_verified: bool = field(default=False, init=False, repr=False)

    @property
    def _uses_outcomes(self) -> bool:
        return self._outcomes_verified or self._affinity_verified

    def __post_init__(self) -> None:
        try:
            url = urlsplit(self.endpoint)
            port = url.port  # validate malformed port
            host = url.hostname
        except (TypeError, ValueError, AttributeError):
            raise ValueError("invalid sidecar endpoint") from None
        if (url.scheme not in ("http", "https") or not host
                or url.username is not None or url.password is not None
                or "?" in self.endpoint or "#" in self.endpoint or url.path != "/decide"
                or port == 0 or any(c.isspace() or ord(c) < 32 for c in self.endpoint)):
            raise ValueError("sidecar endpoint must be an absolute /decide URL")
        # No plaintext prompt transport to non-loopback hosts. Use literal
        # loopback addresses rather than hostnames that can resolve elsewhere.
        loopback = host in ("127.0.0.1", "::1")
        if url.scheme == "http" and not loopback:
            raise ValueError("non-loopback sidecar requires HTTPS")
        if not loopback and not self.token:
            raise ValueError("non-loopback sidecar requires authentication")
        if self.token is not None and (
            not isinstance(self.token, str) or not self.token or
            len(self.token) > 4096 or
            any(not 33 <= ord(c) <= 126 for c in self.token)
        ):
            raise ValueError("invalid sidecar bearer token")
        if not _number(self.deadline_s, positive=True) or self.deadline_s > 10:
            raise ValueError("sidecar deadline must be in (0, 10] seconds")

    async def decide(self, payload: Mapping[str, Any]) -> Pair:
        """POST exactly once with a wall-clock deadline; return only pair IDs."""
        if self._affinity_verified:
            raise RoutingDenied("dedicated affinity mode does not support legacy decisions")
        body = _json_body(payload)
        result = await self._request_json("POST", self.endpoint, body)
        if (result.get("error") is not None or
            not _identifier(result.get("model_id")) or
            not _identifier(result.get("backend_id"))):
            raise RoutingUnavailable("invalid sidecar decision")
        return result["model_id"], result["backend_id"]

    async def with_exact_pairs(self) -> "SidecarClient":
        """Explicitly negotiate exact eligible pairs before enabling them.

        The trusted endpoint must advertise the versioned capability. This
        check is an optimization contract, not a source of authorization.
        Every decision must also advertise the capability on its own response
        and the selected pair is checked locally. Re-negotiate on deployment
        changes.
        """
        if self._affinity_verified:
            raise RoutingDenied("create a different client for legacy routing")
        health_url = self.endpoint.removesuffix("/decide") + "/healthz"
        result = await self._request_json("GET", health_url)
        capabilities = result.get("capabilities")
        if (result.get("ok") is not True or result.get("error") is not None
                or not isinstance(capabilities, list)
                or not all(isinstance(c, str) for c in capabilities)
                or "allowed_pairs_v1" not in capabilities):
            raise RoutingUnavailable("sidecar does not advertise exact-pair constraints")
        verified = replace(self)
        object.__setattr__(verified, "_exact_pairs_verified", True)
        return verified

    async def with_outcomes_v2(self) -> "SidecarClient":
        """Explicit stateless v2 negotiation; never fall back to legacy v1."""
        if self._affinity_verified:
            raise RoutingDenied("create a different client for stateless routing")
        if self.token is None:
            raise ValueError("outcomes v2 requires an authenticated sidecar")
        health = await self._request_json("GET", self._url("/healthz"))
        caps = health.get("capabilities")
        if (health.get("ok") is not True or health.get("error") is not None
                or not isinstance(caps, list)
                or not all(isinstance(c, str) for c in caps)
                or not OUTCOME_CAPABILITIES.issubset(caps)):
            raise RoutingUnavailable("sidecar does not advertise v2 outcome capabilities")
        verified = replace(self)
        object.__setattr__(verified, "_exact_pairs_verified", True)
        object.__setattr__(verified, "_outcomes_verified", True)
        return verified

    async def with_affinity_v2(self) -> "SidecarClient":
        """Negotiate the dedicated private authoritative affinity v2 service.

        This is neither legacy sticky routing nor stateless outcome v2. The
        configured operator identity and process-local coordinator belong to
        the private sidecar; never select a namespace through a request.
        """
        if self._outcomes_verified:
            raise RoutingDenied("create a different client for affinity routing")
        if self.token is None:
            raise ValueError("affinity v2 requires an authenticated sidecar")
        if urlsplit(self.endpoint).hostname not in ("127.0.0.1", "::1"):
            raise ValueError("dedicated affinity v2 requires a local loopback sidecar")
        health = await self._request_json("GET", self._url("/healthz"))
        caps = health.get("capabilities")
        if (health.get("ok") is not True or health.get("error") is not None
                or not isinstance(caps, list)
                or not all(isinstance(c, str) for c in caps)
                or not AFFINITY_CAPABILITIES.issubset(caps)
                or not _STATELESS_CAPS.isdisjoint(caps)):
            raise RoutingUnavailable("sidecar does not advertise dedicated affinity v2")
        verified = replace(self)
        object.__setattr__(verified, "_exact_pairs_verified", True)
        object.__setattr__(verified, "_affinity_verified", True)
        return verified

    def _url(self, path: str) -> str:
        return self.endpoint.removesuffix("/decide") + path

    async def _plan_v2(self, payload: Mapping[str, Any]) -> _Plan:
        if not self._outcomes_verified:
            raise RoutingDenied("outcomes v2 not negotiated")
        result = await self._request_json("POST", self._url("/decide/v2"), _json_body(payload))
        decision_id = result.get("decision_id")
        if (result.get("error") is not None or result.get("request_id") != payload["request_id"]
                or not isinstance(decision_id, str) or not _OUTCOME_ID.fullmatch(decision_id)
                or not _identifier(result.get("model_id")) or not _identifier(result.get("backend_id"))
                or result.get("session_learning") is not False
                or result.get("reused_session") is not False):
            raise RoutingUnavailable("invalid v2 sidecar decision")
        return _Plan((result["model_id"], result["backend_id"]), decision_id)

    async def _plan_affinity(self, payload: Mapping[str, Any]) -> _Plan:
        if not self._affinity_verified:
            raise RoutingDenied("affinity v2 not negotiated")
        result = await self._request_json("POST", self._url(_AFFINITY_PLAN_PATH), _json_body(payload))
        decision_id = result.get("decision_id")
        if (result.get("error") is not None or result.get("request_id") != payload["request_id"]
                or not isinstance(decision_id, str) or not _OUTCOME_ID.fullmatch(decision_id)
                or not _identifier(result.get("model_id")) or not _identifier(result.get("backend_id"))
                or result.get("session_learning") is not True
                or result.get("learning_applied") is not False
                or type(result.get("reused_session")) is not bool
                or {"sticky_key", "session_key", "learning_ref", "session_ref"} & result.keys()):
            raise RoutingUnavailable("invalid affinity v2 sidecar decision")
        return _Plan((result["model_id"], result["backend_id"]), decision_id,
                     reused_session=result["reused_session"])

    async def _receipt_v2(self, path: str, body: bytes) -> None:
        """Retry explicitly via the same immutable body, never re-execute."""
        if not self._outcomes_verified or path not in ("/feedback/v2", "/feedback/v2/final"):
            raise RoutingDenied("outcomes v2 not negotiated")
        result = await self._request_json("POST", self._url(path), body)
        if (set(result) != {"replayed", "learning_applied"}
                or type(result["replayed"]) is not bool
                or result["learning_applied"] is not False):
            raise RoutingUnavailable("invalid v2 outcome receipt")

    async def _receipt_affinity(self, path: str, body: bytes) -> dict[str, Any]:
        if not self._affinity_verified or path not in (_AFFINITY_ATTEMPT_PATH, _AFFINITY_FINAL_PATH):
            raise RoutingDenied("affinity v2 not negotiated")
        result = await self._request_json("POST", self._url(path), body)
        if path == _AFFINITY_ATTEMPT_PATH:
            if (set(result) != {"replayed", "learning_applied"}
                    or type(result["replayed"]) is not bool
                    or result["learning_applied"] is not False):
                raise RoutingUnavailable("invalid affinity v2 attempt receipt")
            return result
        if (set(result) != {"replayed", "status", "turn_recorded", "session_created",
                            "learning_status", "learning_applied"}
                or any(type(result[k]) is not bool for k in (
                    "replayed", "turn_recorded", "session_created", "learning_applied"))
                or type(result["status"]) is not str
                or result["status"] not in _AFFINITY_FINAL_STATUSES
                or type(result["learning_status"]) is not str):
            raise RoutingUnavailable("invalid affinity v2 final receipt")
        status = result["status"]
        learning = result["learning_status"]
        recorded = status in _AFFINITY_RECORD_STATUSES
        succeeded = json.loads(body)["outcome"] == "succeeded"
        if (result["replayed"] != (status == "replayed")
                or result["turn_recorded"] != recorded
                or result["session_created"] != (status == "bootstrapped")
                or (recorded and learning not in _AFFINITY_LEARNING_STATUSES)
                or (not recorded and learning != "not_applied")
                or result["learning_applied"] != (learning == "applied")
                or (not succeeded and status not in ("not_succeeded", "stale_generation", "replayed"))
                or (succeeded and status == "not_succeeded")):
            raise RoutingUnavailable("inconsistent affinity v2 final receipt")
        return result

    async def _request_json(
        self, method: str, url: str, body: bytes | None = None
    ) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(
                self._read_json(method, url, body), timeout=self.deadline_s,
            )
        except (httpx.HTTPError, asyncio.TimeoutError, TimeoutError, ValueError, RecursionError):
            # A third-party error/body might contain a prompt or credentials.
            raise RoutingUnavailable("sidecar unavailable or response invalid") from None

    async def _read_json(
        self, method: str, url: str, body: bytes | None,
    ) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        if self.token is not None:
            headers["Authorization"] = "Bearer " + self.token
        async with httpx.AsyncClient(
            timeout=self.deadline_s, follow_redirects=False, trust_env=False,
            transport=self.transport,
        ) as client:
            async with client.stream(method, url, content=body,
                                     headers=headers) as response:
                if (response.status_code != 200 or
                    response.headers.get("Content-Encoding", "identity").lower()
                    != "identity"):
                    raise RoutingUnavailable("sidecar unavailable")
                if self._exact_pairs_verified and method == "POST":
                    capabilities = {
                        token.strip() for token in response.headers.get(
                            "X-LLMRouter-Capabilities", "",
                        ).split(",")
                    }
                    required = (AFFINITY_CAPABILITIES if self._affinity_verified
                                else OUTCOME_CAPABILITIES if self._outcomes_verified
                                else {"allowed_pairs_v1"})
                    if (not required.issubset(capabilities)
                            or (self._affinity_verified and not _STATELESS_CAPS.isdisjoint(capabilities))):
                        # /healthz and /decide can reach different replicas.
                        # Never assume an older replica applied unknown fields.
                        raise RoutingUnavailable("sidecar response lacks negotiated capability proof")
                raw = bytearray()
                async for chunk in response.aiter_raw(chunk_size=16384):
                    if len(raw) + len(chunk) > MAX_DECISION_BYTES:
                        raise RoutingUnavailable("sidecar response too large")
                    raw.extend(chunk)

        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            output: dict[str, Any] = {}
            for key, value in pairs:
                if key in output:
                    raise ValueError("duplicate key")
                output[key] = value
            return output

        if self._uses_outcomes:
            def finite_number(value: str) -> float:
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError("nonfinite number")
                return number

            def reject_constant(_value: str) -> None:
                raise ValueError("nonfinite constant")

            result = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                                parse_float=finite_number, parse_constant=reject_constant)
        else:
            result = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(result, dict):
            raise RoutingUnavailable("invalid sidecar response")
        return result


def _messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Current contract: bounded, text-only OpenAI-format messages.

    No arbitrary content fields or embedded URLs/images/credentials from
    metadata. The prompt itself is intentionally routed to the private sidecar.
    """
    if (not isinstance(messages, (list, tuple)) or not messages
            or len(messages) > MAX_MESSAGES):
        raise RoutingDenied("expected a bounded nonempty chat message list")
    clean: list[dict[str, str]] = []
    size = 0
    for item in messages:
        if (not isinstance(item, Mapping) or set(item) != {"role", "content"}
                or not isinstance(item["role"], str)
                or item["role"] not in ("system", "developer", "user", "assistant")
                or not isinstance(item["content"], str)):
            raise RoutingDenied("only text chat messages are supported")
        # Cap work before actually encoding the payload.
        size += len(item["content"])
        if size > MAX_REQUEST_BYTES:
            raise RoutingDenied("chat messages exceed size limit")
        clean.append({"role": item["role"], "content": item["content"]})
    try:
        if len(json.dumps(clean, ensure_ascii=False).encode("utf-8")) > MAX_REQUEST_BYTES:
            raise RoutingDenied("chat messages exceed size limit")
    except UnicodeError:
        raise RoutingDenied("chat messages contain invalid text") from None
    return clean


def _opaque(key: bytes, *parts: str) -> str:
    # Structured encoding avoids separator collisions; tenant scoped.
    raw = json.dumps(parts, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hmac.new(key, raw, hashlib.sha256).hexdigest()


@dataclass
class _Call:
    scope: AuthorizationScope
    messages: tuple[tuple[str, str], ...] = field(repr=False)
    session_id: str
    client_id: str
    request_id: str
    active: bool = True
    outcome_mode: bool = False
    affinity_mode: bool = False
    plan_started: bool = False
    plan: _Plan | None = None


class _DecidePlugin:
    """LiteLLM RoutingPlugin protocol: narrow only, never return deployment dicts."""
    def __init__(self, sidecar: SidecarClient, routes: Sequence[Route]):
        self._sidecar = sidecar
        self._routes = MappingProxyType({r.deployment_model: r for r in routes})
        self._call: ContextVar[_Call | None] = ContextVar("llmrouter_sdk_call", default=None)

    async def run(self, context: Any) -> Any:
        call = self._call.get()
        if call is None or not call.active:
            raise RoutingDenied("missing authorized routing scope")
        candidates = context.candidate_models
        if not isinstance(candidates, list) or not all(
            isinstance(c, str) for c in candidates
        ):
            raise RoutingDenied("invalid gateway candidate pool")
        if len(candidates) != len(set(candidates)):
            raise RoutingDenied("ambiguous gateway candidate pool")
        eligible = {
            self._routes[model].pair: model
            for model in candidates if model in self._routes
            and self._routes[model].pair in call.scope.allowed_pairs
        }
        if not eligible:
            # An empty allowed_models field means unrestricted in v1; never
            # send it or allow the gateway to widen the pool.
            raise RoutingDenied("no authorized routing candidates")
        # Legacy v1 accepts allowed_models only. Exact-pair constraints are an
        # opt-in optimization after capability negotiation, not an auth boundary.
        # Always validate the selected pair below; never widen on mismatch.
        constraints: dict[str, Any] = {
            "allowed_models": sorted({pair[0] for pair in eligible}),
            "residency_tags": sorted(call.scope.residency_tags),
        }
        if self._sidecar._exact_pairs_verified:
            constraints["allowed_pairs"] = [
                {"model_id": model_id, "backend_id": backend_id}
                for model_id, backend_id in sorted(eligible)
            ]
        for name in ("max_cost_usd", "budget_remaining_usd", "max_latency_ms"):
            value = getattr(call.scope, name)
            if value is not None:
                constraints[name] = value
        payload = {
            "messages": [{"role": "system" if role == "developer" and not call.outcome_mode else role,
                          "content": content} for role, content in call.messages],
        }
        if call.affinity_mode:
            # The host already derived this HMAC from its authenticated,
            # verified explicit tenant/session. The server derives canonical
            # digests from the private prompt in its own namespace.
            payload["session_ref"] = call.session_id
        else:
            payload["session_id"] = call.session_id
            payload["client_id"] = call.client_id
        payload.update(request_id=call.request_id, constraints=constraints)
        if call.outcome_mode:
            if call.plan_started:
                raise RoutingDenied("outcomes v2 permits only one selection")
            call.plan_started = True
            plan = (await self._sidecar._plan_affinity(payload) if call.affinity_mode
                    else await self._sidecar._plan_v2(payload))
            pair = plan.pair
        else:
            plan = None
            pair = await self._sidecar.decide(payload)
        if not call.active or pair not in eligible:
            raise RoutingDenied("sidecar selected a non-eligible route")
        # Let LiteLLM resolve/filter/select and invoke the sole remaining model.
        # No signals are needed; do not surface raw IDs/prompts in its metadata.
        call.plan = plan
        context.candidate_models = [eligible[pair]]
        return context


class LiteLLMBridge:
    """Dedicated async SDK Router for an explicitly authorized virtual group.

    Keep this object inside an authenticated service. Do not expose the internal
    Router or construct scopes from user JSON. This deliberately does not
    purport to be a generic LiteLLM Proxy YAML plugin.
    """
    def __init__(
        self, *, virtual_model: str, routes: Sequence[Route],
        model_list: Sequence[Mapping[str, Any]], sidecar: SidecarClient,
        namespace_key: bytes, provider_budget_config: Mapping[str, Any] | None = None,
        trusted_redirect_free_endpoints: bool = False,
        openai_usage_compatible: bool = False,
    ):
        if type(trusted_redirect_free_endpoints) is not bool or type(openai_usage_compatible) is not bool:
            raise ValueError("v2 operator assertions must be explicit booleans")
        if sidecar._uses_outcomes and not trusted_redirect_free_endpoints:
            raise ValueError("v2 requires trusted redirect-free endpoints in a dedicated SDK process")
        if not _identifier(virtual_model) or "/" in virtual_model:
            raise ValueError("virtual model must be a bare explicit model group")
        routes = tuple(routes)
        if (not routes or not all(isinstance(r, Route) for r in routes)
                or len({r.pair for r in routes}) != len(routes)
                or len({r.deployment_model.casefold() for r in routes}) != len(routes)):
            raise ValueError("each configured pair must map to a unique provider model")
        if not isinstance(namespace_key, bytes) or len(namespace_key) < 32:
            raise ValueError("namespace_key must contain at least 32 random bytes")
        configured = []
        deployment_ids = set()
        deployment_pairs: dict[str, Pair] = {}
        pair_by_model = {r.deployment_model: r.pair for r in routes}
        # The model_list belongs exclusively to this virtual group. No wildcard
        # aliases, duplicate provider models, or organization fan-out (routing
        # filters address provider/model strings, not deployment IDs).
        for item in model_list:
            if not isinstance(item, Mapping):
                raise ValueError("invalid deployment configuration")
            params = item.get("litellm_params")
            if (item.get("model_name") != virtual_model
                    or not isinstance(params, Mapping)
                    or not _identifier(params.get("model"))
                    or params["model"].startswith("auto_router/")
                    or isinstance(params.get("organization"), (list, tuple))
                    or any(k in params for k in (
                        "fallbacks", "default_fallbacks", "context_window_fallbacks",
                        "content_policy_fallbacks", "num_retries", "routing_strategy",
                    ))):
                raise ValueError("deployments must belong to the virtual group without overrides")
            info = item.get("model_info") or {}
            if not isinstance(info, Mapping):
                raise ValueError("invalid deployment model_info")
            deployment_id = info.get("id")
            if not _identifier(deployment_id) or deployment_id.casefold() in deployment_ids:
                raise ValueError("each deployment requires a unique explicit model_info.id")
            deployment_ids.add(deployment_id.casefold())
            configured.append(params["model"])
            if params["model"] in pair_by_model:
                deployment_pairs[deployment_id] = pair_by_model[params["model"]]
            if sidecar._uses_outcomes and (
                    not params["model"].startswith("openai/")
                    or not _provider_endpoint(params.get("api_base"))
                    or not isinstance(params.get("api_key"), str)
                    or not params["api_key"].strip()
                    or set(params) - {"model", "api_base", "api_key", "timeout", "max_retries"}
                    or ("max_retries" in params and
                        (type(params["max_retries"]) is not int or params["max_retries"] != 0))):
                # First verified execution seam is OpenAI-compatible via the
                # pinned SDK. No mock responses, provider/transport overrides,
                # hidden retries, or cache/fallback options in v2.
                raise ValueError("v2 requires explicit OpenAI-compatible one-attempt deployments")
        if (len(configured) != len(set(configured))
                or set(configured) != {r.deployment_model for r in routes}):
            raise ValueError("deployment configuration must exactly match route mappings")
        self._virtual_model = virtual_model
        self._sidecar = sidecar
        self._openai_usage_compatible = openai_usage_compatible
        self._v2_http_client: httpx.AsyncClient | None = None
        self._deployment_pairs = MappingProxyType(deployment_pairs)
        self._namespace_key = namespace_key
        self._plugin = _DecidePlugin(sidecar, routes)
        if version("litellm") != SUPPORTED_LITELLM_VERSION:
            raise ValueError("unsupported LiteLLM version; see integration README")
        import litellm  # optional integration dependency
        if sidecar._uses_outcomes:
            # A documented startup-level SDK host setting, not a per-call
            # monkeypatch. Pre-existing cached SDK clients can bypass a newly
            # configured global session: host must configure it before any
            # clients exist in a dedicated process.
            session = litellm.aclient_session
            if not _safe_sdk_session(session):
                raise ValueError("v2 requires a host-owned no-redirect no-proxy SDK session")
            self._v2_http_client = session
        configured_models = copy.deepcopy(list(model_list))
        if sidecar._uses_outcomes:
            for item in configured_models:
                item["litellm_params"]["max_retries"] = 0
        self._router = litellm.Router(
            model_list=configured_models,
            plugins=[self._plugin], routing_strategy="simple-shuffle",
            enable_pre_call_checks=True, num_retries=0, max_fallbacks=0,
            cache_responses=False, fallback_on_unsupported_params=False,
            default_fallbacks=[], fallbacks=[], context_window_fallbacks=[],
            content_policy_fallbacks=[], enable_weighted_failover=False,
            enable_mid_stream_fallback_continuation=False,
            provider_budget_config=copy.deepcopy(provider_budget_config),
        )

    async def acompletion(
        self, *, model: str, messages: Sequence[Mapping[str, Any]],
        scope: AuthorizationScope, max_tokens: int,
        temperature: float | None = None, stream: bool = False,
    ) -> Any:
        """Async text chat only; no arbitrary provider or fallback overrides.

        The host must calculate and enforce its own spend cap using max_tokens.
        Streamed responses are initialized inside scope and LiteLLM fallback
        is disabled, so a subsequent attempt without scope is denied.
        """
        if self._sidecar._affinity_verified:
            raise RoutingDenied("use begin_affinity_v2 for dedicated affinity routing")
        if self._sidecar._outcomes_verified:
            raise RoutingDenied("use begin_v2 for negotiated outcomes v2")
        call, clean = self._prepare(model, messages, scope, max_tokens, temperature, stream)
        return await self._invoke(call, model, clean, max_tokens, temperature, stream)

    def begin_v2(
        self, *, model: str, messages: Sequence[Mapping[str, Any]],
        scope: AuthorizationScope, max_tokens: int, temperature: float | None = None,
    ) -> "OutcomeCall":
        """Create a host-owned one-shot call, retained even on failure/cancel.

        Only the trusted application may call finalize_delivery after its
        actual delivery boundary. No client-controlled IDs or outcome payload.
        """
        if not self._sidecar._outcomes_verified:
            raise RoutingDenied("outcomes v2 not negotiated")
        call, clean = self._prepare(model, messages, scope, max_tokens, temperature, False)
        call.outcome_mode = True
        return OutcomeCall(self, call, clean, max_tokens, temperature)

    def begin_affinity_v2(
        self, *, model: str, messages: Sequence[Mapping[str, Any]],
        scope: AuthorizationScope, max_tokens: int, temperature: float | None = None,
    ) -> "OutcomeCall":
        """One-shot host call with explicit session ownership and final feedback."""
        if not self._sidecar._affinity_verified:
            raise RoutingDenied("affinity v2 not negotiated")
        if not isinstance(scope, AuthorizationScope) or scope.session_id is None:
            raise RoutingDenied("affinity v2 requires a verified explicit session")
        call, clean = self._prepare(model, messages, scope, max_tokens, temperature, False)
        call.outcome_mode = True
        call.affinity_mode = True
        return OutcomeCall(self, call, clean, max_tokens, temperature)

    def _prepare(
        self, model: str, messages: Sequence[Mapping[str, Any]],
        scope: AuthorizationScope, max_tokens: int, temperature: float | None, stream: bool,
    ) -> tuple[_Call, list[dict[str, str]]]:
        if model != self._virtual_model:
            raise RoutingDenied("model is not the opt-in virtual routing group")
        if not isinstance(scope, AuthorizationScope):
            raise RoutingDenied("missing authorized routing scope")
        if type(max_tokens) is not int or not 0 < max_tokens <= 1_000_000:
            raise RoutingDenied("invalid maximum output token limit")
        if temperature is not None and (
            not _number(temperature) or temperature > 2
        ):
            raise RoutingDenied("invalid temperature")
        if type(stream) is not bool:
            raise RoutingDenied("invalid stream flag")
        clean = _messages(messages)
        request_id = uuid.uuid4().hex
        session_id = _opaque(
            self._namespace_key, "session", scope.tenant_id,
            "stable" if scope.session_id is not None else "request",
            scope.session_id if scope.session_id is not None else request_id,
        )
        call = _Call(
            scope, tuple((m["role"], m["content"]) for m in clean),
            session_id, _opaque(self._namespace_key, "tenant", scope.tenant_id),
            request_id,
        )
        return call, clean

    async def _invoke(
        self, call: _Call, model: str, clean: list[dict[str, str]], max_tokens: int,
        temperature: float | None, stream: bool,
    ) -> Any:
        if call.outcome_mode:
            import litellm
            if (litellm.aclient_session is not self._v2_http_client
                    or not _safe_sdk_session(self._v2_http_client)):
                call.active = False
                call.messages = ()
                raise RoutingDenied("v2 SDK host session changed or is unsafe")
        token = self._plugin._call.set(call)
        try:
            return await self._router.acompletion(
                model=model, messages=clean, max_tokens=max_tokens, stream=stream,
                **({} if temperature is None else {"temperature": temperature}),
                **({"caching": False, "max_retries": 0} if call.outcome_mode else {}),
            )
        finally:
            # ContextVars are copied into child asyncio tasks. Revoke the
            # shared request object as well as resetting our own binding so
            # a late callback cannot reuse the authorization or retain prompt.
            call.active = False
            call.messages = ()
            self._plugin._call.reset(token)



def _normalized_usage(response: Any) -> dict[str, int] | None:
    """OpenAI-compatible explicit included-cache counters, never guesses.

    LiteLLM normalized prompt_tokens includes cached_tokens. When details
    are absent or disagree, report no usage rather than claim ordinary input.
    No cache write is billed by the supported OpenAI-compatible contract.
    """
    usage = getattr(response, "usage", None)
    details = getattr(usage, "prompt_tokens_details", None)
    prompt = getattr(usage, "prompt_tokens", None)
    output = getattr(usage, "completion_tokens", None)
    cached = getattr(details, "cached_tokens", None)
    total = getattr(usage, "total_tokens", None)
    if (not all(type(v) is int and 0 <= v <= _MAX_SAFE_INTEGER
                for v in (prompt, output, cached, total))
            # LiteLLM 1.115.1's Usage constructor fills missing prompt,
            # completion and total with zero. Those zero values cannot be
            # distinguished from truly reported zeros at this boundary.
            or not (prompt > 0 and output > 0 and total > 0)
            or cached > prompt or prompt + output != total):
        return None
    # A gateway translating different cache-write economics into OpenAI
    # schema needs its own verified normalization, not this first seam.
    if (any(getattr(usage, field, None) not in (None, 0)
            for field in ("cache_creation_input_tokens", "cache_read_input_tokens",
                          "_cache_creation_input_tokens", "_cache_read_input_tokens"))
            or any(getattr(details, field, None) not in (None, 0)
                   for field in ("cache_write_tokens", "cache_creation_tokens",
                                 "cache_creation_input_tokens"))
            or getattr(details, "cache_creation_token_details", None) is not None
            or getattr(details, "cache_type", None) is not None):
        return None
    misses = prompt - cached
    return {"input_tokens": misses, "output_tokens": output,
            "cache_read_tokens": cached, "cache_write_tokens": 0,
            # Non-additive observation: the ordinary input tokens are the
            # explicit cache misses in the supported included-read shape.
            "cache_miss_tokens": misses}


class OutcomeCall:
    """One trusted host execution plus replayable, process-local receipts.

    Retain this object until the host confirms delivery (or its failure);
    do not serialize it to clients. Only a real validated native SDK result
    can authorize succeeded finalization. Receipt failures never retry the
    model or downgrade to v1. Explicit retry uses the same event bytes.
    """
    def __init__(self, bridge: LiteLLMBridge, call: _Call,
                 messages: list[dict[str, str]], max_tokens: int, temperature: float | None):
        self._bridge = bridge
        self._call = call
        self._messages = messages
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._started = False
        self._done = False
        self._succeeded = False
        self._attempt_id = uuid.uuid4().hex
        self._event_id = uuid.uuid4().hex
        self._final_id = uuid.uuid4().hex
        self._attempt_bytes: bytes | None = None
        self._final_bytes: bytes | None = None
        self._terminal: str | None = None
        self._attempt_recorded = False
        self._final_recorded = False
        self._affinity_final_receipt: Mapping[str, Any] | None = None
        self._lock = asyncio.Lock()

    @property
    def attempt_recorded(self) -> bool:
        return self._attempt_recorded

    @property
    def final_recorded(self) -> bool:
        return self._final_recorded

    @property
    def affinity_reused_session(self) -> bool | None:
        """Plan metadata, not proof of upstream execution or cache reuse."""
        plan = self._call.plan
        return plan.reused_session if self._call.affinity_mode and plan is not None else None

    @property
    def affinity_final_receipt(self) -> Mapping[str, Any] | None:
        """Safe typed acknowledgement; a replay does not prove prior learning."""
        return self._affinity_final_receipt

    def _base(self) -> dict[str, str]:
        if self._call.plan is None:
            raise RoutingDenied("no eligible v2 plan to finalize")
        return {"request_id": self._call.request_id, "decision_id": self._call.plan.decision_id}

    def _success_attempt(self, response: Any) -> bytes:
        from litellm import ModelResponse
        from litellm.litellm_core_utils.hidden_params import get_hidden_params

        if not isinstance(response, ModelResponse):
            raise RoutingDenied("SDK did not return a non-stream chat result")
        hidden = get_hidden_params(response) or {}
        dep = hidden.get("model_id")
        headers = hidden.get("additional_headers")
        plan = self._call.plan
        actual = self._bridge._deployment_pairs.get(dep) if isinstance(dep, str) else None
        # These are LiteLLM's native response deployment attribution and
        # attempt counters, not a route recommendation or provider model name.
        def zero(value: object) -> bool:
            return (type(value) is int and value == 0) or (type(value) is str and value == "0")
        if (plan is None or actual is None or actual != plan.pair
                or actual not in self._call.scope.allowed_pairs
                or not isinstance(headers, Mapping)
                or headers.get("x-litellm-model-group") != self._bridge._virtual_model
                or not zero(headers.get("x-litellm-attempted-retries"))
                or not zero(headers.get("x-litellm-attempted-fallbacks"))
                or hidden.get("cache_hit") not in (None, False)):
            raise RoutingDenied("SDK result lacks verified one-attempt deployment attribution")
        event: dict[str, Any] = {
            **self._base(), "event_id": self._event_id, "attempt_id": self._attempt_id,
            "actual": {"model_id": actual[0], "backend_id": actual[1]}, "outcome": "succeeded",
        }
        usage = (_normalized_usage(response) if self._bridge._openai_usage_compatible else None)
        if usage is not None:
            event["usage"] = usage
        return _json_body(event)

    async def acompletion(self) -> Any:
        """Execute exactly once. Return the verified response, not delivery proof."""
        if self._started:
            raise RoutingDenied("v2 call is one-shot; retry only its receipts")
        self._started = True
        try:
            response = await self._bridge._invoke(
                self._call, self._bridge._virtual_model, self._messages,
                self._max_tokens, self._temperature, False,
            )
            self._attempt_bytes = self._success_attempt(response)
            # A transient receipt outage must never cause a repeat execution
            # or lose an otherwise valid completion. The host retains this
            # handle and can explicitly retry before/after delivery.
            try:
                await self._record_attempt()
            except RoutingUnavailable:
                pass
            self._succeeded = True
            self._done = True
            return response
        except asyncio.CancelledError:
            self._terminal = "cancelled"
            self._done = True
            await self._best_effort_terminal("cancelled")
            raise
        except Exception:
            self._terminal = "failed"
            self._done = True
            await self._best_effort_terminal("failed")
            # Keep provider-native exceptions on the existing trusted host
            # surface, but serialize no raw error, prompt, or credential.
            raise
        finally:
            self._messages = []
            self._call.messages = ()

    async def _record_attempt(self) -> None:
        if self._attempt_bytes is not None and not self._attempt_recorded:
            if self._call.affinity_mode:
                await self._bridge._sidecar._receipt_affinity(_AFFINITY_ATTEMPT_PATH, self._attempt_bytes)
            else:
                await self._bridge._sidecar._receipt_v2("/feedback/v2", self._attempt_bytes)
            self._attempt_recorded = True

    async def retry_attempt_receipt(self) -> None:
        """Require acknowledgement before host delivery, without re-executing."""
        async with self._lock:
            if not self._done or self._attempt_bytes is None:
                raise RoutingDenied("no verified attempt to report")
            await self._record_attempt()

    async def _best_effort_terminal(self, outcome: str) -> None:
        if self._call.plan is not None:
            try:
                await self.finalize_delivery(outcome)
            except RoutingUnavailable:
                # Host can retry the same chosen terminal receipt on this
                # handle. Preserve the original execution exception/cancel.
                pass

    async def finalize_delivery(self, outcome: str) -> None:
        """Host attests actual delivery; retry the same outcome if unacknowledged.

        A successful upstream result that the host did not deliver must be
        finalized as failed or cancelled, never succeeded. This is not an
        automatic HTTP success callback. No route/counter/ID overrides.
        """
        async with self._lock:
            if (not self._done or outcome not in ("succeeded", "failed", "cancelled")
                    or (outcome == "succeeded" and not self._succeeded)
                    or (self._terminal is not None and self._terminal != outcome)):
                raise RoutingDenied("invalid or conflicting final delivery outcome")
            if self._final_bytes is None:
                payload = {**self._base(), "final_event_id": self._final_id, "outcome": outcome}
                if outcome == "succeeded":
                    payload["served_attempt_id"] = self._attempt_id
                self._final_bytes = _json_body(payload)
                self._terminal = outcome
            # Never assert a served success until the exact attempt's receipt
            # is acknowledged. If response delivery failed, a known upstream
            # success still remains a separate attempt for accounting.
            await self._record_attempt()
            if not self._final_recorded:
                if self._call.affinity_mode:
                    receipt = await self._bridge._sidecar._receipt_affinity(
                        _AFFINITY_FINAL_PATH, self._final_bytes)
                    self._affinity_final_receipt = MappingProxyType(dict(receipt))
                else:
                    await self._bridge._sidecar._receipt_v2("/feedback/v2/final", self._final_bytes)
                self._final_recorded = True
