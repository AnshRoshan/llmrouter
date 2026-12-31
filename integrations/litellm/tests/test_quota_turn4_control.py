"""Five-turn synthetic post-quota comparison (#123); no real providers or bills."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from importlib.metadata import version
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_bridge import KEY, MODEL
from bridge import AuthorizationScope, LiteLLMBridge, SidecarClient
from local_mock import FLEET_PATH, MOCK_KEY, LocalProvider, SidecarProcess
from test_loopback_gateway import PRIMARY, ALT, DENIED, SYSTEM
from test_latency_timing import deny_nonloopback

LABEL = {PRIMARY: "A", ALT: "B", DENIED: "C"}
FULL = (PRIMARY, ALT)
# These explicitly stipulated units per successful logical response are not
# SDK/token charges. Rejected A is zero only by this synthetic tariff.
TARIFF = {(PRIMARY, 200): 3, (ALT, 200): 2, (PRIMARY, 429): 0}
LEAD_IN = [(1, "A", 200), (2, "A", 200), (3, "A", 429), (3, "B", 200)]


def no_cache(_prefix_id, _prefix_tokens, total_input):
    return dict(input_tokens=total_input, cache_read_tokens=0,
                cache_write_tokens=0, cache_write_1h_tokens=0)


class QuotaTurn4Control(unittest.IsolatedAsyncioTestCase):
    async def episode(self, arm):
        with ExitStack() as stack:
            network_attempts = deny_nonloopback(stack)
            from litellm import RateLimitError
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            fleet = json.loads(FLEET_PATH.read_text(encoding="utf-8"))
            costs = {PRIMARY.backend_id: 3, ALT.backend_id: 2}
            for backend in fleet["backends"]:
                if backend["backend_id"] in costs:
                    backend["cost_factor"] = costs[backend["backend_id"]]
            # More expensive A in the actual router configuration throughout.
            # The receipt ledger uses separate fixed per-success fixture units.
            fleet_path = tmp / "fleet.json"
            fleet_path.write_text(json.dumps(fleet), encoding="utf-8")
            routes = (PRIMARY, ALT, DENIED)
            endpoints = {r: stack.enter_context(LocalProvider(r.backend_id, usage_hook=no_cache))
                         for r in routes}
            sidecar = stack.enter_context(SidecarProcess(fleet_path, tmp / "trace.jsonl"))
            # Observe the exact serialized body at the real transport boundary;
            # forward identical bytes without changing any policy or response.
            # Keep only the synthetic allowed pair IDs and opaque request ID.
            wire_decisions = []
            send_json = SidecarClient._request_json

            async def observe_request(client, method, url, body=None):
                if method == "POST" and url == sidecar.endpoint:
                    self.assertIsInstance(body, bytes)
                    frame = json.loads(body)
                    pairs = tuple((p["model_id"], p["backend_id"])
                                  for p in frame["constraints"]["allowed_pairs"])
                    wire_decisions.append((frame["request_id"], pairs))
                return await send_json(client, method, url, body)

            stack.enter_context(patch.object(SidecarClient, "_request_json", observe_request))
            bridge = LiteLLMBridge(
                virtual_model=MODEL, routes=routes, namespace_key=KEY,
                sidecar=await SidecarClient(sidecar.endpoint, sidecar.token,
                                            deadline_s=3).with_exact_pairs(),
                model_list=[
                    {"model_name": MODEL,
                     "litellm_params": {
                         "model": route.deployment_model,
                         "api_base": endpoints[route].api_base,
                         "api_key": MOCK_KEY, "max_retries": 0, "timeout": 5,
                     },
                     "model_info": {"id": "fixture-" + route.backend_id}}
                    for route in routes
                ],
            )
            history = [{"role": "system", "content": SYSTEM}]
            attempts = []
            session_key = None
            request_ids = set()
            costs_observed = 0

            async def attempt(turn, host_eligible, dispatched_pool, status):
                nonlocal session_key, costs_observed
                self.assertTrue(set(dispatched_pool) <= set(host_eligible))
                scope = AuthorizationScope("fixture-tenant-" + arm,
                                           frozenset(r.pair for r in dispatched_pool),
                                           "fixture-session")
                before = {r: (ep.arrivals, len(ep.calls)) for r, ep in endpoints.items()}
                count = len(sidecar.decision_rows())
                wire_count = len(wire_decisions)
                reply = None
                if status == 429:
                    with self.assertRaises(RateLimitError) as caught:
                        await asyncio.wait_for(bridge.acompletion(
                            model=MODEL, max_tokens=32, messages=history, scope=scope), timeout=15)
                    self.assertEqual(caught.exception.status_code, 429)
                    self.assertEqual(caught.exception.response.headers.get("Retry-After"), "0")
                else:
                    reply = await asyncio.wait_for(bridge.acompletion(
                        model=MODEL, max_tokens=32, messages=history, scope=scope), timeout=15)

                rows = sidecar.decision_rows()[count:]
                self.assertEqual(len(rows), 1)
                row = rows[0]
                sent = wire_decisions[wire_count:]
                self.assertEqual(len(sent), 1)
                emitted_id, emitted_pairs = sent[0]
                self.assertEqual(emitted_id, row["request_id"])
                self.assertEqual(emitted_pairs, tuple(sorted(r.pair for r in dispatched_pool)))
                observed_pool = sorted(LABEL[r] for r in routes if r.pair in emitted_pairs)
                selected = next(r for r in routes if r.pair == (row["model_id"], row["backend_id"]))
                self.assertIn(selected, dispatched_pool)
                self.assertNotIn(row["request_id"], request_ids)
                request_ids.add(row["request_id"])
                self.assertTrue(row["session_key"])
                if session_key is None:
                    session_key = row["session_key"]
                self.assertEqual(row["session_key"], session_key)

                received = []
                for r, ep in endpoints.items():
                    previous_arrivals, previous_calls = before[r]
                    new = ep.calls[previous_calls:]
                    self.assertEqual(ep.arrivals - previous_arrivals, len(new))
                    received.extend((r, record) for record in new)
                self.assertEqual(len(received), 1)
                actual, record = received[0]
                self.assertEqual(selected, actual)
                self.assertEqual(record["status"], status)
                self.assertEqual(record["model"], actual.deployment_model.split("/", 1)[1])
                self.assertEqual(record["cache_read_tokens"], 0)
                self.assertFalse(record["stream"])
                marker = None
                deployment = None
                if reply is not None:
                    marker = reply.choices[0].message.content
                    deployment = reply._hidden_params.get("model_id")
                    self.assertEqual(deployment, "fixture-" + actual.backend_id)
                    self.assertEqual(marker, "fixture response from " + actual.backend_id)
                    history.append({"role": "assistant", "content": marker})
                else:
                    self.assertEqual(status, 429)
                cost = TARIFF[(actual, status)]
                costs_observed += cost
                attempts.append({"turn": turn, "host_eligible": [LABEL[r] for r in host_eligible],
                                 "host_policy_pool": [LABEL[r] for r in dispatched_pool],
                                 "cli_emitted_allowed_pairs": observed_pool,
                                 "cli_selected": LABEL[selected], "arrived_at": LABEL[actual],
                                 "status": status, "client_marker": marker, "sdk_deployment_id": deployment,
                                 "fixture_units": cost,
                                 "scripted_narrowing": host_eligible != dispatched_pool})
                return actual

            for turn in range(1, 6):
                history.append({"role": "user", "content": f"synthetic quota turn {turn}"})
                # Fix the common lead-in by explicit host narrowing; do not
                # claim the unchanged router prefers expensive A initially.
                if turn < 3:
                    self.assertEqual(await attempt(turn, FULL, (PRIMARY,), 200), PRIMARY)
                elif turn == 3:
                    endpoints[PRIMARY].fail_next(429)
                    self.assertEqual(await attempt(turn, FULL, (PRIMARY,), 429), PRIMARY)
                    # A rejected call ends; this is a SEPARATE host-initiated
                    # SDK call, not native LiteLLM fallback.
                    self.assertEqual(await attempt(turn, (ALT,), (ALT,), 200), ALT)
                else:
                    # Reset host eligibility before turn 4. The scripted arms
                    # implement explicit policy narrowing; the baseline passes
                    # full eligibility unchanged through the actual CLI.
                    pool = FULL if arm == "unchanged" else ((ALT,) if arm == "stay" else (PRIMARY,))
                    actual = await attempt(turn, FULL, pool, 200)
                    if arm != "unchanged":
                        self.assertEqual(actual, pool[0])

            compact = [(a["turn"], a["arrived_at"], a["status"]) for a in attempts]
            self.assertEqual(compact[:4], LEAD_IN)
            self.assertEqual(len(attempts), 6)
            self.assertEqual([n for n, _, status in compact if status == 200], [1, 2, 3, 4, 5])
            self.assertEqual(len(request_ids), 6)
            self.assertEqual(len(sidecar.decision_rows()), 6)
            self.assertEqual(len(wire_decisions), 6)
            self.assertEqual(endpoints[DENIED].arrivals, 0)
            self.assertEqual(network_attempts, [])
            return {"arm": arm, "attempts": attempts, "served": [b for _, b, s in compact if s == 200],
                    "logical_turns_served": 5, "physical_attempts": 6,
                    "fixture_total_units": costs_observed,
                    "denied_arrivals": 0, "nonloopback_python_attempts": 0}

    async def test_matched_three_arms(self):
        self.assertEqual(version("litellm"), "1.115.1")
        stay, switch, unchanged = [await self.episode(arm) for arm in ("stay", "switch", "unchanged")]
        self.assertEqual(stay["attempts"][:4], switch["attempts"][:4])
        self.assertEqual(stay["attempts"][:4], unchanged["attempts"][:4])
        self.assertEqual(stay["served"], ["A", "A", "B", "B", "B"])
        self.assertEqual(switch["served"], ["A", "A", "B", "A", "A"])
        self.assertEqual(stay["fixture_total_units"], 12)
        self.assertEqual(switch["fixture_total_units"], 14)
        print("QUOTA_TURN4_CONTROL " + json.dumps([stay, switch, unchanged], sort_keys=True))


if __name__ == "__main__":
    unittest.main()
