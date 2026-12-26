"""End-to-end pinned SDK, actual CLI and local OpenAI-compatible HTTP providers."""
from __future__ import annotations

import asyncio
import importlib.util
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path

from test_bridge import KEY, MODEL
from bridge import AuthorizationScope, LiteLLMBridge, Route, SidecarClient
from local_mock import FLEET_PATH, MOCK_KEY, LocalProvider, SidecarProcess

PRIMARY = Route("fixture-chat", "local-primary", "openai/gpt-4o-mini")
ALT = Route("fixture-chat", "local-alternate", "openai/gpt-4o")
DENIED = Route("fixture-chat", "local-denied", "openai/gpt-4.1-mini")
SYSTEM = "synthetic stable system prefix " * 400

# Before LiteLLM import: no remote model-cost discovery/telemetry. The only
# intended provider requests in this smoke are to the local mock endpoints.
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
os.environ["LITELLM_OFFLINE_MODE"] = "True"
os.environ["LITELLM_TELEMETRY_GROUPS"] = ""
os.environ["LITELLM_LOG"] = "ERROR"


@unittest.skipUnless(importlib.util.find_spec("litellm"), "install pinned SDK for loopback integration")
class LoopbackGateway(unittest.IsolatedAsyncioTestCase):
    async def test_configured_cli_multiturn_stream_and_explicit_fallback(self):
        with ExitStack() as stack:
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            primary = stack.enter_context(LocalProvider(PRIMARY.backend_id))
            alternate = stack.enter_context(LocalProvider(ALT.backend_id))
            denied = stack.enter_context(LocalProvider(DENIED.backend_id))
            sidecar = stack.enter_context(SidecarProcess(FLEET_PATH, tmp / "trace.jsonl"))
            routes = [PRIMARY, ALT, DENIED]
            deployments = [
                {"model_name": MODEL,
                 "litellm_params": {
                     "model": route.deployment_model,
                     "api_base": server.api_base, "api_key": MOCK_KEY,
                     "max_retries": 0, "timeout": 5,
                 },
                 "model_info": {"id": "fixture-" + route.backend_id}}
                for route, server in zip(routes, (primary, alternate, denied))
            ]

            client = await SidecarClient(sidecar.endpoint, sidecar.token,
                                         deadline_s=2).with_exact_pairs()
            bridge = LiteLLMBridge(
                virtual_model=MODEL, routes=routes, model_list=deployments,
                sidecar=client, namespace_key=KEY,
            )

            async def call(**kwargs):
                return await asyncio.wait_for(
                    bridge.acompletion(model=MODEL, max_tokens=32, **kwargs),
                    timeout=15,
                )

            def scope(allowed, tenant="tenant-test-a"):
                return AuthorizationScope(tenant, frozenset(r.pair for r in allowed),
                                          "verified-session")

            first_messages = [{"role": "system", "content": SYSTEM},
                              {"role": "user", "content": "synthetic turn one"}]
            first = await call(messages=first_messages, scope=scope([PRIMARY, ALT]))
            self.assertEqual(first.choices[0].message.content,
                             "fixture response from local-primary")
            self.assertEqual(first._hidden_params.get("model_id"), "fixture-local-primary")
            self.assertEqual(len(primary.calls), 1)
            self.assertEqual(primary.calls[0]["model"], "gpt-4o-mini")
            self.assertEqual(alternate.calls, [])
            self.assertEqual(denied.calls, [])

            second_messages = first_messages + [
                {"role": "assistant", "content": first.choices[0].message.content},
                {"role": "user", "content": "synthetic turn two"},
            ]
            stream = await call(messages=second_messages, scope=scope([PRIMARY, ALT]), stream=True)
            async def collect():
                chunks = []
                async for chunk in stream:
                    if chunk.choices and chunk.choices[0].delta.content:
                        chunks.append(chunk.choices[0].delta.content)
                return "".join(chunks)

            self.assertEqual(await asyncio.wait_for(collect(), timeout=10), "fixture response from local-primary")
            self.assertEqual(len(primary.calls), 2)
            self.assertTrue(primary.calls[-1]["stream"])
            # Toy backend-local cache counters only, not real provider cache hits.
            self.assertGreater(primary.calls[-1]["cache_read_tokens"], 0)

            # Same raw session ID but a different authenticated tenant and
            # distinct allowed backend. CLI trace must not share affinity key.
            other = await call(messages=first_messages, scope=scope([ALT], tenant="tenant-test-b"))
            self.assertEqual(other.choices[0].message.content,
                             "fixture response from local-alternate")
            self.assertEqual(other._hidden_params.get("model_id"), "fixture-local-alternate")
            self.assertEqual(alternate.calls[-1]["model"], "gpt-4o")

            # One actual HTTP failure. No unfiltered/provider-crossing retry or
            # bypass is permitted. Host may make a new authorized call only.
            primary.fail_next()
            primary_count, alt_count = len(primary.calls), len(alternate.calls)
            with self.assertRaises(Exception):
                await call(messages=second_messages, scope=scope([PRIMARY, ALT]))
            self.assertEqual(len(primary.calls), primary_count + 1)
            self.assertEqual(primary.calls[-1]["status"], 503)
            self.assertEqual(len(alternate.calls), alt_count)
            self.assertEqual(denied.calls, [])

            # Explicit new host authorization (no implicit bridge fallback).
            retry = await call(messages=second_messages, scope=scope([ALT]))
            self.assertEqual(retry.choices[0].message.content,
                             "fixture response from local-alternate")
            self.assertEqual(retry._hidden_params.get("model_id"), "fixture-local-alternate")
            self.assertEqual(len(alternate.calls), alt_count + 1)
            self.assertEqual(denied.calls, [])

            rows = sidecar.decision_rows()
            self.assertEqual(len(rows), 5)
            self.assertEqual([(r["model_id"], r["backend_id"]) for r in rows], [
                PRIMARY.pair, PRIMARY.pair, ALT.pair, PRIMARY.pair, ALT.pair,
            ])
            key = rows[0]["session_key"]
            self.assertEqual(rows[1]["session_key"], key)
            self.assertNotEqual(rows[2]["session_key"], key)
            self.assertEqual(rows[3]["session_key"], key)
            self.assertEqual(rows[4]["session_key"], key)
            self.assertTrue(rows[1]["reused_session"])
            self.assertEqual(len({r["request_id"] for r in rows}), len(rows))
            self.assertNotIn("verified-session", str(rows))
            self.assertNotIn("tenant-test-a", str(rows))
            self.assertNotIn("synthetic turn one", str(rows))


if __name__ == "__main__":
    unittest.main()
