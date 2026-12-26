"""Actual private-affinity CLI + pinned SDK smoke; no simulated learning."""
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

PLAN = "/decide/v2/affinity"
ATTEMPT = "/feedback/v2/affinity"
FINAL = "/feedback/v2/affinity/final"
PRIVATE = "verified-host-session-private-fixture"


class RealReceiptTap:
    """Relay test traffic to actual loopback CLI; never invent plan/receipt."""
    def __init__(self):
        self.plans = []
        self.receipts = []
        self.lose_next_final = False

    async def __call__(self, request):
        assert request.url.host == "127.0.0.1"
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            result = await client.request(request.method, request.url, content=request.content,
                                          headers=request.headers)
        if result.status_code == 200 and request.url.path == PLAN:
            plan = result.json()
            # Keep only testing metadata, never raw prompt text or session ref.
            self.plans.append({k: plan[k] for k in ("model_id", "backend_id",
                                                   "reused_session", "candidates")})
        if result.status_code == 200 and request.url.path in (ATTEMPT, FINAL):
            self.receipts.append((request.url.path, request.content, result.json()))
            if request.url.path == FINAL and self.lose_next_final:
                self.lose_next_final = False
                raise httpx.ReadTimeout("synthetic lost final receipt", request=request)
        return response(result.content, status=result.status_code, headers=result.headers)


