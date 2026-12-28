"""Exact pair absolute tariffs, numeric oracles, and legacy isolation."""

from copy import deepcopy
from datetime import datetime, timezone
import json
import unittest

from llmrouter import (
    BackendRegistry, BackendSpec, CacheSemantics, Constraints, Message,
    PairTariff, PriceCard, PriceRegistry, Router, RoutingRequest, Usage, WorkloadClass,
    prefix_cost,
)
from llmrouter.fleet_config import parse_fleet, parse_fleet_json
from llmrouter.policy import ScoredCandidate
from llmrouter.types import Candidate


MODEL = "fixture-model"
TARGET = "fixture-target"
A = (MODEL, "a")
B = (MODEL, "b")
C = (MODEL, "c")
D = (TARGET, "d")
STAMP = datetime(2026, 1, 1, tzinfo=timezone.utc)
RATE_FIELDS = (
    "input_per_mtok", "output_per_mtok", "cache_read_per_mtok",
    "cache_write_5m_per_mtok", "cache_write_1h_per_mtok",
)


def model_row(model=MODEL, *, inp=4, out=12, quality=.8):
    return {
        "model_id": model, "input_per_mtok": inp, "output_per_mtok": out,
        "context_window": 200_000,
        "supports_tools": True, "supports_vision": True,
        "quality_prior": {w.value: quality for w in WorkloadClass},
        "p50_latency_ms": 100,
        "cache": {
            "read_mult": .1, "write_mult_5m": 1.25, "write_mult_1h": 2.,
            "min_cacheable_tokens": 1024, "ttl_options": ["5m", "1h"],
            "ttl_refreshes_on_hit": True, "supports_mixed_ttl": True,
            "max_breakpoints": 4,
        },
    }


def backend_row(pair, factor=1):
    return {
        "backend_id": pair[1], "models": [pair[0]], "deployment": "api",
        "cost_factor": factor,
    }


def tariff_row(pair, rates):
    return {"model_id": pair[0], "backend_id": pair[1], **dict(zip(RATE_FIELDS, rates))}


def fleet(*, version=2, migration=False):
    result = {
        "schema": f"llmrouter-fleet-v{version}", "models": [model_row()],
        # Factors deliberately oppose the cold absolute-tariff ranking.
        "backends": [backend_row(A, .1), backend_row(B, 7), backend_row(C, .5)],
    }
    if version == 2:
        result["pair_tariffs"] = [
            tariff_row(A, (10, 2, .25, 11, 20)),
            tariff_row(B, (2, 8, 4, 3, 5)),
        ]
    if migration:
        result["models"].append(model_row(TARGET, inp=100, out=100, quality=.99))
        result["models"][0]["quality_prior"]["chat"] = .2
        result["backends"].append(backend_row(D, 3))
        result["pair_tariffs"].append(tariff_row(D, (2, 1, .1, 2, 3)))
    return result


def request(pairs, *, workload=WorkloadClass.BATCH, session="test", gap=30, turns=5, cap=None):
    return RoutingRequest(
        (Message("system", "x" * 16_000), Message("user", "x" * 400)),
        workload=workload, session_id=session, expected_turns=turns, expected_gap_s=gap,
        constraints=Constraints(allowed_pairs=frozenset(pairs), max_cost_usd=cap),
    )


def chosen(decision):
    return decision.model_id, decision.backend_id


def candidates(decision):
    return {(c.model_id, c.backend_id): c for c in decision.candidates}


def make_router(**kwargs):
    prices, backends = parse_fleet_json(json.dumps(fleet(**kwargs)))
    return Router(prices=prices, backends=backends)


def prime(router):
    for _ in range(2):
        req = request([A], workload=WorkloadClass.CHAT)
        router.note_decision(req, router.decide(req, at_utc=STAMP))
        router.note_usage(req, Usage(
            input_tokens=100, output_tokens=500, cache_read_tokens=4000,
            cache_miss_tokens=0, billable_counters_known=True,
        ))


