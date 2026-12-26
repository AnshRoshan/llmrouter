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


if __name__ == "__main__":
    unittest.main()
