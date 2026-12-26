"""Prefix-only migration boundaries and final selected-card TTL tests."""
from __future__ import annotations

from datetime import datetime, timezone
import unittest

from llmrouter import (
    BackendRegistry, BackendSpec, CacheSemantics, Constraints, Message,
    PolicyEngine, PriceCard, PriceRegistry, Router, RoutingRequest, SegmentKind,
    SessionPolicy, WorkloadClass, WorkloadResolver, WorkloadSource,
    break_even_turns, evaluate_switch, prefix_cost,
)


def card(model, price, read, write=1.25, **kw):
    return PriceCard(model, price, 1, CacheSemantics(
        read_mult=read, write_mult_5m=write,
        min_cacheable_tokens=kw.pop("minimum", 1024)), **kw)


def request(session_id="s", allowed=(), turns=100):
    return RoutingRequest(
        (Message("system", "s" * 4200), Message("user", "hi")),
        workload=WorkloadClass.CHAT, session_id=session_id, expected_gap_s=330,
        expected_turns=turns, constraints=Constraints(allowed_models=frozenset(allowed)),
    )


def engine_with(*cards):
    return PolicyEngine(PriceRegistry({c.model_id: c for c in cards}),
                        BackendRegistry([BackendSpec(c.model_id + "-backend", models=(c.model_id,))
                                         for c in cards]), WorkloadResolver())


def pin(req, model, backend):
    return SessionPolicy(req.sticky_key(), WorkloadClass.CHAT, WorkloadSource.EXPLICIT_TAG,
                         1.0, model, backend, 0)


class MigrationTests(unittest.TestCase):
    def test_equal_discount_rstar_preserved_but_inclusive_horizon(self):
        cur, tgt = card("cur", 3, .1), card("tgt", 1, .1)
        self.assertAlmostEqual(break_even_turns(cur, tgt), 4.75)
        scale = 50_000 / 1_000_000
        for turns in (5, 6):
            keep = scale * turns * .3
            switch = prefix_cost(tgt, 50_000, turns)
            verdict = evaluate_switch(cur, tgt, 50_000, turns)
            self.assertEqual(verdict.should_switch, switch <= keep)
            self.assertEqual(verdict.should_switch, turns == 6)
            self.assertAlmostEqual(verdict.one_time_cost_usd, scale * (1.25 - .3))
            self.assertAlmostEqual(verdict.per_turn_saving_usd, scale * (.3 - .1))

    def test_different_discount_reproduces_direct_sum_boundaries(self):
        cur = card("cur", 3, .1)
        tgt = card("openai-legacy", .5, .5, write=1)
        self.assertAlmostEqual(break_even_turns(cur, tgt), 4.0)
        for turns, should_switch in ((2, False), (4, False), (5, True), (6, True)):
            stay = turns * .015
            move = prefix_cost(tgt, 50_000, turns)
            self.assertEqual(evaluate_switch(cur, tgt, 50_000, turns).should_switch, should_switch)
            self.assertEqual(move <= stay + 1e-12, should_switch)
        cheap_list = card("looks-cheap", 2, 1, write=1)
        warm_cur = card("warm", 4, .1)
        self.assertEqual(break_even_turns(warm_cur, cheap_list), float("inf"))
        self.assertFalse(evaluate_switch(warm_cur, cheap_list, 50_000, 100).should_switch)
        self.assertTrue(evaluate_switch(cheap_list, warm_cur, 50_000, 3).should_switch)

    def test_minimum_and_current_cold_and_off_peak(self):
        cur, tgt = card("cur", 3, .1), card("tgt", 1, .1, minimum=4096)
        self.assertAlmostEqual(prefix_cost(tgt, 2000, 3), .006)
        self.assertEqual(break_even_turns(cur, tgt, 2000), float("inf"))
        self.assertFalse(evaluate_switch(cur, tgt, 2000, 100).should_switch)
        cur_cold, tgt_ready = card("cur", 3, .1), card("tgt", 1, .1)
        self.assertFalse(evaluate_switch(cur_cold, tgt_ready, 50_000, 1).should_switch)
        self.assertTrue(evaluate_switch(cur_cold, tgt_ready, 50_000, 1, current_cold=True).should_switch)
        self.assertFalse(evaluate_switch(cur_cold, tgt_ready, 50_000, 100, already_switched=True).should_switch)
        off = card("off", 4, .1, off_peak_input_mult=.25, peak_windows_utc=((60, 120),))
        target = card("target", 2, .1)
        stamp = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        self.assertNotEqual(break_even_turns(off, target), float("inf"))
        self.assertEqual(break_even_turns(off, target, at_utc=stamp), float("inf"))
        self.assertFalse(evaluate_switch(off, target, 50_000, 100, at_utc=stamp).should_switch)
        self.assertAlmostEqual(prefix_cost(off, 50_000, 2, at_utc=stamp), .0675)

    def test_policy_passes_timestamp_to_migration_guard(self):
        off = card("off", 4, .1, quality_prior={"chat": .1},
                   off_peak_input_mult=.25, peak_windows_utc=((60,120),))
        target = card("target", 2, .1, quality_prior={"chat": .99})
        r = request()
        e = engine_with(off, target)
        listed = e.decide(r, session=pin(r, "off", "off-backend"))
        stamp = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        discounted = e.decide(r, session=pin(r, "off", "off-backend"), at_utc=stamp)
        self.assertEqual(listed.model_id, "target")
        self.assertEqual(discounted.candidates[0].model_id, "target")
        self.assertEqual(discounted.model_id, "off")


class SelectedTTLTests(unittest.TestCase):
    def test_sticky_model_ttl_uses_selected_not_ranked_card(self):
        router = Router.pure()
        first = request(allowed=("claude-sonnet-class",))
        d1 = router.decide(first)
        router.note_decision(first, d1)
        d2 = router.decide(request())
        self.assertEqual(d2.model_id, "claude-sonnet-class")
        self.assertNotEqual(d2.candidates[0].model_id, d2.model_id)
        self.assertEqual(d2.ttl_by_segment[SegmentKind.SYSTEM], "1h")

    def test_forced_fallback_no_ttl_tiers_does_not_recommend_5m(self):
        cur = PriceCard("mixed", 3, 1, CacheSemantics(
            ttl_options=("5m", "1h"), supports_mixed_ttl=True))
        tgt = PriceCard("no-tier", 1, 1, CacheSemantics(
            read_mult=1, write_mult_5m=1, write_mult_1h=1, ttl_options=(), max_breakpoints=0))
        engine = engine_with(cur, tgt)
        r = request()
        s = pin(r, "mixed", "mixed-backend")
        for _ in range(5):
            engine.backends.health("mixed-backend").record_failure("outage", now=100)
        d = engine.decide(r, session=s, now=100.1)
        self.assertEqual(d.model_id, "no-tier")
        self.assertTrue(d.switched)
        self.assertEqual(d.ttl_by_segment, {})


if __name__ == "__main__":
    unittest.main()
