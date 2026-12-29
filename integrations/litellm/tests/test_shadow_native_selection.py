"""#128 pinned SDK selector witness only; no live shadow/canary adapter."""
from __future__ import annotations

import copy
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
GROUP = "llmrouter-shadow-selector-fixture"
IDS = ("shadow-fixture-native", "shadow-fixture-candidate", "shadow-fixture-foreign")
MAX_DIAGNOSTIC_BYTES = 65536


@unittest.skipUnless(importlib.util.find_spec("litellm"), "install pinned requirements.txt for SDK tests")
class ShadowNativeSelection(unittest.TestCase):
    def test_pinned_native_selection_keeps_grant_across_preview_kill_and_failure(self):
        from test_proxy_plugin_boundary import holders, worker_env

        parent_sdk = sys.modules.get("litellm")
        parent_callbacks = sys.modules.get("litellm.router_utils.global_callback_holders")
        parent_costs = copy.deepcopy(parent_sdk.model_cost) if parent_sdk is not None else None
        parent_holders = holders(parent_callbacks)
        parent_env = dict(os.environ)
        with tempfile.TemporaryDirectory(prefix="llmrouter-shadow-selector-") as tmp:
            home = Path(tmp)
            with (home / "stdout").open("wb") as stdout, (home / "stderr").open("wb") as stderr:
                run = subprocess.run([sys.executable, "-IB", str(Path(__file__).resolve()), "--probe"],
                                     env=worker_env(home), stdout=stdout, stderr=stderr,
                                     stdin=subprocess.DEVNULL, timeout=120, check=False)
            def bounded(name):
                with (home / name).open("rb") as stream:
                    data = stream.read(MAX_DIAGNOSTIC_BYTES + 1)
                self.assertLessEqual(len(data), MAX_DIAGNOSTIC_BYTES, "oversized selector diagnostic")
                return data.decode("utf-8", errors="replace")
            stdout, stderr = bounded("stdout"), bounded("stderr")
        self.assertEqual(run.returncode, 0, stderr[-4096:] + stdout[-4096:])
        self.assertEqual(json.loads(stdout.splitlines()[-1]), {
            "native_mock_ids": [IDS[0], IDS[0], IDS[0], None, None, None, IDS[1], IDS[2]],
            "completed_previews": 3, "manufactured_failures": 2, "retired": 8,
            "network_calls": 0, "live_state_unchanged": True,
        })
        self.assertIs(sys.modules.get("litellm"), parent_sdk)
        self.assertIs(sys.modules.get("litellm.router_utils.global_callback_holders"), parent_callbacks)
        self.assertTrue(dict(os.environ) == parent_env, "parent environment changed")
        if parent_sdk is not None:
            self.assertTrue(parent_sdk.model_cost == parent_costs, "parent cost map changed")
        for after, before in zip(holders(parent_callbacks), parent_holders):
            self.assertLessEqual(after, before, "new routing callback holder in parent")