class TestPairTariffFleet(unittest.TestCase):
    def test_actual_cold_decision_reverses_base_factor_and_omitted_pair_unchanged(self):
        req = request([A, B])
        v1, v2 = make_router(version=1), make_router()
        before, after = v1.decide(req, at_utc=STAMP), v2.decide(req, at_utc=STAMP)
        self.assertEqual(chosen(before), A)
        self.assertEqual(chosen(after), B)
        self.assertEqual(set(candidates(after)), {A, B})
        # 4,000 eligible + 100 newest input tokens, 500 projected output.
        self.assertEqual(v2.engine.estimate_prefix_tokens(req), 4000)
        self.assertEqual(v2.engine.estimate_total_tokens(req), 4100)
        self.assertAlmostEqual(candidates(before)[A].cost_usd, .00224)
        self.assertAlmostEqual(candidates(before)[B].cost_usd, .1568)
        self.assertAlmostEqual(candidates(after)[A].cost_usd, .042)
        self.assertAlmostEqual(candidates(after)[B].cost_usd, .0122)
        self.assertIn("price_source=pair_tariff", candidates(after)[A].reasons)
        self.assertNotIn("price_source=pair_tariff", candidates(before)[A].reasons)
        omitted1 = candidates(v1.decide(request([C]), at_utc=STAMP))[C]
        omitted2 = candidates(v2.decide(request([C]), at_utc=STAMP))[C]
        self.assertEqual(omitted1, omitted2)
        self.assertAlmostEqual(omitted2.cost_usd, .0112)

    def test_warm_read_and_mixed_tier_switch_cost_use_absolute_pair_rates(self):
        router = make_router()
        prime(router)
        req = request([A, B], workload=WorkloadClass.CHAT, gap=600)
        decision = router.decide(req, at_utc=STAMP)
        self.assertEqual(chosen(decision), A)
        ranked = candidates(decision)
        # Warm A: 4000*.25 + 100*10 + 500*2; B: 600*4 + 3500*2 + 500*8.
        self.assertAlmostEqual(ranked[A].cost_usd, .003)
        self.assertAlmostEqual(ranked[B].cost_usd, .0134)
        # Gap recommends 1h for system; B's write rate is $5/Mtok.
        self.assertAlmostEqual(ranked[B].switch_cost_usd, .02)
        effective, factor = router.prices.pair_price(MODEL, "b", 7)
        self.assertEqual(factor, 1)
        # Half short, half long write then one warm read.
        self.assertAlmostEqual(prefix_cost(effective, 4000, 2, write_1h_tokens=2000), .032)
        with self.assertRaises(ValueError):
            prefix_cost(effective, 4000, 1, cost_factor=7)
        # Below cache minimum, both write/read use ordinary rate.
        self.assertAlmostEqual(prefix_cost(effective, 100, 2), .0004)

    def test_budget_eligibility_still_controls_choice(self):
        router = make_router()
        req = request([A, B], cap=.02)
        decision = router.decide(req, at_utc=STAMP)
        self.assertEqual(chosen(decision), B)
        self.assertEqual(set(candidates(decision)), {B})
        only_a = router.decide(request([A], cap=.02), at_utc=STAMP)
        self.assertEqual(chosen(only_a), A)
        self.assertAlmostEqual(candidates(only_a)[A].cost_usd, .042)

    def test_cross_model_migration_uses_actual_effective_pair_rates(self):
        for turns, expected, reason in ((4, A, "stranded"), (20, D, "migrating")):
            with self.subTest(turns=turns):
                router = make_router(migration=True)
                prime(router)
                d = router.decide(request([A, D], workload=WorkloadClass.CHAT, turns=turns),
                                  at_utc=STAMP)
                self.assertEqual(candidates(d)[D].switch_cost_usd, .008)
                self.assertEqual(d.candidates[0].model_id, TARGET)
                self.assertEqual(chosen(d), expected)
                self.assertTrue(any(reason in text for text in d.reasons), d.reasons)
                # Target cold write $0.008 vs A warm read $0.001, following
                # saving $0.0006/turn. Requires at least 12 following turns.
                self.assertEqual(d.switched, expected == D)

    def test_v2_legacy_usage_never_prices_predicted_or_omitted_serving_pair(self):
        for pair in (A, C):
            router = make_router()
            req = request([pair], workload=WorkloadClass.CHAT)
            router.note_decision(req, router.decide(req, at_utc=STAMP))
            router.note_usage(req, Usage(
                input_tokens=100, output_tokens=50, cache_read_tokens=1000,
                cache_miss_tokens=0, billable_counters_known=True,
            ))
            estimate = router.stats()["cost_estimate"]
            self.assertEqual((estimate["priced_rows"], estimate["unpriced_rows"]), (0, 1))
            self.assertIsNone(estimate["subtotal_usd"])
            self.assertEqual(router.sessions.peek(req.sticky_key()).observed_cache_hit_rate, 1.)
        v1 = make_router(version=1)
        req = request([A], workload=WorkloadClass.CHAT)
        v1.note_decision(req, v1.decide(req, at_utc=STAMP))
        v1.note_usage(req, Usage(input_tokens=100, output_tokens=50, cache_read_tokens=1000))
        estimate = v1.stats()["cost_estimate"]
        self.assertEqual((estimate["priced_rows"], estimate["unpriced_rows"]), (1, 0))
        self.assertAlmostEqual(estimate["subtotal_usd"], .0014)

    def test_explicit_zero_ordinary_survives_fleet_loader_with_paid_writes(self):
        data = fleet()
        data["pair_tariffs"][0].update(input_per_mtok=0, cache_read_per_mtok=3)
        prices, backends = parse_fleet_json(json.dumps(data))
        router = Router(prices=prices, backends=backends)
        chosen_a = router.decide(request([A]), at_utc=STAMP)
        self.assertEqual(chosen(chosen_a), A)
        self.assertAlmostEqual(candidates(chosen_a)[A].cost_usd, .001)
        effective, factor = prices.pair_price(MODEL, "a", .1)
        self.assertEqual(factor, 1)
        self.assertAlmostEqual(prefix_cost(effective, 4000, 2, write_1h_tokens=2000), .074)

    def test_invalid_and_ambiguous_configs_rejected(self):
        def row(obj):
            return obj["pair_tariffs"][0]

        variants = (
            lambda d: d.update(schema="llmrouter-fleet-v1"),
            lambda d: d.pop("pair_tariffs"),
            lambda d: d.update(pair_tariffs=[]),
            lambda d: d.update(pair_tariffs=d["pair_tariffs"] * 20),
            lambda d: d["pair_tariffs"].append(deepcopy(row(d))),
            lambda d: row(d).update(model_id="unconfigured"),
            lambda d: row(d).update(backend_id="unconfigured"),
            lambda d: row(d).update(backend_id="d"),
            lambda d: row(d).pop("cache_read_per_mtok"),
            lambda d: row(d).update(cache_read_per_mtok=None),
            lambda d: row(d).update(cache_write_5m_per_mtok=-1),
            lambda d: row(d).update(input_per_mtok=True),
            lambda d: row(d).update(output_per_mtok=float("nan")),
            lambda d: row(d).update(cache_write_1h_per_mtok=1e9 + 1),
            lambda d: row(d).update(effective_from_utc="2027-01-01"),
        )
        for i, change in enumerate(variants):
            with self.subTest(i=i), self.assertRaises(ValueError):
                data = fleet()
                change(data)
                parse_fleet(data)
        # Both identifiers exist but model is not served by that backend.
        data = fleet(migration=True)
        row(data)["backend_id"] = "d"
        with self.assertRaises(ValueError):
            parse_fleet(data)
        text = json.dumps(fleet()).replace('"cache_read_per_mtok": 0.25',
                                          '"cache_read_per_mtok": 0.25, "cache_read_per_mtok": 0.25')
        with self.assertRaises(ValueError):
            parse_fleet_json(text)


