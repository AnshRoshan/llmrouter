"""Prefix-only migration boundaries and final selected-card TTL tests."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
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



class WeightedMigrationTests(unittest.TestCase):
    def setUp(self):
        sem = CacheSemantics(ttl_options=("5m", "1h"), supports_mixed_ttl=True)
        self.cur = PriceCard("cur", 3, 1, sem, context_window=300_000,
                             quality_prior={"chat": .01})
        self.tgt = PriceCard("tgt", 1, 1, sem, context_window=300_000,
                             quality_prior={"chat": .99})

    def test_weighted_guard_matches_direct_cost_sums(self):
        cur, tgt = self.cur, self.tgt
        for long, cold, first_allowed in ((0, .0625, 6),
                                          (25_000, .08125, 8),
                                          (50_000, .1, 10)):
            for n in range(1, 13):
                stay = n * .015
                move = cold + (n - 1) * .005
                v = evaluate_switch(cur, tgt, 50_000, n, tgt_write_1h_tokens=long)
                self.assertAlmostEqual(prefix_cost(tgt, 50_000, n,
                                                    write_1h_tokens=long), move)
                self.assertAlmostEqual(v.one_time_cost_usd, cold - .015)
                self.assertAlmostEqual(v.per_turn_saving_usd, .01)
                self.assertEqual(v.should_switch, n >= first_allowed)
                self.assertEqual(v.should_switch, move <= stay + 1e-12)
                self.assertAlmostEqual(v.break_even_turns, break_even_turns(
                    cur, tgt, 50_000, tgt_write_1h_tokens=long))
        self.assertAlmostEqual(prefix_cost(tgt, 50_000, 6), .0875)
        self.assertAlmostEqual(prefix_cost(tgt, 50_000, 6, write_1h_tokens=50_000), .125)

    def test_factors_cold_stay_and_below_minimum(self):
        cur, tgt = self.cur, self.tgt
        # Warm current pair at factor .5 ($.0075/turn) is cheaper than
        # target at factor 2 ($.01/turn), regardless of the lower list price.
        v = evaluate_switch(cur, tgt, 50_000, 100, cur_cost_factor=.5, tgt_cost_factor=2)
        self.assertFalse(v.should_switch)
        self.assertEqual(v.break_even_turns, float("inf"))
        # Invalidated current must write its own selected tier. Compute the
        # two first writes and recurring reads independently.
        for n in range(1, 10):
            keep = .15 * (2 + (n - 1) * .1) * .5
            move = .05 * (1.25 + (n - 1) * .1) * 1.25
            v = evaluate_switch(cur, tgt, 50_000, n, current_cold=True,
                                cur_write_1h_tokens=50_000,
                                cur_cost_factor=.5, tgt_cost_factor=1.25)
            self.assertEqual(v.should_switch, move <= keep + 1e-12)
        # On exactly the cold migration request, the selected current 1h
        # write changes payback: $.105 vs $.100, rather than $.065625 vs $.100.
        self.assertFalse(evaluate_switch(cur, tgt, 50_000, 1, current_cold=True,
                                        cur_cost_factor=.35,
                                        tgt_write_1h_tokens=50_000).should_switch)
        self.assertTrue(evaluate_switch(cur, tgt, 50_000, 1, current_cold=True,
                                       cur_cost_factor=.35, cur_write_1h_tokens=50_000,
                                       tgt_write_1h_tokens=50_000).should_switch)
        tiny = 500
        self.assertAlmostEqual(prefix_cost(tgt, tiny, 3,
                                           write_1h_tokens=tiny, cost_factor=2), .003)
        self.assertFalse(evaluate_switch(cur, tgt, 50_000, 100,
                                         already_switched=True, tgt_cost_factor=0).should_switch)
        for bad in (-1, 50_001):
            with self.assertRaises(ValueError):
                evaluate_switch(cur, tgt, 50_000, 6, tgt_write_1h_tokens=bad)
        for bad in (-1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                evaluate_switch(cur, tgt, 50_000, 6, tgt_cost_factor=bad)

    def policy_request(self, gap, turns, mixed=False, allowed_pairs=None):
        messages = [Message("system", "s" * (100_000 if mixed else 200_000))]
        if mixed:
            messages.append(Message("assistant", "a" * 100_000))
        messages.append(Message("user", "hi"))
        return RoutingRequest(tuple(messages), workload=WorkloadClass.CHAT, session_id="s",
                              expected_gap_s=gap, expected_turns=turns,
                              constraints=Constraints(allowed_pairs=allowed_pairs))

    def decide(self, req, backends, *, pin_id="cur-backend", fail_pin=False):
        engine = PolicyEngine(PriceRegistry({"cur": self.cur, "tgt": self.tgt}),
                              BackendRegistry(backends), WorkloadResolver())
        if fail_pin:
            engine.backends.health(pin_id).rate_limited_until = 1000
        session = pin(req, "cur", pin_id)
        return engine.decide(req, session=session, now=100)

    def test_policy_uses_recommended_target_tier_and_candidate_penalty(self):
        backends = [BackendSpec("cur-backend", models=("cur",)),
                    BackendSpec("tgt-backend", models=("tgt",))]
        for gap, turns, mixed, want, write in (
                (30, 6, False, "tgt", .0625),
                (330, 6, False, "cur", .1),
                (330, 10, False, "tgt", .1),
                (330, 6, True, "cur", .08125),
                (330, 8, True, "tgt", .08125)):
            d = self.decide(self.policy_request(gap, turns, mixed), backends)
            self.assertEqual(d.candidates[0].model_id, "tgt")
            self.assertEqual(d.model_id, want)
            self.assertEqual(d.stranded, want == "cur")
            self.assertAlmostEqual(d.candidates[0].switch_cost_usd, write)
            self.assertEqual(d.ttl_by_segment[SegmentKind.SYSTEM], "5m" if gap == 30 else "1h")
            if mixed:
                self.assertEqual(d.ttl_by_segment[SegmentKind.HISTORY], "5m")

    def test_policy_uses_viable_stay_pair_cost_and_forced_failover(self):
        req = self.policy_request(30, 100)
        d = self.decide(req, [BackendSpec("cur-backend", models=("cur",), cost_factor=.5),
                              BackendSpec("tgt-backend", models=("tgt",), cost_factor=2)])
        self.assertEqual(d.candidates[0].model_id, "tgt")
        self.assertEqual(d.model_id, "cur")
        self.assertAlmostEqual(d.candidates[0].switch_cost_usd, .125)
        backends = [BackendSpec("cur-backend", models=("cur",), cost_factor=2),
                    BackendSpec("cur-alt", models=("cur",), cost_factor=.1),
                    BackendSpec("tgt-backend", models=("tgt",), cost_factor=1)]
        # The viable alternate has a LOWER factor than the unavailable pin.
        # Even with a cold prefix, switching won't amortize against it.
        d = self.decide(req, backends, fail_pin=True)
        self.assertEqual(d.candidates[0].model_id, "tgt")
        self.assertEqual((d.model_id, d.backend_id), ("cur", "cur-alt"))
        self.assertTrue(d.stranded)
        # Strict eligible-pair constraints disallow staying at either current
        # backend. Forced failover is not a cost-driven migration.
        r = self.policy_request(330, 1, allowed_pairs=frozenset({("tgt", "tgt-backend")}))
        d = self.decide(r, backends)
        self.assertEqual((d.model_id, d.backend_id), ("tgt", "tgt-backend"))
        self.assertTrue(d.switched)
        self.assertFalse(d.stranded)
        self.assertEqual(d.ttl_by_segment[SegmentKind.SYSTEM], "1h")


class SharedEconomicsOracleTests(unittest.TestCase):
    def test_integer_microdollar_oracle(self):
        fixture = json.loads((Path(__file__).parent / "fixtures" /
                              "cache-economics.json").read_text(encoding="utf-8"))

        def make_card(name):
            spec = fixture["cards"][name]
            return PriceCard(name, spec["input_per_mtok"], 1, CacheSemantics(
                read_mult=spec["read_mult"], write_mult_5m=spec["write_mult_5m"],
                write_mult_1h=spec["write_mult_1h"], min_cacheable_tokens=spec["minimum"],
                ttl_options=("5m", "1h"), supports_mixed_ttl=True),
                off_peak_input_mult=spec.get("off_peak_input_mult", 1),
                peak_windows_utc=tuple(tuple(w) for w in spec.get("peak_windows_utc", [])))

        for row in fixture["cases"]:
            cur, tgt = make_card(row["cur"]), make_card(row["tgt"])
            n_tokens = row["prefix_tokens"]
            stamp = (datetime.fromisoformat(row["at_utc"].replace("Z", "+00:00"))
                     if row["at_utc"] else None)
            price = dict(at_utc=stamp, current_cold=row["current_cold"],
                         cur_write_1h_tokens=row["cur_write_1h_tokens"],
                         tgt_write_1h_tokens=row["tgt_write_1h_tokens"],
                         cur_cost_factor=row["cur_factor"], tgt_cost_factor=row["tgt_factor"])
            expected = row["expected"]
            cr, cw, tr, tw = expected["rates_micro_usd"]
            fraction = expected["following_reads"]
            r_star = float("inf") if fraction == "infinity" else fraction[0] / fraction[1]
            for turns, should_switch in expected["horizons"]:
                with self.subTest(case=row["name"], turns=turns):
                    for model, read, write, long_tokens, factor in (
                            (cur, cr, cw, row["cur_write_1h_tokens"], row["cur_factor"]),
                            (tgt, tr, tw, row["tgt_write_1h_tokens"], row["tgt_factor"])):
                        # Sum the hand-derived integer charges, not the runtime's rates.
                        total = 0 if turns <= 0 else write + (turns - 1) * read
                        self.assertAlmostEqual(prefix_cost(model, n_tokens, turns,
                            at_utc=stamp, write_1h_tokens=long_tokens, cost_factor=factor),
                            total / 1_000_000, places=12)
                    verdict = evaluate_switch(cur, tgt, n_tokens, turns, **price)
                    self.assertAlmostEqual(break_even_turns(cur, tgt, n_tokens, **price), r_star)
                    self.assertAlmostEqual(verdict.break_even_turns, r_star)
                    self.assertEqual(verdict.turns_remaining, turns)
                    self.assertEqual(verdict.should_switch, should_switch)
                    extra = tw - (cw if row["current_cold"] else cr) if cr > tr else 0
                    saving = cr - tr if cr > tr else 0
                    self.assertAlmostEqual(verdict.one_time_cost_usd, extra / 1_000_000, places=12)
                    self.assertAlmostEqual(verdict.per_turn_saving_usd, saving / 1_000_000, places=12)


if __name__ == "__main__":
    unittest.main()
