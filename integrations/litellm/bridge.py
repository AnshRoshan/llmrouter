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


class RoutingDenied(RuntimeError):
    """No authorized mapping/route; do not fall back to an unfiltered group."""


class RoutingUnavailable(RuntimeError):
    """Sidecar failed; fail closed, without response bodies or credentials."""


def _identifier(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= MAX_ID_CHARS
            and all(33 <= ord(c) <= 126 for c in value)
            and "*" not in value)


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
        try:
            body = json.dumps(payload, allow_nan=False, ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, UnicodeError):
            raise RoutingDenied("invalid routing payload") from None
        if len(body) > MAX_REQUEST_BYTES:
            raise RoutingDenied("routing payload exceeds size limit")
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
                    if "allowed_pairs_v1" not in capabilities:
                        # /healthz and /decide can reach different replicas.
                        # Never assume an older replica applied unknown fields.
                        raise RoutingUnavailable("decision lacks exact-pair capability proof")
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
            "messages": [{"role": "system" if role == "developer" else role,
                          "content": content} for role, content in call.messages],
            "session_id": call.session_id, "client_id": call.client_id,
            "request_id": call.request_id, "constraints": constraints,
        }
        pair = await self._sidecar.decide(payload)
        if not call.active or pair not in eligible:
            raise RoutingDenied("sidecar selected a non-eligible route")
        # Let LiteLLM resolve/filter/select and invoke the sole remaining model.
        # No signals are needed; do not surface raw IDs/prompts in its metadata.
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
    ):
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
        if (len(configured) != len(set(configured))
                or set(configured) != {r.deployment_model for r in routes}):
            raise ValueError("deployment configuration must exactly match route mappings")
        self._virtual_model = virtual_model
        self._namespace_key = namespace_key
        self._plugin = _DecidePlugin(sidecar, routes)
        if version("litellm") != SUPPORTED_LITELLM_VERSION:
            raise ValueError("unsupported LiteLLM version; see integration README")
        from litellm import Router  # optional integration dependency
        self._router = Router(
            model_list=copy.deepcopy(list(model_list)),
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
        token = self._plugin._call.set(call)
        try:
            return await self._router.acompletion(
                model=model, messages=clean, max_tokens=max_tokens, stream=stream,
                **({} if temperature is None else {"temperature": temperature}),
            )
        finally:
            # ContextVars are copied into child asyncio tasks. Revoke the
            # shared request object as well as resetting our own binding so
            # a late callback cannot reuse the authorization or retain prompt.
            call.active = False
            call.messages = ()
            self._plugin._call.reset(token)