class TestAbsolutePairRateMath(unittest.TestCase):
    def test_zero_ordinary_paid_cache_and_flat_override_ignore_base_offpeak(self):
        base = PriceCard(MODEL, 10., 20., CacheSemantics(
            ttl_options=("5m", "1h"), supports_mixed_ttl=True,
        ), off_peak_input_mult=.25, peak_windows_utc=((60, 120),))
        tariff = PairTariff(MODEL, "a", 0., 2., 3., 4., 5.)
        for invalid in (
            lambda: PriceCard("other-model", 0., 2., pair_tariff=tariff),
            lambda: PriceCard(MODEL, 10., 2., pair_tariff=tariff),
            lambda: PriceCard(MODEL, 0., 2., off_peak_input_mult=.25,
                              pair_tariff=tariff),
        ):
            with self.assertRaises(ValueError):
                invalid()
        registry = PriceRegistry({MODEL: base}, [tariff])
        effective, factor = registry.pair_price(MODEL, "a", 7.)
        self.assertEqual(factor, 1)
        self.assertEqual(effective.input_cost(1_000_000, STAMP), 0)
        self.assertEqual(effective.cache_read_cost(1_000_000, STAMP), 3)
        self.assertEqual(effective.cache_write_cost(1_000_000, "5m", STAMP), 4)
        self.assertEqual(effective.cache_write_cost(1_000_000, "1h", STAMP), 5)
        self.assertEqual(effective.output_cost(1_000_000), 2)
        peak = datetime(2026, 1, 1, 1, 30, tzinfo=timezone.utc)
        for stamp in (STAMP, peak, None):
            self.assertEqual(effective.cache_read_cost(1_000_000, stamp), 3)
            self.assertEqual(effective.cache_write_cost(1_000_000, "1h", stamp), 5)
        self.assertAlmostEqual(prefix_cost(effective, 4000, 2, write_1h_tokens=2000), .03)
        original, factor = registry.pair_price(MODEL, "b", .5)
        self.assertIs(original, base)
        self.assertEqual(factor, .5)
        self.assertEqual(original.input_cost(1_000_000, STAMP), 2.5)
        # An effective card cannot leak an exact pair's prices into a base card.
        for install in (
            lambda: PriceRegistry({MODEL: effective}),
            lambda: registry.register(effective),
            lambda: registry.register_many({MODEL: effective}),
        ):
            with self.assertRaises(ValueError):
                install()

    def test_scored_candidate_preserves_legacy_constructor_and_explicit_factor(self):
        base = PriceCard(MODEL, 10, 20)
        backend = BackendSpec("a", models=(MODEL,), cost_factor=.5)
        candidate = Candidate(MODEL, "a", 1., .8, .01, 100., 0., 0.)
        self.assertEqual(ScoredCandidate(candidate, base, backend).cost_factor, .5)
        self.assertEqual(ScoredCandidate(candidate, base, backend, 1.).cost_factor, 1.)
        self.assertEqual(ScoredCandidate(candidate, base, backend, 0.).cost_factor, 0.)

    def test_model_membership_and_duplicate_registry_tariff_rejected(self):
        base = PriceCard(MODEL, 10, 20)
        a = PairTariff(MODEL, "a", 0, 2, 3, 4, 5)
        for rates in (
            [a, a],
            [PairTariff("unconfigured", "b", 0, 2, 3, 4, 5)],
        ):
            with self.assertRaises(ValueError):
                PriceRegistry({MODEL: base}, rates)
