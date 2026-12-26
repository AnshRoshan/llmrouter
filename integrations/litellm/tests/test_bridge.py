"""Mocked integration boundaries; no network, no provider credentials."""
from __future__ import annotations

import asyncio
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge import (  # noqa: E402
    AuthorizationScope, LiteLLMBridge, MAX_DECISION_BYTES, Route,
    RoutingDenied, RoutingUnavailable, SidecarClient,
)

A = Route("gpt-mini-class", "openai", "openai/gpt-4o-mini")
B = Route("claude-sonnet-class", "anthropic", "anthropic/claude-sonnet-4-5")
MODEL = "router-opt-in"
MESSAGES = [{"role": "user", "content": "synthetic input"}]
KEY = b"test-only-namespace-key-not-secret" * 2
VIRTUAL_MODELS = [
    {"model_name": MODEL, "litellm_params": {"model": r.deployment_model,
                                            "api_key": "fake-provider-key"},
     "model_info": {"id": "fake-" + r.backend_id}}
    for r in (A, B)
]


class _Bytes(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        yield self.body

    async def aclose(self):
        pass


def response(payload, *, status=200, headers=None):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return httpx.Response(status, headers=headers, stream=_Bytes(body))


class FakeRouter:
    """Implements the documented candidate-narrowing plugin contract.

    Asserts that the adapter never returns a deployment object or bypasses the
    ordinary selection stage. Real dependency smoke tests live separately.
    """
    def __init__(self, **kwargs):
        self.settings = kwargs
        self.calls = []
        self.invocations = []
        self.pool = [m["litellm_params"]["model"] for m in kwargs["model_list"]]

    async def acompletion(self, **kwargs):
        self.calls.append(kwargs)
        context = types.SimpleNamespace(candidate_models=list(self.pool),
                                        metadata={"tenant_id": "attacker-forgery"},
                                        signals={})
        for plugin in self.settings["plugins"]:
            context = await plugin.run(context)
        allowed = [m for m in self.pool if m in context.candidate_models]
        if len(allowed) != 1:
            raise AssertionError("plugin failed to restrict the pool")
        self.invocations.append(allowed[0])
        return allowed[0]


class BridgeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patched = patch.dict(sys.modules, {"litellm": types.SimpleNamespace(Router=FakeRouter)})
        patched.start()
        self.addCleanup(patched.stop)
        checked = patch("bridge.version", return_value="1.115.1")
        checked.start()
        self.addCleanup(checked.stop)
        self.requests = []

    def bridge(self, chosen=A, *, handler=None, **kwargs):
        async def decide(request):
            data = json.loads(request.content)
            self.requests.append(data)
            self.assertEqual(request.headers.get("authorization"), "Bearer fake-sidecar-key")
            return response({"model_id": chosen.model_id, "backend_id": chosen.backend_id})
        sidecar = SidecarClient("http://127.0.0.1:8787/decide", "fake-sidecar-key",
                               transport=httpx.MockTransport(handler or decide))
        return LiteLLMBridge(**dict({
            "virtual_model": MODEL, "routes": [A, B], "model_list": VIRTUAL_MODELS,
            "sidecar": sidecar, "namespace_key": KEY,
        }, **kwargs))

    async def call(self, bridge, scope=None, **kwargs):
        return await bridge.acompletion(**dict({
            "model": MODEL, "messages": MESSAGES,
            "scope": scope or AuthorizationScope("tenant-one", frozenset([A.pair, B.pair]),
                                                 "session-one"),
            "max_tokens": 100,
        }, **kwargs))

    async def test_exact_pair_narrowing(self):
        bridge = self.bridge(B)
        scope = AuthorizationScope("tenant-one", frozenset([B.pair]), "session",
                                   max_cost_usd=0.05, residency_tags=frozenset(["eu"]))
        self.assertEqual(await self.call(bridge, scope), B.deployment_model)
        data = self.requests[0]
        self.assertEqual(data["constraints"], {
            "allowed_models": [B.model_id], "residency_tags": ["eu"], "max_cost_usd": 0.05,
        })
        self.assertEqual(data["messages"], MESSAGES)
        self.assertFalse(any(x in json.dumps(data) for x in
                             ("tenant-one", "attacker-forgery", "fake-provider-key",
                              "fake-sidecar-key")))
        self.assertEqual(bridge._router.invocations, [B.deployment_model])
        self.assertEqual(bridge._router.settings["num_retries"], 0)
        self.assertEqual(bridge._router.settings["fallbacks"], [])
        self.assertTrue(bridge._router.settings["enable_pre_call_checks"])

    async def test_no_unfiltered_fallback_for_unauthorized_pair(self):
        bridge = self.bridge(B)
        with self.assertRaises(RoutingDenied):
            await self.call(bridge, AuthorizationScope("tenant-one", frozenset([A.pair])))
        self.assertFalse(bridge._router.invocations)

    async def test_backend_mismatch_is_denied(self):
        other = Route(A.model_id, "different-backend", A.deployment_model)
        bridge = self.bridge(other)
        with self.assertRaises(RoutingDenied):
            await self.call(bridge)
        self.assertFalse(bridge._router.invocations)

    async def test_opt_in_exact_pair_capability(self):
        requests = []
        C = Route(A.model_id, "azure", "azure/gpt-mini")
        chosen = [C.pair]
        proof = [{"X-LLMRouter-Capabilities": "allowed_pairs_v1"}]
        async def decide(request):
            requests.append((request.method, request.url.path))
            self.assertEqual(request.headers.get("authorization"), "Bearer test-token")
            if request.url.path == "/healthz":
                return response({"ok": True, "capabilities": ["allowed_pairs_v1"]})
            data = json.loads(request.content)
            self.assertEqual(data["constraints"]["allowed_models"], [A.model_id])
            self.assertEqual(data["constraints"]["allowed_pairs"], [
                {"model_id": C.model_id, "backend_id": C.backend_id},
            ])
            return response({"model_id": chosen[0][0], "backend_id": chosen[0][1]},
                            headers=proof[0])
        original = SidecarClient("http://127.0.0.1:8787/decide", "test-token",
                                 transport=httpx.MockTransport(decide))
        verified = await original.with_exact_pairs()
        self.assertFalse(original._exact_pairs_verified)
        bridge = self.bridge(
            routes=[A, C], sidecar=verified,
            model_list=[VIRTUAL_MODELS[0], {
                "model_name": MODEL, "litellm_params": {
                    "model": C.deployment_model, "api_key": "fake-key",
                }, "model_info": {"id": "fake-azure"},
            }],
        )
        scope = AuthorizationScope("tenant", frozenset([C.pair]))
        self.assertEqual(await self.call(bridge, scope), C.deployment_model)
        # Misbehaving endpoint claiming capability must not bypass pair check.
        chosen[0] = A.pair
        with self.assertRaises(RoutingDenied):
            await self.call(bridge, scope)
        # A heterogeneous sidecar fleet can answer /healthz on one replica
        # and /decide on another. Reject even an otherwise eligible decision
        # if the actual response has no exact capability token.
        chosen[0] = C.pair
        for headers in ({}, {"X-LLMRouter-Capabilities": "allowed_pairs_v10"}):
            proof[0] = headers
            with self.assertRaises(RoutingUnavailable):
                await self.call(bridge, scope)
        self.assertEqual(requests, [
            ("GET", "/healthz"), ("POST", "/decide"), ("POST", "/decide"),
            ("POST", "/decide"), ("POST", "/decide"),
        ])
        self.assertEqual(bridge._router.invocations, [C.deployment_model])

    async def test_empty_gateway_intersection_does_not_call_sidecar(self):
        bridge = self.bridge()
        bridge._router.pool = [B.deployment_model]
        with self.assertRaises(RoutingDenied):
            await self.call(bridge, AuthorizationScope("tenant-one", frozenset([A.pair])))
        self.assertFalse(self.requests)
        self.assertFalse(bridge._router.invocations)

    async def test_virtual_model_is_explicit_opt_in(self):
        bridge = self.bridge()
        with self.assertRaises(RoutingDenied):
            await self.call(bridge, model=A.deployment_model)
        with self.assertRaises(TypeError):
            await self.call(bridge, api_base="https://bad.invalid/")
        with self.assertRaises(RoutingDenied):
            await self.call(bridge, scope={"tenant_id": "forged"})
        self.assertFalse(bridge._router.calls)
        self.assertFalse(self.requests)

    async def test_unknown_or_ambiguous_deployments(self):
        with self.assertRaises(ValueError):
            self.bridge(model_list=[VIRTUAL_MODELS[0], VIRTUAL_MODELS[0]])
        with self.assertRaises(ValueError):
            self.bridge(routes=[A, Route(A.model_id, "other", A.deployment_model)])
        with self.assertRaises(ValueError):
            self.bridge(routes=[A, Route(A.model_id, "other", "openai/GPT-4O-MINI")])
        with self.assertRaises(ValueError):
            Route(A.model_id, A.backend_id, "gpt-4o-mini")
        with self.assertRaises(ValueError):
            self.bridge(virtual_model="openai/gpt-4o-mini")
        with self.assertRaises(ValueError):
            self.bridge(namespace_key=b"tiny")
        with self.assertRaises(ValueError):
            self.bridge(model_list=[
                {**VIRTUAL_MODELS[0], "model_info": {}}, VIRTUAL_MODELS[1],
            ])
        with self.assertRaises(ValueError):
            self.bridge(model_list=[
                VIRTUAL_MODELS[0],
                {**VIRTUAL_MODELS[1], "model_info": VIRTUAL_MODELS[0]["model_info"]},
            ])
        with self.assertRaises(ValueError):
            self.bridge(model_list=[{
                "model_name": MODEL, "litellm_params": {
                    "model": A.deployment_model, "fallbacks": ["unsafe"],
                },
            }, VIRTUAL_MODELS[1]])

    async def test_messages_and_tenant_ids_validation(self):
        bridge = self.bridge()
        malformed = [
            [{"role": "user", "content": [{"type": "image_url", "image_url": "secret"}]}],
            [{"role": "user", "content": "x", "metadata": {"api_key": "secret"}}],
            [{"role": "tool", "content": "unsupported"}],
            [{"role": "user", "content": "\ud800"}],
            [{"role": "user", "content": "x" * 1_100_000}],
        ]
        for messages in malformed:
            with self.subTest(messages_type=type(messages)):
                with self.assertRaises(RoutingDenied):
                    await self.call(bridge, messages=messages)
        self.assertFalse(self.requests)
        for pairs in (frozenset(), {(A.model_id, A.backend_id)}):
            with self.assertRaises(ValueError):
                AuthorizationScope("tenant-one", pairs)
        with self.assertRaises(ValueError):
            AuthorizationScope("tenant-one", frozenset([A.pair]), max_cost_usd=float("nan"))

    async def test_tenant_isolation_and_retry_safe_context(self):
        calls = []
        async def decide(request):
            data = json.loads(request.content)
            calls.append(data)
            await asyncio.sleep(0.01)
            route = A if data["constraints"]["allowed_models"] == [A.model_id] else B
            return response({"model_id": route.model_id, "backend_id": route.backend_id})

        bridge = self.bridge(handler=decide)
        a = AuthorizationScope("tenant-A", frozenset([A.pair]), "same-session")
        b = AuthorizationScope("tenant-B", frozenset([B.pair]), "same-session")
        result = await asyncio.gather(self.call(bridge, a), self.call(bridge, b))
        self.assertEqual(result, [A.deployment_model, B.deployment_model])
        await self.call(bridge, a)
        self.assertNotEqual(calls[0]["session_id"], calls[1]["session_id"])
        self.assertEqual(calls[0]["session_id"], calls[2]["session_id"])
        self.assertNotEqual(calls[0]["client_id"], calls[1]["client_id"])
        self.assertNotEqual(calls[0]["request_id"], calls[2]["request_id"])
        # No stable implicit cross-session prompt fingerprint.
        unknown_session = AuthorizationScope("tenant-A", frozenset([A.pair]))
        await self.call(bridge, unknown_session)
        await self.call(bridge, unknown_session)
        self.assertNotEqual(calls[-1]["session_id"], calls[-2]["session_id"])
        # A direct call without the authenticated context must be denied.
        with self.assertRaises(RoutingDenied):
            await bridge._router.acompletion(model=MODEL, messages=MESSAGES)

    async def test_timeout_and_error_no_dispatch(self):
        async def broken(request):
            return response(b"secret-provider-data", status=503)
        bridge = self.bridge(handler=broken)
        with self.assertRaises(RoutingUnavailable) as err:
            await self.call(bridge)
        self.assertNotIn("secret-provider-data", str(err.exception))
        self.assertFalse(bridge._router.invocations)

        async def slow(request):
            await asyncio.sleep(1)
            return response({"model_id": A.model_id, "backend_id": A.backend_id})
        client = SidecarClient("http://127.0.0.1:8787/decide", deadline_s=0.02,
                               transport=httpx.MockTransport(slow))
        bridge = self.bridge(sidecar=client)
        with self.assertRaises(RoutingUnavailable):
            await asyncio.wait_for(self.call(bridge), timeout=0.5)
        self.assertFalse(bridge._router.invocations)


class SidecarTest(unittest.IsolatedAsyncioTestCase):
    async def test_untrusted_response(self):
        outputs = [
            (b"not JSON", 200, {}),
            (b'{"model_id":"a","model_id":"b","backend_id":"x"}', 200, {}),
            ({"model_id": "a", "backend_id": None}, 200, {}),
            ({"model_id": "a", "backend_id": "b"}, 302, {"Location": "https://bad.invalid"}),
            (b"x" * (MAX_DECISION_BYTES + 1), 200, {}),
            (b"gzip-content", 200, {"Content-Encoding": "gzip"}),
        ]
        for payload, status, headers in outputs:
            calls = []
            async def decide(request):
                calls.append(str(request.url))
                return response(payload, status=status, headers=headers)
            client = SidecarClient("http://127.0.0.1:8787/decide",
                                   transport=httpx.MockTransport(decide))
            with self.assertRaises(RoutingUnavailable):
                await client.decide({"hello": "world"})
            self.assertEqual(calls, ["http://127.0.0.1:8787/decide"])

    async def test_unadvertised_capability_is_not_enabled(self):
        for payload in (
            {"ok": True},
            {"ok": True, "capabilities": "allowed_pairs_v1"},
            {"ok": False, "capabilities": ["allowed_pairs_v1"]},
        ):
            async def health(request):
                self.assertEqual(request.url.path, "/healthz")
                return response(payload)
            original = SidecarClient("http://127.0.0.1/decide",
                                     transport=httpx.MockTransport(health))
            with self.assertRaises(RoutingUnavailable):
                await original.with_exact_pairs()
            self.assertFalse(original._exact_pairs_verified)

    def test_secure_endpoint_defaults(self):
        for url in ("http://example.invalid/decide", "http://localhost/decide",
                    "https://example.invalid/decide",
                    "http://127.0.0.1:8787/decide?token=secret",
                    "http://127.0.0.1:8787/decide#",
                    "http://user:password@127.0.0.1/decide",
                    "http://127.0.0.1/admin", "ftp://127.0.0.1/decide"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    SidecarClient(url)
        client = SidecarClient("https://example.invalid/decide", "private-test-token")
        self.assertNotIn("private-test-token", repr(client))
        with self.assertRaises(ValueError):
            SidecarClient("https://example.invalid/decide", "bad\nheader")
        with self.assertRaises(ValueError):
            SidecarClient("http://127.0.0.1/decide", deadline_s=float("inf"))


if __name__ == "__main__":
    unittest.main()
