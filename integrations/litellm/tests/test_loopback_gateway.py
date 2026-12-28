"""End-to-end pinned SDK, actual CLI and local OpenAI-compatible HTTP providers."""
from __future__ import annotations

import asyncio
import importlib.util
import os
import tempfile
import unittest
from contextlib import ExitStack, asynccontextmanager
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
    @asynccontextmanager
    async def gateway(self):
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

            yield call, scope, primary, alternate, denied, sidecar

    async def test_configured_cli_multiturn_stream_and_explicit_fallback(self):
        async with self.gateway() as (call, scope, primary, alternate, denied, sidecar):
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

    async def test_quota_rejection_and_host_restored_eligibility(self):
        await self.check_quota_episode(restore_on=5)

    async def test_retry_hint_does_not_restore_host_eligibility(self):
        # Negative control: the Retry-After: 0 wait has already elapsed, yet A
        # remains excluded for another turn. No sleeps or SDK cooldown edits.
        await self.check_quota_episode(restore_on=6)

    async def check_quota_episode(self, *, restore_on):
        from litellm import RateLimitError

        async with self.gateway() as (call, scope, primary, alternate, denied, sidecar):
            endpoints = {PRIMARY: primary, ALT: alternate, DENIED: denied}
            history = [{"role": "system", "content": SYSTEM}]
            request_ids = set()
            attempts = []

            async def attempt(turn, allowed, expected_status=200):
                before = {r: (ep.arrivals, len(ep.calls)) for r, ep in endpoints.items()}
                row_count = len(sidecar.decision_rows())
                reply = None
                if expected_status == 429:
                    with self.assertRaises(RateLimitError) as caught:
                        await call(messages=history, scope=scope(allowed))
                    self.assertEqual(caught.exception.status_code, 429)
                    self.assertEqual(caught.exception.response.headers.get("Retry-After"), "0")
                else:
                    reply = await call(messages=history, scope=scope(allowed))

                # Independent observations: CLI recommendation vs each endpoint's
                # actual HTTP traffic, including arrivals rejected before logging.
                rows = sidecar.decision_rows()[row_count:]
                self.assertEqual(len(rows), 1)
                selected = (rows[0]["model_id"], rows[0]["backend_id"])
                self.assertNotIn(rows[0]["request_id"], request_ids)
                request_ids.add(rows[0]["request_id"])
                received = []
                for route, ep in endpoints.items():
                    arrivals, start = before[route]
                    new = ep.calls[start:]
                    self.assertEqual(ep.arrivals - arrivals, len(new))
                    received.extend((route, record) for record in new)
                self.assertEqual(len(received), 1)
                actual, record = received[0]
                self.assertIn(actual, allowed)
                self.assertEqual(actual.pair, selected)
                self.assertEqual(record["status"], expected_status)
                self.assertEqual(record["model"], actual.deployment_model.split("/", 1)[1])
                if reply is not None:
                    self.assertEqual(reply._hidden_params.get("model_id"), "fixture-" + actual.backend_id)
                    self.assertEqual(reply.choices[0].message.content, "fixture response from " + actual.backend_id)
                    history.append({"role": "assistant", "content": reply.choices[0].message.content})
                attempts.append((turn, actual, record["status"]))
                return actual

            for turn in range(1, restore_on + 1):
                history.append({"role": "user", "content": f"synthetic quota turn {turn}"})
                if turn == 3:
                    primary.fail_next(429)
                    self.assertEqual(await attempt(turn, (PRIMARY, ALT), 429), PRIMARY)
                    # A new authorized host call for the same logical turn, not
                    # implicit SDK or sidecar failover; only B may be dispatched.
                    await attempt(turn, (ALT,))
                else:
                    await attempt(turn, (ALT,) if 4 <= turn < restore_on else (PRIMARY, ALT))

            self.assertEqual(attempts[:5], [
                (1, PRIMARY, 200), (2, PRIMARY, 200), (3, PRIMARY, 429),
                (3, ALT, 200), (4, ALT, 200),
            ])
            # Do not prescribe A or B after eligibility is restored. Observe the
            # actual pick and demand independently corroborated dispatch instead.
            self.assertEqual(attempts[5:-1], [(t, ALT, 200) for t in range(5, restore_on)])
            self.assertEqual(len(attempts), restore_on + 1)
            self.assertEqual([t for t, _, status in attempts if status == 200],
                             list(range(1, restore_on + 1)))
            self.assertEqual(denied.arrivals, 0)
            if os.environ.get("LLMROUTER_PRINT_QUOTA_TRACE") == "1":
                # Only fixture labels and independently matched HTTP statuses.
                ledger = ", ".join(f"t{n} {r.backend_id}:{s}" for n, r, s in attempts)
                print(f"quota loopback (host restores A+B on turn {restore_on}): {ledger}")

    async def test_close_stream_after_first_text_then_send_normal_request(self):
        async with self.gateway() as (call, scope, primary, alternate, denied, _):
            messages = [{"role": "user", "content": "synthetic early close"}]
            allowed = scope([PRIMARY, ALT])
            expected = "fixture response from local-primary"

            def check_dispatches(streams):
                self.assertEqual([c["stream"] for c in primary.calls], streams)
                self.assertEqual(primary.arrivals, len(streams))
                self.assertEqual(alternate.arrivals, 0)
                self.assertEqual(denied.arrivals, 0)

            async def first_text(stream):
                async for chunk in stream:
                    if chunk.choices and chunk.choices[0].delta.content:
                        return chunk.choices[0].delta.content
                self.fail("stream ended before the first text delta")

            paused, release = primary.hold_next_stream()
            try:
                stream = await call(messages=messages, scope=allowed, stream=True)
                try:
                    text = await asyncio.wait_for(first_text(stream), timeout=5)
                    self.assertTrue(expected.startswith(text))
                    self.assertNotEqual(text, expected)
                    self.assertTrue(await asyncio.to_thread(paused.wait, 2),
                                    "provider did not pause after the first text delta")
                finally:
                    await asyncio.wait_for(stream.aclose(), timeout=2)
                with self.assertRaises(StopAsyncIteration):
                    await asyncio.wait_for(anext(stream), timeout=2)
                self.assertTrue(paused.is_set(), "provider finished before host close")
                check_dispatches([True])
            finally:
                release.set()

            reply = await call(messages=messages, scope=allowed)
            self.assertEqual(reply.choices[0].message.content, expected)
            check_dispatches([True, False])


if __name__ == "__main__":
    unittest.main()