@unittest.skipUnless(importlib.util.find_spec("litellm"), "install pinned SDK")
class AffinityLoopback(unittest.IsolatedAsyncioTestCase):
    async def test_authoritative_bootstrap_ewma_replay_and_rejected_generations(self):
        # The pinned SDK may cold-start under shared CI CPU load. Reserve a
        # bounded but realistic pending interval before testing expiry.
        flags = ("--authoritative-affinity-v2", "--identity-scheme", "canonical-v2",
                 "--identity-namespace", "fixture-tenant-pool",
                 "--affinity-pending-ttl-s", "20",
                 "--affinity-decision-ttl-s", "90",
                 "--affinity-session-ttl-s", "120")
        with ExitStack() as stack:
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            primary = stack.enter_context(LocalProvider(PRIMARY.backend_id))
            alternate = stack.enter_context(LocalProvider(ALT.backend_id))
            denied = stack.enter_context(LocalProvider(DENIED.backend_id))
            sidecar = stack.enter_context(SidecarProcess(FLEET_PATH, tmp / "trace.jsonl",
                                                        extra_flags=flags))
            tap = RealReceiptTap()
            client = await SidecarClient(sidecar.endpoint, sidecar.token, deadline_s=5,
                                         transport=httpx.MockTransport(tap)).with_affinity_v2()
            import litellm
            sdk_session = httpx.AsyncClient(follow_redirects=False, trust_env=False)
            self.addAsyncCleanup(sdk_session.aclose)
            stack.enter_context(patch.object(litellm, "aclient_session", sdk_session))
            routes = [PRIMARY, ALT, DENIED]
            deployments = [
                {"model_name": MODEL, "litellm_params": {
                    "model": route.deployment_model, "api_base": provider.api_base,
                    "api_key": MOCK_KEY, "max_retries": 0, "timeout": 5,
                }, "model_info": {"id": "fixture-" + route.backend_id}}
                for route, provider in zip(routes, (primary, alternate, denied))
            ]
            bridge = LiteLLMBridge(virtual_model=MODEL, routes=routes, model_list=deployments,
                                   sidecar=client, namespace_key=KEY,
                                   trusted_redirect_free_endpoints=True, openai_usage_compatible=True)
            history = [{"role": "system", "content": SYSTEM},
                       {"role": "user", "content": "synthetic first turn"}]

            def begin(allowed=(PRIMARY, ALT), tenant="tenant-a", session=PRIVATE, messages=None):
                return bridge.begin_affinity_v2(model=MODEL, max_tokens=32,
                    messages=history if messages is None else messages,
                    scope=AuthorizationScope(tenant, frozenset(r.pair for r in allowed), session))

            def append(result):
                history.extend([{"role": "assistant", "content": result.choices[0].message.content},
                                {"role": "user", "content": "synthetic continuation"}])

            def planned_affinity(pair=PRIMARY.pair):
                rows = [r for r in tap.plans[-1]["candidates"]
                        if (r["model_id"], r["backend_id"]) == pair]
                self.assertEqual(len(rows), 1)
                return rows[0]["affinity"]

            def receipt(call, status, applied=False, recorded=False, created=False):
                value = call.affinity_final_receipt
                self.assertIsNotNone(value)
                self.assertEqual(value["status"], status)
                self.assertEqual(value["learning_applied"], applied)
                self.assertEqual(value["turn_recorded"], recorded)
                self.assertEqual(value["session_created"], created)

            with self.assertRaises(RoutingDenied):
                begin(session=None)
            with self.assertRaises(RoutingDenied):
                bridge.begin_v2(model=MODEL, scope=AuthorizationScope("tenant-a",
                    frozenset([PRIMARY.pair]), PRIVATE), messages=history, max_tokens=32)

            first = begin()
            r1 = await first.acompletion()
            self.assertFalse(first.affinity_reused_session)
            self.assertEqual(r1._hidden_params.get("model_id"), "fixture-local-primary")
            self.assertIsNone(first.affinity_final_receipt)  # plan + attempt != learning
            self.assertEqual(planned_affinity(), 0.0)
            # Trusted fixture application accepts this actual result for delivery.
            await first.finalize_delivery("succeeded")
            receipt(first, "bootstrapped", applied=True, recorded=True, created=True)
            append(r1)

            second = begin()
            r2 = await second.acompletion()
            self.assertTrue(second.affinity_reused_session)
            self.assertEqual(r2._hidden_params.get("model_id"), "fixture-local-primary")
            self.assertGreater(primary.calls[1]["cache_read_tokens"], 0)
            tap.lose_next_final = True
            with self.assertRaises(RoutingUnavailable):
                await second.finalize_delivery("succeeded")
            original = tap.receipts[-1]
            self.assertEqual(original[2]["status"], "recorded")
            self.assertTrue(original[2]["turn_recorded"])
            await second.finalize_delivery("succeeded")
            receipt(second, "replayed")
            self.assertEqual(tap.receipts[-1][1], original[1])
            self.assertEqual(len(primary.calls), 2)
            append(r2)

            # A pinned candidate's warm affinity must reflect the two actual
            # acknowledged cache observations, not a duplicated replay. The
            # provider fixture uses word counts, with disjoint input buckets.
            samples = primary.calls[:2]
            hits = [c["cache_read_tokens"] /
                    (c["input_tokens"] + c["cache_read_tokens"]) for c in samples]
            expected = (.7 * .3 * hits[0] + .3 * hits[1]) / (.7 * .3 + .3)
            third = begin()
            await third.acompletion()
            self.assertTrue(third.affinity_reused_session)
            self.assertAlmostEqual(planned_affinity(), expected, places=5)
            await third.finalize_delivery("failed")  # upstream success, no downstream delivery
            receipt(third, "not_succeeded")

            # Authorized actual alternate on an existing primary pin must not
            # repin or count usage; the next normal request keeps the pin/rate.
            alternate_call = begin(allowed=(ALT,))
            await alternate_call.acompletion()
            self.assertTrue(alternate_call.affinity_reused_session)
            await alternate_call.finalize_delivery("succeeded")
            receipt(alternate_call, "route_mismatch")
            self.assertEqual(len(alternate.calls), 1)

            # Changed canonical application cannot use the same live session.
            changed = [dict(history[0], content=SYSTEM + " changed controls"), *history[1:]]
            before = len(primary.calls) + len(alternate.calls)
            wrong = begin(messages=changed)
            with self.assertRaises(Exception):
                await wrong.acompletion()
            self.assertEqual(len(primary.calls) + len(alternate.calls), before)

            # Real pending expiry after verified upstream result; no update.
            late = begin()
            await late.acompletion()
            self.assertAlmostEqual(planned_affinity(), expected, places=5)
            await asyncio.sleep(20.3)
            await late.finalize_delivery("succeeded")
            receipt(late, "stale_generation")

            # Real cancellation while provider has received the POST.
            hold = primary.hold_next()
            count = len(primary.calls)
            cancelled = begin()
            task = asyncio.create_task(cancelled.acompletion())
            try:
                async with asyncio.timeout(10):
                    while len(primary.calls) == count:
                        await asyncio.sleep(.02)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                hold.set()
                if not task.done():
                    task.cancel()
            receipt(cancelled, "not_succeeded")
            with self.assertRaises(RoutingDenied):
                await cancelled.finalize_delivery("succeeded")

            after = begin()
            await after.acompletion()
            self.assertTrue(after.affinity_reused_session)
            self.assertAlmostEqual(planned_affinity(), expected, places=5)
            await after.finalize_delivery("failed")
            receipt(after, "not_succeeded")

            # Same raw session string but independently authenticated tenant:
            # a different host HMAC must never see the first tenant's pin.
            other = begin(tenant="tenant-b", allowed=(ALT,))
            await other.acompletion()
            self.assertFalse(other.affinity_reused_session)
            self.assertEqual(planned_affinity(ALT.pair), 0.0)
            await other.finalize_delivery("failed")
            receipt(other, "not_succeeded")
            self.assertEqual(denied.arrivals, 0)

            # Receipt bytes never contain prompts, raw auth/session/tenant IDs.
            for _, body, _ in tap.receipts:
                self.assertNotIn(PRIVATE.encode(), body)
                self.assertNotIn(b"tenant-a", body)
                self.assertNotIn(MOCK_KEY.encode(), body)
            if sidecar.trace_path.exists():
                trace = sidecar.trace_path.read_text()
                self.assertNotIn(PRIVATE, trace)
                self.assertNotIn(SYSTEM, trace)
                self.assertNotIn(MOCK_KEY, trace)


if __name__ == "__main__":
    unittest.main()
