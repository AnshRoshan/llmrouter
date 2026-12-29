"""Synthetic timing-seam proof, not a production sampler or latency benchmark."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass, replace
import importlib.util
import ipaddress
import json
from pathlib import Path
import socket
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from test_bridge import KEY, MODEL
from bridge import AuthorizationScope, LiteLLMBridge, RoutingDenied, SidecarClient, _opaque
from local_mock import FLEET_PATH, MOCK_KEY, LocalProvider, SidecarProcess
from test_loopback_gateway import ALT, DENIED, PRIMARY
from test_outcomes_v2 import LoseAcknowledgement

# The imported loopback helpers set the SDK's offline/local-cost-map flags
# before its import. All provider URLs below are literal, ephemeral loopback.
SCOPE = _opaque(KEY, "timing-proof", "tenant-fixture")
SOURCE = "fixture-host"
EPOCH = "fixture-process-1"
COHORT = "fixed-buffered-chat-v1"
PAIRS = frozenset((PRIMARY.pair, ALT.pair))
MESSAGES = [{"role": "user", "content": "invented test input"}]


@dataclass(frozen=True)
class Sample:
    attempt_id: str
    pair: tuple[str, str]
    started_ns: int
    completed_ns: int
    scope: str = SCOPE
    epoch: str = EPOCH
    cohort: str = COHORT

    @property
    def completion_ms(self):
        return self.completed_ns // 1_000_000

    @property
    def elapsed_ms(self):
        return (self.completed_ns - self.started_ns) // 1_000_000


class FixtureLedger:
    """Only for this bounded test. No collection service or shared state."""
    def __init__(self):
        self.samples: dict[str, Sample] = {}

    def record(self, sample):
        if (sample.pair not in PAIRS or (sample.scope, sample.epoch, sample.cohort) != (SCOPE, EPOCH, COHORT)
                or not isinstance(sample.attempt_id, str) or not sample.attempt_id
                or type(sample.started_ns) is not int or type(sample.completed_ns) is not int
                or not 0 <= sample.started_ns <= sample.completed_ns or sample.elapsed_ms > 3_600_000):
            raise ValueError("incomparable fixture sample")
        previous = self.samples.get(sample.attempt_id)
        if previous is not None:
            if sample != previous:
                raise ValueError("conflicting fixture sample")
            return False
        if len(self.samples) >= 32:
            raise ValueError("fixture sample cap")
        self.samples[sample.attempt_id] = sample
        return True

    def snapshot(self, start, end, now, pairs=PAIRS, *, scope=SCOPE, epoch=EPOCH, cohort=COHORT):
        # A common completion window [start,end), not a last
        # fetch or receipt time; all currently eligible pairs must be covered.
        if (scope, epoch, cohort) != (SCOPE, EPOCH, COHORT):
            return None
        if (not pairs or not pairs <= PAIRS or not 0 <= start < end <= now
                or end - start > 60_000 or now - end >= 1000):
            return None
        rows = []
        for model, backend in sorted(pairs):
            elapsed = sorted(s.elapsed_ms for s in self.samples.values()
                             if s.pair == (model, backend) and start <= s.completion_ms < end)
            if len(elapsed) < 2:
                return None
            rows.append({"model_id": model, "backend_id": backend, "sample_count": len(elapsed),
                         # nearest-rank p50; integer milliseconds floored
                         # from the original duration, not from two rounded times.
                         "p50_ms": elapsed[(len(elapsed) - 1) // 2]})
        return {"version": 1, "metric": "successful_completed_exact_pair_attempt_p50_ms",
                "scope_ref": SCOPE, "frame_ref": _opaque(KEY, "fixture-new-frame", "preview"),
                "source_ref": SOURCE, "source_epoch": EPOCH, "cohort_ref": COHORT,
                "window_start_ms": start, "window_end_ms": end, "accepted_at_ms": now, "rows": rows}


def deny_nonloopback(stack):
    """Guard Python DNS/connect calls; also run the local proof in a loopback-only namespace."""
    attempts = []
    getaddrinfo = socket.getaddrinfo
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def verify(host):
        try:
            allowed = ipaddress.ip_address(host).is_loopback
        except (ValueError, TypeError):
            allowed = False
        if not allowed:
            attempts.append("non-loopback")
            raise OSError("fixture allows literal loopback only")

    def addresses(host, *args, **kwargs):
        verify(host)
        return getaddrinfo(host, *args, **kwargs)

    def guarded(method):
        def invoke(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                verify(address[0])
            return method(sock, address)
        return invoke

    stack.enter_context(patch.object(socket, "getaddrinfo", addresses))
    stack.enter_context(patch.object(socket.socket, "connect", guarded(connect)))
    stack.enter_context(patch.object(socket.socket, "connect_ex", guarded(connect_ex)))
    return attempts


@unittest.skipUnless(importlib.util.find_spec("litellm"), "install pinned SDK")
class TimingSeamProof(unittest.IsolatedAsyncioTestCase):
    async def test_single_attempt_timing_and_comparable_completion_window(self):
        with ExitStack() as stack:
            network_attempts = deny_nonloopback(stack)
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            routes = (PRIMARY, ALT, DENIED)
            providers = {r.pair: stack.enter_context(LocalProvider(r.backend_id)) for r in routes}
            sidecar = stack.enter_context(SidecarProcess(FLEET_PATH, tmp / "trace.jsonl", outcomes_v2=True))
            lost = LoseAcknowledgement()
            lost.lose = {"/feedback/v2"}
            client = await SidecarClient(sidecar.endpoint, sidecar.token, deadline_s=5,
                                          transport=httpx.MockTransport(lost)).with_outcomes_v2()
            import litellm
            from litellm.litellm_core_utils.hidden_params import get_hidden_params

            session = httpx.AsyncClient(follow_redirects=False, trust_env=False)
            self.addAsyncCleanup(session.aclose)
            stack.enter_context(patch.object(litellm, "aclient_session", session))
            bridge = LiteLLMBridge(virtual_model=MODEL, routes=routes,
                model_list=[{"model_name": MODEL, "litellm_params": {
                    "model": r.deployment_model, "api_base": providers[r.pair].api_base,
                    "api_key": MOCK_KEY, "max_retries": 0, "timeout": 5},
                    "model_info": {"id": "fixture-" + r.backend_id}} for r in routes],
                sidecar=client, namespace_key=KEY, trusted_redirect_free_endpoints=True,
                openai_usage_compatible=True)
            ledger = FixtureLedger()
            real_invoke = bridge._invoke

            def begin(pair, tenant="tenant-fixture"):
                # Both endpoints are pre-authorized by this invented operator;
                # singletons force observations without changing cohort shape.
                return bridge.begin_v2(model=MODEL, messages=MESSAGES, max_tokens=32,
                    scope=AuthorizationScope(tenant, frozenset([pair])))

            async def timed(call):
                spans = []

                async def measured(*args, **kwargs):
                    started = time.monotonic_ns()
                    result = await real_invoke(*args, **kwargs)
                    spans.append((started, time.monotonic_ns()))
                    return result

                # Wrap only the fixture's actual SDK dispatch boundary, not
                # provider transport or receipt uploads. The real OutcomeCall
                # must validate the response before we accept any timing.
                with patch.object(bridge, "_invoke", side_effect=measured):
                    result = await call.acompletion()
                self.assertEqual(len(spans), 1)
                event = json.loads(call._attempt_bytes)
                self.assertEqual(event["outcome"], "succeeded")
                actual = (event["actual"]["model_id"], event["actual"]["backend_id"])
                hidden = get_hidden_params(result)
                self.assertEqual(hidden["model_id"], "fixture-" + actual[1])
                self.assertIn(actual, call._call.scope.allowed_pairs)
                self.assertEqual(event["attempt_id"], call._attempt_id)
                # Bind the trusted host scope, never a field supplied by
                # the provider or the observation itself.
                scope_ref = _opaque(KEY, "timing-proof", call._call.scope.tenant_id)
                sample = Sample(event["attempt_id"], actual, *spans[0], scope=scope_ref)
                self.assertTrue(ledger.record(sample))
                return sample

            async def held_success(route, delay, *, fail_delivery=False):
                provider = providers[route.pair]
                prior = {pair: p.arrivals for pair, p in providers.items()}
                release = provider.hold_next()
                call = begin(route.pair)
                task = asyncio.create_task(timed(call))
                try:
                    async with asyncio.timeout(15):
                        while len(provider.calls) < prior[route.pair] + 1:
                            if task.done():
                                await task
                            await asyncio.sleep(.005)
                        gate_start = time.monotonic_ns()
                        await asyncio.sleep(delay)
                        gate_end = time.monotonic_ns()
                        release.set()
                        sample = await task
                finally:
                    release.set()
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                # Independent server-arrival/gate evidence brackets only a
                # portion of the host invocation; do not assert a speedup or
                # fixed wall-clock median on loaded CI infrastructure.
                self.assertLessEqual(sample.started_ns, gate_start)
                self.assertLessEqual(gate_start, gate_end)
                self.assertLessEqual(gate_end, sample.completed_ns)
                self.assertEqual(sample.pair, route.pair)
                self.assertEqual(provider.calls[-1]["model"], route.deployment_model.split("/", 1)[1])
                self.assertEqual(provider.calls[-1]["status"], 200)
                self.assertEqual({p: v.arrivals - prior[p] for p, v in providers.items()},
                                 {p: int(p == route.pair) for p in providers})
                # Receipt retries use the immutable attempt event; neither
                # replay nor host non-delivery changes a completed attempt.
                await call.retry_attempt_receipt()
                self.assertFalse(ledger.record(sample))
                await call.finalize_delivery("failed" if fail_delivery else "succeeded")
                with self.assertRaises(RoutingDenied):
                    await timed(call)
                # Check again after every receipt/replay/finalization and
                # the one-shot refusal, not merely before those operations.
                self.assertEqual({p: v.arrivals - prior[p] for p, v in providers.items()},
                                 {p: int(p == route.pair) for p in providers})
                return sample

            a1 = await held_success(PRIMARY, .025, fail_delivery=True)
            start = a1.completion_ms
            self.assertIsNone(ledger.snapshot(start, start + 1, start + 1))  # cold B; one A
            a2 = await held_success(PRIMARY, .025)
            self.assertIsNone(ledger.snapshot(start, a2.completion_ms + 1, a2.completion_ms + 1))
            b1 = await held_success(ALT, .075)
            self.assertIsNone(ledger.snapshot(start, b1.completion_ms + 1, b1.completion_ms + 1))
            b2 = await held_success(ALT, .075)
            end = b2.completion_ms + 1
            snapshot = ledger.snapshot(start, end, end)
            self.assertIsNotNone(snapshot)
            by_pair = {(r["model_id"], r["backend_id"]): r for r in snapshot["rows"]}
            for pair, values in ((PRIMARY.pair, (a1, a2)), (ALT.pair, (b1, b2))):
                self.assertEqual(by_pair[pair]["sample_count"], 2)
                # Independent two-element nearest-rank p50 oracle.
                self.assertEqual(by_pair[pair]["p50_ms"],
                                 min((v.completed_ns - v.started_ns) // 1_000_000 for v in values))
            self.assertIsNone(ledger.snapshot(start + 1, end, end))  # excludes a1 by completion
            self.assertIsNone(ledger.snapshot(start, end - 1, end))  # right endpoint excludes b2
            self.assertEqual(ledger.snapshot(start, end, end + 999)["rows"], snapshot["rows"])
            self.assertIsNone(ledger.snapshot(start, end, end + 1000))
            self.assertIsNone(ledger.snapshot(start, end, end, epoch="restart"))
            self.assertIsNone(ledger.snapshot(start, end, end, scope="other-tenant"))
            self.assertIsNone(ledger.snapshot(start, end, end, cohort="other-shape"))
            self.assertIsNone(ledger.snapshot(start, end, end, pairs=PAIRS | {DENIED.pair}))
            for invalid in (replace(a1, pair=DENIED.pair), replace(a1, scope="other"),
                            replace(a1, epoch="restart"), replace(a1, cohort="other"),
                            replace(a1, completed_ns=a1.started_ns - 1),
                            replace(a1, completed_ns=a1.completed_ns + 1)):
                with self.assertRaises(ValueError):
                    ledger.record(invalid)

            # Denied and provider errors never count, even with real attempts.
            denied_before = providers[DENIED.pair].arrivals
            all_before = sum(p.arrivals for p in providers.values())
            with self.assertRaises(RoutingDenied):
                await timed(begin(("unknown", "unknown")))
            self.assertEqual(sum(p.arrivals for p in providers.values()), all_before)
            providers[ALT.pair].fail_next()
            before_error = {pair: p.arrivals for pair, p in providers.items()}
            with self.assertRaises((litellm.exceptions.ServiceUnavailableError,
                                    litellm.exceptions.InternalServerError)) as provider_error:
                await timed(begin(ALT.pair))
            self.assertEqual(provider_error.exception.status_code, 503)
            self.assertEqual(providers[ALT.pair].calls[-1]["status"], 503)
            self.assertEqual({pair: p.arrivals - before_error[pair] for pair, p in providers.items()},
                             {pair: int(pair == ALT.pair) for pair in providers})

            # Real cancellation after arrival and before the buffered result.
            provider = providers[ALT.pair]
            before = len(provider.calls)
            release = provider.hold_next()
            cancelled = begin(ALT.pair)
            task = asyncio.create_task(timed(cancelled))
            try:
                async with asyncio.timeout(15):
                    while len(provider.calls) == before:
                        if task.done():
                            await task
                        await asyncio.sleep(.005)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

            # Deliberately corrupt the real SDK's returned attribution only
            # after a real local response. The actual validator must reject.
            original = bridge._router.acompletion
            for control in ("other-deployment", "retry", "fallback", "cache"):
                async def corrupt(**kwargs):
                    result = await original(**kwargs)
                    hidden = get_hidden_params(result)
                    if control == "other-deployment":
                        hidden["model_id"] = "fixture-" + DENIED.backend_id
                    elif control == "cache":
                        hidden["cache_hit"] = True
                    else:
                        header = "x-litellm-attempted-retries" if control == "retry" else "x-litellm-attempted-fallbacks"
                        hidden["additional_headers"][header] = 1
                    return result
                with patch.object(bridge._router, "acompletion", side_effect=corrupt):
                    with self.assertRaises(RoutingDenied):
                        await timed(begin(PRIMARY.pair))
            self.assertEqual(providers[DENIED.pair].arrivals, denied_before)
            # A valid actual attempt in another authenticated scope still
            # cannot enter this scope's ledger, even on an identical route.
            foreign = begin(PRIMARY.pair, "another-tenant-fixture")
            with self.assertRaisesRegex(ValueError, "incomparable fixture sample"):
                await timed(foreign)
            await foreign.finalize_delivery("failed")
            self.assertEqual(len(ledger.samples), 4)
            self.assertEqual(ledger.snapshot(start, end, end), snapshot)
            rows = [json.loads(line) for line in sidecar.trace_path.read_text().splitlines()]
            attempts = [r for r in rows if r["event"] == "outcome"]
            self.assertCountEqual([r["attempt_id"] for r in attempts], [*ledger.samples, foreign._attempt_id])
            replay = [(body, ack) for path, body, ack in lost.receipts
                      if path == "/feedback/v2" and json.loads(body)["attempt_id"] == a1.attempt_id]
            self.assertEqual(len(replay), 2)
            self.assertEqual(replay[0][0], replay[1][0])
            self.assertEqual([ack["replayed"] for _, ack in replay], [False, True])
            finals = [r for r in rows if r["event"] == "outcome_final"]
            self.assertEqual(finals[0]["outcome"], "failed")
            self.assertNotIn("served_attempt_id", finals[0])
            self.assertEqual(sum(r["outcome"] == "succeeded" for r in finals), 3)
            self.assertEqual(network_attempts, [])
