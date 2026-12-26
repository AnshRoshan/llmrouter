"""Controlled v2: actual pinned SDK, actual CLI, loopback providers only."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx

from test_bridge import KEY, MODEL, response
from test_loopback_gateway import PRIMARY, ALT, DENIED, SYSTEM
from bridge import AuthorizationScope, LiteLLMBridge, RoutingDenied, RoutingUnavailable, SidecarClient
from local_mock import FLEET_PATH, MOCK_KEY, LocalProvider, SidecarProcess

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
os.environ["LITELLM_OFFLINE_MODE"] = "True"
os.environ["LITELLM_TELEMETRY_GROUPS"] = ""
os.environ["LITELLM_LOG"] = "ERROR"

CAPS = ["allowed_pairs_v1", "outcomes_v2", "outcomes_final_v2"]
SECRET = "private-fixture-prompt-and-host-session-marker"
MESSAGES = [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": SECRET}]


class LoseAcknowledgement:
    """Forward to actual loopback CLI, lose selected responses after commit."""
    def __init__(self):
        self.lose = {"/feedback/v2", "/feedback/v2/final"}
        self.receipts = []

    async def __call__(self, request):
        # Separate real HTTP hop; no outside host, redirect, or proxy.
        assert request.url.host == "127.0.0.1"
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            result = await client.request(request.method, request.url, content=request.content,
                                          headers=request.headers)
        if request.url.path in ("/feedback/v2", "/feedback/v2/final"):
            self.receipts.append((request.url.path, request.content, result.json()))
            if request.url.path in self.lose:
                self.lose.remove(request.url.path)
                raise httpx.ReadTimeout("synthetic lost receipt", request=request)
        return response(result.content, status=result.status_code, headers=result.headers)


@unittest.skipUnless(importlib.util.find_spec("litellm"), "install pinned SDK")
class OutcomeLoopback(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _rows(sidecar):
        return [json.loads(line) for line in sidecar.trace_path.read_text().splitlines()]

    async def test_real_sdk_v2_host_delivery_failure_cancel_and_receipt_replay(self):
        with ExitStack() as stack:
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            primary = stack.enter_context(LocalProvider(PRIMARY.backend_id))
            alternate = stack.enter_context(LocalProvider(ALT.backend_id))
            denied = stack.enter_context(LocalProvider(DENIED.backend_id))
            sidecar = stack.enter_context(SidecarProcess(FLEET_PATH, tmp / "trace.jsonl",
                                                        outcomes_v2=True))
            lost = LoseAcknowledgement()
            client = await SidecarClient(sidecar.endpoint, sidecar.token, deadline_s=3,
                                          transport=httpx.MockTransport(lost)).with_outcomes_v2()
            routes = [PRIMARY, ALT, DENIED]
            deployments = [
                {"model_name": MODEL, "litellm_params": {
                    "model": route.deployment_model, "api_base": server.api_base,
                    "api_key": MOCK_KEY, "max_retries": 0, "timeout": 5,
                 }, "model_info": {"id": "fixture-" + route.backend_id}}
                for route, server in zip(routes, (primary, alternate, denied))
            ]
            bridge = LiteLLMBridge(virtual_model=MODEL, routes=routes, model_list=deployments,
                                   sidecar=client, namespace_key=KEY)
            def begin(allowed):
                return bridge.begin_v2(model=MODEL, messages=MESSAGES,
                                       scope=AuthorizationScope("tenant-private", frozenset(
                                           r.pair for r in allowed), SECRET), max_tokens=32)

            with self.assertRaises(RoutingDenied):
                await bridge.acompletion(model=MODEL, scope=AuthorizationScope(
                    "tenant-private", frozenset([PRIMARY.pair])), messages=MESSAGES, max_tokens=32)
            c1 = begin([PRIMARY, ALT])
            with self.assertRaises(RoutingDenied):
                await c1.finalize_delivery("succeeded")
            r = await c1.acompletion()
            self.assertEqual(r._hidden_params.get("model_id"), "fixture-local-primary")
            self.assertEqual(r.choices[0].message.content, "fixture response from local-primary")
            self.assertEqual(len(primary.calls), 1)
            self.assertFalse(c1.attempt_recorded)  # CLI accepted, acknowledgement lost
            self.assertFalse(c1.final_recorded)
            self.assertEqual([x["event"] for x in self._rows(sidecar)], ["outcome_plan", "outcome"])
            # Host can request successful attempt acknowledgement before delivery.
            await c1.retry_attempt_receipt()
            self.assertTrue(c1.attempt_recorded)
            self.assertEqual(len(primary.calls), 1)
            # Fixture host actually accepts this exact response for delivery.
            delivered = [r.choices[0].message.content]
            self.assertEqual(delivered, ["fixture response from local-primary"])
            with self.assertRaises(RoutingUnavailable):
                await c1.finalize_delivery("succeeded")
            self.assertFalse(c1.final_recorded)
            await c1.finalize_delivery("succeeded")
            await c1.finalize_delivery("succeeded")
            self.assertTrue(c1.final_recorded)
            for path in ("/feedback/v2", "/feedback/v2/final"):
                pair = [x for x in lost.receipts if x[0] == path]
                self.assertEqual(len(pair), 2)
                self.assertEqual(pair[0][1], pair[1][1])
                self.assertFalse(pair[0][2]["replayed"])
                self.assertTrue(pair[1][2]["replayed"])
            with self.assertRaises(RoutingDenied):
                await c1.acompletion()
            with self.assertRaises(RoutingDenied):
                await c1.finalize_delivery("failed")

            # Separate actual SDK success which the trusted host cannot deliver.
            c2 = begin([PRIMARY])
            await c2.acompletion()
            await c2.finalize_delivery("failed")
            # Real SDK call to a provider returning 503: no winner and no
            # fabricated actual attempt attribution from recommendation.
            alternate.fail_next()
            c3 = begin([ALT])
            with self.assertRaises(Exception):
                await c3.acompletion()
            self.assertTrue(c3.final_recorded)
            with self.assertRaises(RoutingDenied):
                await c3.finalize_delivery("succeeded")
            self.assertEqual(len(alternate.calls), 1)
            self.assertEqual(alternate.calls[0]["status"], 503)

            # Cancel after real HTTP request starts, before any response.
            release = alternate.hold_next()
            c4 = begin([ALT])
            task = asyncio.create_task(c4.acompletion())
            try:
                async with asyncio.timeout(10):
                    while len(alternate.calls) < 2:
                        await asyncio.sleep(.02)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
                if not task.done():
                    task.cancel()
            self.assertTrue(c4.final_recorded)
            with self.assertRaises(RoutingDenied):
                await c4.finalize_delivery("succeeded")

            # No permitted configured pair: no plan, upstream, or final.
            rejected = bridge.begin_v2(model=MODEL, messages=MESSAGES, max_tokens=32,
                scope=AuthorizationScope("tenant-private", frozenset([("unknown", "unknown")])))
            with self.assertRaises(Exception):
                await rejected.acompletion()
            with self.assertRaises(RoutingDenied):
                await rejected.finalize_delivery("failed")
            self.assertEqual(denied.calls, [])
            self.assertEqual(len(primary.calls), 2)
            self.assertEqual(len(alternate.calls), 2)

            # Mismatch between actual SDK response attribution and narrowed plan
            # must not be accepted as a succeeded attempt or final winner.
            original = bridge._router.acompletion
            async def mismatch(**kwargs):
                result = await original(**kwargs)
                result._hidden_params["model_id"] = "fixture-local-denied"
                return result
            c5 = begin([PRIMARY])
            with patch.object(bridge._router, "acompletion", side_effect=mismatch):
                with self.assertRaises(RoutingDenied):
                    await c5.acompletion()
            with self.assertRaises(RoutingDenied):
                await c5.finalize_delivery("succeeded")
            self.assertEqual(denied.calls, [])

            rows = self._rows(sidecar)
            plans = [x for x in rows if x["event"] == "outcome_plan"]
            attempts = [x for x in rows if x["event"] == "outcome"]
            finals = [x for x in rows if x["event"] == "outcome_final"]
            self.assertEqual(len(plans), 5)
            self.assertEqual(len(attempts), 2)
            self.assertEqual([x["outcome"] for x in finals],
                             ["succeeded", "failed", "failed", "cancelled", "failed"])
            self.assertEqual(finals[0]["served_attempt_event_id"], attempts[0]["event_id"])
            self.assertEqual(finals[0]["served_attempt_id"], attempts[0]["attempt_id"])
            self.assertEqual(finals[0]["actual"], {"model_id": PRIMARY.model_id,
                                                   "backend_id": PRIMARY.backend_id})
            self.assertEqual(attempts[0]["usage"], {k: primary.calls[0][k] for k in (
                "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")})
            self.assertEqual(attempts[1]["usage"], {k: primary.calls[1][k] for k in (
                "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")})
            self.assertGreater(attempts[1]["usage"]["cache_read_tokens"], 0)
            for final in finals[1:]:
                self.assertNotIn("actual", final)
                self.assertNotIn("served_attempt_id", final)
            self.assertTrue(all(x["learning_applied"] is False for x in attempts + finals))
            self.assertEqual(len({x["request_id"] for x in plans}), 5)
            self.assertNotIn(SECRET, json.dumps(rows))
            self.assertNotIn("tenant-private", json.dumps(rows))
            self.assertNotIn(MOCK_KEY, json.dumps(rows))
            for _, body, _ in lost.receipts:
                self.assertNotIn(SECRET.encode(), body)
                self.assertNotIn(MOCK_KEY.encode(), body)

    async def test_capability_and_unsupported_v2_config_fail_closed(self):
        requests = []
        async def route(req):
            requests.append(req.url.path)
            if req.url.path == "/healthz":
                return response({"ok": True, "capabilities": CAPS})
            return response({"request_id": "bad", "model_id": PRIMARY.model_id,
                             "backend_id": PRIMARY.backend_id,
                             "decision_id": "abc", "session_learning": False,
                             "reused_session": False},
                            headers={"X-LLMRouter-Capabilities": "allowed_pairs_v1,outcomes_v2"})
        with self.assertRaises(ValueError):
            await SidecarClient("http://127.0.0.1:8787/decide").with_outcomes_v2()
        client = await SidecarClient("http://127.0.0.1:8787/decide", "fixture",
                                     transport=httpx.MockTransport(route)).with_outcomes_v2()
        with self.assertRaises(RoutingUnavailable):
            await client._plan_v2({"request_id": "bad"})
        self.assertEqual(requests, ["/healthz", "/decide/v2"])
        for forbidden in ({"mock_response": "123"}, {"max_retries": 1},
                          {"custom_llm_provider": "anthropic"}, {"caching": True}):
            with self.assertRaises(ValueError):
                LiteLLMBridge(virtual_model=MODEL, routes=[PRIMARY],
                    model_list=[{"model_name": MODEL, "model_info": {"id": "fixture"},
                        "litellm_params": {"model": PRIMARY.deployment_model, **forbidden}}],
                    sidecar=client, namespace_key=KEY)

if __name__ == "__main__":
    unittest.main()
