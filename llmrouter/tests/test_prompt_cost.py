"""Regression tests for estimated prompt cost and physical cache thresholds."""
from __future__ import annotations

import unittest

from llmrouter import (
    BackendRegistry, BackendSpec, CacheSemantics, Constraints, Message,
    PolicyEngine, PriceCard, PriceRegistry, RoutingRequest, SessionPolicy,
    WorkloadClass, WorkloadSource, WorkloadResolver, affinity_prior,
)


def make_engine():
    cards = {
        key: PriceCard(key, 4, 12, cache=CacheSemantics(
            read_mult=0.1, min_cacheable_tokens=threshold),
            quality_prior={"chat": 0.8})
        for key, threshold in (("high-min", 4096), ("low-min", 64))
    }
    return PolicyEngine(
        PriceRegistry(cards),
        BackendRegistry([BackendSpec(key + "-backend", models=(key,)) for key in cards]),
        WorkloadResolver(),
    )


def req(messages, session_id="test", allowed=None):
    return RoutingRequest(
        messages=tuple(Message(role, text) for role, text in messages),
        workload=WorkloadClass.CHAT, session_id=session_id, expected_gap_s=60,
        constraints=Constraints(allowed_models=frozenset(allowed or [])),
    )


class PromptCostTest(unittest.TestCase):
    def test_first_user_input_is_charged_in_full(self):
        engine = make_engine()
        short = req([("user", "x" * 40)], allowed=["high-min"])
        long = req([("user", "x" * 40000)], allowed=["high-min"])
        self.assertEqual(engine.estimate_prefix_tokens(long), 0)
        self.assertEqual(engine.estimate_total_tokens(short), 10)
        self.assertEqual(engine.estimate_total_tokens(long), 10_000)
        self.assertAlmostEqual(engine.decide(short).candidates[0].cost_usd, 0.00604)
        self.assertAlmostEqual(engine.decide(long).candidates[0].cost_usd, 0.046)

    def test_text_estimate_does_not_count_image_block_repr_or_utf16_units(self):
        engine = make_engine()
        r = req([("user", [{"type": "image"}, {"type": "text", "text": "describe"}])])
        self.assertEqual(engine.estimate_total_tokens(r), 2)
        self.assertEqual(engine.estimate_total_tokens(req([("user", "😀" * 8)])), 2)

    def test_new_user_and_parallel_tool_outputs_are_not_reusable(self):
        engine = make_engine()
        r = req([("system", "s" * 4000), ("user", "u" * 400),
                 ("assistant", "a" * 400), ("user", "x" * 4000)], allowed=["low-min"])
        self.assertEqual(engine.estimate_prefix_tokens(r), 1200)
        self.assertEqual(engine.estimate_total_tokens(r), 2200)
        expected_cached = int(1200 * affinity_prior(WorkloadClass.CHAT, 60))
        card = engine.prices.require("low-min")
        expected = (card.cache_read_cost(expected_cached)
                    + card.input_cost(2200 - expected_cached) + card.output_cost(500))
        self.assertAlmostEqual(engine.decide(r).candidates[0].cost_usd, expected)
        tool_batch = req([("system", "s" * 4000), ("user", "u" * 400),
                          ("assistant", "a" * 400), ("tool", "x" * 400),
                          ("tool", "y" * 400)])
        self.assertEqual(engine.estimate_prefix_tokens(tool_batch), 1200)
        self.assertEqual(engine.estimate_total_tokens(tool_batch), 1400)

    def test_per_model_cache_minimum_gates_candidate_cost(self):
        engine = make_engine()
        r = req([("system", "s" * 4000), ("user", "u" * 400)])
        d = engine.decide(r)
        candidates = {c.model_id: c for c in d.candidates}
        self.assertAlmostEqual(candidates["high-min"].cost_usd, 0.0104)
        self.assertIn("hit_rate=0.00", candidates["high-min"].reasons)
        cached = int(1000 * affinity_prior(WorkloadClass.CHAT, 60))
        card = engine.prices.require("low-min")
        expected = (card.cache_read_cost(cached)
                    + card.input_cost(1100 - cached) + card.output_cost(500))
        self.assertAlmostEqual(candidates["low-min"].cost_usd, expected)
        self.assertLess(candidates["low-min"].cost_usd, candidates["high-min"].cost_usd)
        # Existing positional helper call still works and honors model minimum.
        self.assertAlmostEqual(engine.estimate_turn_cost(engine.prices.require("high-min"),
                                                         1000, 0.8), 0.0100)
        self.assertAlmostEqual(engine.estimate_turn_cost(card, 1000, 0.8), 0.00712)

    def test_learned_hit_rate_cannot_override_physical_minimum(self):
        engine = make_engine()
        r = req([("system", "s" * 4000), ("user", "x" * 400)], allowed=["high-min"])
        sess = SessionPolicy(session_key=r.sticky_key(), workload=WorkloadClass.CHAT,
                             source=WorkloadSource.EXPLICIT_TAG, confidence=1,
                             pinned_model="high-min", pinned_backend="high-min-backend",
                             pinned_at=0)
        for _ in range(5):
            sess.record_usage(900, 100)
        self.assertGreater(sess.hit_rate(0), .8)
        result = engine.decide(r, session=sess).candidates[0]
        self.assertAlmostEqual(result.cost_usd, .0104)
        self.assertEqual(result.affinity, 0)
        self.assertIn("hit_rate=0.00", result.reasons)


if __name__ == "__main__":
    unittest.main()