def run_probe():
    if not __debug__:
        raise RuntimeError("verification must not be disabled")
    import asyncio

    # Run the actual current checkout (including the shared #193 fixture),
    # not another installed router package or an inherited PYTHONPATH.
    sys.path[:0] = [str(ROOT / "llmrouter" / "src"), str(ROOT / "llmrouter" / "tests"),
                    str(ROOT / "integrations" / "litellm"), str(Path(__file__).resolve().parent)]
    guard = AssertionError("mock-only selector must not connect to an endpoint")
    with patch.object(socket.socket, "connect", side_effect=guard) as connect, \
         patch.object(socket.socket, "connect_ex", side_effect=guard) as connect_ex, \
         patch.object(socket, "getaddrinfo", side_effect=guard) as dns:
        # Guard even the optional SDK import. This is an extra in-process
        # check, not a security sandbox for native code or dependencies.
        import litellm
        from litellm.router_utils import global_callback_holders as callback_holders
        from bridge import AuthorizationScope, Route, RoutingDenied
        from llmrouter import IdentityConfig, Router, Usage
        from llmrouter.fleet_config import parse_fleet
        from test_proxy_plugin_boundary import holders
        from test_shadow_rollout_fixture import F, MODEL, req, sampled, snapshot

        if importlib.metadata.version("litellm") != "1.115.1":
            raise RuntimeError("install the pinned LiteLLM SDK")
        A = Route(MODEL, "a-native", "openai/gpt-4o-mini")
        B = Route(MODEL, "a-candidate", "openai/gpt-4o")
        C = Route("synthetic-foreign", "a-native", "openai/gpt-4.1-mini")
        registered = (A, B, C)
        strings = tuple(route.deployment_model for route in registered)
        assert len(set(strings)) == len({route.pair for route in registered}) == 3
        scope = AuthorizationScope("tenant-a", frozenset((A.pair, B.pair)), "shared-session")
        assert sampled(scope.tenant_id, scope.session_id, 5000)
        assert not sampled("tenant-b", scope.session_id, 5000)
        assert C.pair not in scope.allowed_pairs and C.backend_id == A.backend_id
        identity = IdentityConfig("canonical-v2", "synthetic-native-shadow")
        engine = Router(*parse_fleet(F["fleet"]), identity=identity)
        with patch("time.monotonic", return_value=100.0), patch("time.time", return_value=1_000_000.0):
            # Seed real mutable state from invented counters and feedback;
            # there is no provider response or traffic behind these fixtures.
            seed = req(identity, scope.tenant_id, "seed-session", {A.pair}, "invented seed")
            seed_decision = engine.decide(seed)
            engine.note_decision(seed, seed_decision)
            engine.note_usage(seed, Usage(input_tokens=100, output_tokens=20, cache_read_tokens=75,
                                          cache_write_tokens=25, billable_counters_known=True))
            unknown = req(identity, scope.tenant_id, "unpriced-seed", {A.pair}, "invented unknown")
            engine.note_usage(unknown, Usage(billable_counters_known=False))
            engine.report_feedback(seed.session_id, misrouted=False, request=seed, decision=seed_decision)
            engine.backends.health(B.backend_id).record_success(20.0, now=100.0)

        def live_state():
            # Fix only synchronous snapshot clocks, never the SDK event loop.
            with patch("time.monotonic", return_value=100.0), patch("time.time", return_value=1_000_000.0):
                state, raw_health = snapshot(engine)
                # Live coverage and the feedback outbox are not serialized
                # in take_snapshot; unpriced rows can change without changing cost.
                return (state, raw_health, copy.deepcopy(engine._last_decision),
                        copy.deepcopy(engine._feedback_context), engine._live_cost.snapshot(),
                        copy.deepcopy(tuple(engine._feedback)))

        before = live_state()
        assert before[0]["sessions"] and before[1][B.backend_id]["successes"] == 1
        assert before[2] is not None and before[3] is not None
        coverage = before[4]
        assert (coverage["usage_rows"], coverage["priced_rows"], coverage["unpriced_rows"]) == (2, 1, 1)
        assert coverage["available"] is True and coverage["complete"] is False and coverage["subtotal_usd"] > 0
        assert len(before[5]) == 1 and before[5][0]["session_id"] == seed.session_id
        assert before[5][0]["outcome"] == 1 and before[5][0]["model"] == MODEL
        initial_holders = holders(callback_holders)
        assert not set(IDS).intersection(litellm.model_cost)

        class ShadowGrantWitness:
            """Private test plugin, not a supported authorization/rollout API."""
            def __init__(self, mode):
                self.mode = mode
                self.seen, self.narrowed, self.previews = [], [], []
                self.preview_entries = self.synthetic_failures = 0

            def preview(self, allowed):
                self.preview_entries += 1
                if self.mode == "manufactured-failure":
                    raise TimeoutError("invented pre-preview failure, not actual timeout scheduling")
                request = req(identity, scope.tenant_id, scope.session_id, allowed, "first")
                decision = engine.engine.decide_detached(request, None, now=100.0)
                candidates = [(c.model_id, c.backend_id) for c in decision.candidates]
                assert len(candidates) == len(allowed) and set(candidates) == allowed
                assert not decision.reused_session
                self.previews.append((decision.model_id, decision.backend_id))

            async def run(self, context):
                models = tuple(context.candidate_models)
                self.seen.append(models)
                assert models == strings  # pre-native-filter registered list
                # Independently supplied fixture grant; never use preview as
                # authorization or replace grant with its recommended pair.
                allowed = {r.deployment_model: r.pair for r in registered
                           if r.deployment_model in models and r.pair in scope.allowed_pairs}
                if not allowed:
                    raise RoutingDenied("no authorized synthetic candidates")
                context.candidate_models = [model for model in models if model in allowed]
                if self.mode != "killed" and sampled(scope.tenant_id, scope.session_id, 5000):
                    try:
                        self.preview(set(allowed.values()))
                    except TimeoutError:
                        self.synthetic_failures += 1
                self.narrowed.append(tuple(context.candidate_models))
                return context

        class UnfilteredCounterfactual:
            """Only establishes that C is selectable if no grant is applied."""
            def __init__(self):
                self.seen = []

            async def run(self, context):
                self.seen.append(tuple(context.candidate_models))
                return context

        def deployment(route, fixture_id, blocked):
            return {"model_name": GROUP, "litellm_params": {
                "model": route.deployment_model, "api_key": "synthetic-only-key",
                "api_base": "http://127.0.0.1:9/v1", "mock_response": fixture_id,
            }, "model_info": {"id": fixture_id, "blocked": blocked}}

        async def run_cases():
            observed, completed, failures, retired = [], 0, 0, 0
            cases = [
                ("shadow", False, True, IDS[0]),
                ("killed", False, True, IDS[0]),
                ("manufactured-failure", False, True, IDS[0]),
                ("shadow", True, True, None),
                ("manufactured-failure", True, True, None),
                ("killed", True, True, None),
                ("shadow", True, False, IDS[1]),
                ("unfiltered-counterfactual", True, True, IDS[2]),
            ]
            for mode, blocked_a, blocked_b, expected in cases:
                # Foreign C is unblocked in every case. With A and B blocked,
                # the last isolated no-grant control proves C really can win.
                entries = [deployment(r, i, blocked) for r, i, blocked in
                           zip(registered, IDS, (blocked_a, blocked_b, False))]
                plugin = (UnfilteredCounterfactual() if mode == "unfiltered-counterfactual"
                          else ShadowGrantWitness(mode))
                router = None
                try:
                    router = litellm.Router(model_list=entries, plugins=[plugin], routing_strategy="simple-shuffle",
                        enable_pre_call_checks=True, num_retries=0, max_fallbacks=0, cache_responses=False,
                        fallbacks=[], default_fallbacks=[], context_window_fallbacks=[], content_policy_fallbacks=[])
                    try:
                        result = await router.acompletion(model=GROUP, messages=[
                            {"role": "system", "content": "invented control"},
                            {"role": "user", "content": "first"}], max_tokens=8)
                    except ValueError as exc:
                        assert expected is None and "No deployments left after routing-plugin filtering" in str(exc)
                        observed.append(None)
                    else:
                        assert expected is not None and result._hidden_params.get("model_id") == expected
                        assert result.choices[0].message.role == "assistant"
                        assert result.choices[0].message.content == expected
                        observed.append(expected)
                finally:
                    if router is not None:
                        router.retire()
                        retired += 1
                    for fixture_id in IDS:
                        litellm.model_cost.pop(fixture_id, None)
                    assert not set(IDS).intersection(litellm.model_cost)
                    for after, initial in zip(holders(callback_holders), initial_holders):
                        assert after <= initial, "router retirement left a callback holder"
                if mode == "unfiltered-counterfactual":
                    assert plugin.seen == [strings]
                else:
                    assert plugin.seen == [strings]
                    assert plugin.narrowed == [(A.deployment_model, B.deployment_model)]
                    assert plugin.preview_entries == int(mode != "killed")
                    assert plugin.previews == ([B.pair] if mode == "shadow" else [])
                    assert plugin.synthetic_failures == int(mode == "manufactured-failure")
                    completed += len(plugin.previews)
                    failures += plugin.synthetic_failures
                assert live_state() == before
            return {"native_mock_ids": observed, "completed_previews": completed,
                    "manufactured_failures": failures, "retired": retired,
                    "network_calls": 0, "live_state_unchanged": True}

        evidence = asyncio.run(run_cases())
        connect.assert_not_called()
        connect_ex.assert_not_called()
        dns.assert_not_called()
        print(json.dumps(evidence))
        return 0


if __name__ == "__main__":
    if sys.argv[1:] != ["--probe"]:
        raise SystemExit("Run this fixture via unittest discovery")
    raise SystemExit(run_probe())
