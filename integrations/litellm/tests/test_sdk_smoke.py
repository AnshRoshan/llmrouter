"""Exact installed LiteLLM version, real Router plugin path, mock upstream calls."""
import importlib.util
import importlib.metadata
import os
import threading
import unittest

import httpx

from test_bridge import A, B, KEY, MESSAGES, MODEL, response
from bridge import AuthorizationScope, LiteLLMBridge, SidecarClient

# Must precede any LiteLLM import. No network/provider credentials, no remote
# model-cost map, no prompt or request logging during tests.
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
os.environ["LITELLM_LOG"] = "ERROR"
os.environ["LITELLM_OFFLINE_MODE"] = "True"
os.environ["LITELLM_TELEMETRY_GROUPS"] = ""


@unittest.skipUnless(importlib.util.find_spec("litellm"), "install requirements.txt for SDK tests")
class SDKSmoke(unittest.IsolatedAsyncioTestCase):
    def bridge(self, candidate=B, blocked=False, *, sidecar=None):
        self.observed = []
        model_list = [
            {"model_name": MODEL, "litellm_params": {
                "model": r.deployment_model, "api_key": "fake-key",
                "mock_response": r.backend_id,
            }, "model_info": {"id": f"fake-{r.backend_id}",
                              "blocked": blocked and r == candidate}}
            for r in (A, B)
        ]

        async def decide(request):
            import json
            self.observed.append(json.loads(request.content))
            return response({"model_id": candidate.model_id,
                             "backend_id": candidate.backend_id})

        return LiteLLMBridge(
            virtual_model=MODEL, routes=[A, B], model_list=model_list,
            namespace_key=KEY,
            sidecar=sidecar or SidecarClient("http://127.0.0.1:8787/decide",
                                             transport=httpx.MockTransport(decide)),
        )

    async def call(self, bridge, allowed, *, stream=False):
        return await bridge.acompletion(
            model=MODEL, messages=MESSAGES, max_tokens=16, stream=stream,
            scope=AuthorizationScope("test-tenant", frozenset(allowed)),
        )

    async def test_real_sdk_selects_exact_eligible_deployment(self):
        self.assertEqual(importlib.metadata.version("litellm"), "1.115.1")
        for candidate in (A, B):
            bridge = self.bridge(candidate)
            result = await self.call(bridge, [candidate.pair])
            self.assertEqual(result.choices[0].message.content, candidate.backend_id)
            self.assertEqual(result._hidden_params.get("model_id"), f"fake-{candidate.backend_id}")
            self.assertEqual(self.observed[0]["constraints"]["allowed_models"],
                             [candidate.model_id])

    async def test_real_sdk_fails_closed_on_mismatched_decision(self):
        bridge = self.bridge(B)
        with self.assertRaises(Exception):
            await self.call(bridge, [A.pair])
        self.assertEqual(len(self.observed), 1)

    async def test_real_sdk_respects_blocked_deployment(self):
        bridge = self.bridge(B, blocked=True)
        # The ordinary selection stage should reject the blocked deployment
        # rather than silently widening to the non-selected model.
        with self.assertRaises(Exception):
            await self.call(bridge, [A.pair, B.pair])

    async def test_real_sdk_stream_path(self):
        bridge = self.bridge(A)
        stream = await self.call(bridge, [A.pair], stream=True)
        chunks = []
        async for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                chunks.append(chunk.choices[0].delta.content)
        self.assertEqual("".join(chunks), A.backend_id)
        self.assertEqual(len(self.observed), 1)

    async def test_actual_python_sidecar_http_contract(self):
        # CI installs the zero-dependency core package. The actual HTTP server
        # listens on a loopback ephemeral port; no paid provider calls.
        from llmrouter.serve import build_router, create_server
        server = create_server(build_router(), host="127.0.0.1", port=0,
                               token="fake-sidecar-token")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/decide"
            bridge = self.bridge(sidecar=SidecarClient(
                endpoint, token="fake-sidecar-token", deadline_s=2,
            ))
            result = await self.call(bridge, [B.pair])
            self.assertEqual(result.choices[0].message.content, B.backend_id)
            denied = self.bridge(sidecar=SidecarClient(
                endpoint, token="wrong-sidecar-token", deadline_s=2,
            ))
            with self.assertRaises(Exception):
                await self.call(denied, [B.pair])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    async def test_live_exact_pair_sidecar_capability_and_selection(self):
        from llmrouter import Router, serve
        from llmrouter.backends import BackendRegistry, BackendSpec
        from llmrouter.pricing import PriceRegistry
        from bridge import Route

        # The integration must retain compatibility with legacy v1 servers;
        # exercise this test when the exact-pair server feature is present.
        if "allowed_pairs_v1" not in getattr(serve, "CAPABILITIES", ()):
            self.skipTest("core sidecar does not yet implement allowed_pairs_v1")

        # Two backends serving the same model ID. The legacy model-only
        # allowlist cannot express that the caller approves only the more
        # expensive backend. The negotiated extension must narrow it.
        alternative = Route(A.model_id, "alternate", "openai/gpt-4o")
        card = PriceRegistry().require(A.model_id)
        prices = PriceRegistry({A.model_id: card})
        backends = BackendRegistry([
            BackendSpec(A.backend_id, models=(A.model_id,), cost_factor=0.01),
            BackendSpec(alternative.backend_id, models=(A.model_id,), cost_factor=10),
        ])
        router = Router(prices=prices, backends=backends)
        server = serve.create_server(router, host="127.0.0.1", port=0,
                                     token="fake-sidecar-token")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/decide"
            client = SidecarClient(endpoint, token="fake-sidecar-token", deadline_s=2)
            model_list = [
                {"model_name": MODEL, "litellm_params": {
                    "model": route.deployment_model, "api_key": "fake-provider-key",
                    "mock_response": route.backend_id,
                }, "model_info": {"id": f"fake-{route.backend_id}"}}
                for route in (A, alternative)
            ]

            def make_bridge(sidecar):
                return LiteLLMBridge(
                    virtual_model=MODEL, routes=[A, alternative],
                    model_list=model_list, namespace_key=KEY, sidecar=sidecar,
                )

            # A naive model-only decision prefers the inexpensive backend.
            # Verify that decision directly before testing adapter rejection.
            self.assertEqual(await client.decide({
                "messages": MESSAGES,
                "constraints": {"allowed_models": [A.model_id]},
            }), A.pair)
            # The adapter must still deny it even on this newer server.
            with self.assertRaises(Exception):
                await self.call(make_bridge(client), [alternative.pair])

            # The actual HTTP health/capability header and selector must now
            # admit the exact authorized pair. LiteLLM executes only its
            # unique configured mock provider route.
            negotiated = await client.with_exact_pairs()
            result = await self.call(make_bridge(negotiated), [alternative.pair])
            self.assertEqual(result.choices[0].message.content, alternative.backend_id)
            self.assertEqual(result._hidden_params.get("model_id"), "fake-alternate")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
