"""Pure contracts of the declared tariff scenarios: no SDK, sidecar or provider."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

_HARNESS = Path(__file__).resolve().parent.parent / "experiment" / "run.py"
_spec = importlib.util.spec_from_file_location("tariff_experiment", _HARNESS)
assert _spec is not None and _spec.loader is not None
experiment = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(experiment)

from llmrouter.fleet_config import parse_fleet
from local_mock import FLEET_PATH, MOCK_KEY, LocalProvider
from tariffs import RATE_FIELDS, SCENARIOS, TTL_SECONDS, CacheMeter, Clock, fixture_charge, scenario_fleet

BACKENDS = ("local-primary", "local-alternate")
SESSIONS = {s: s for s in ("s01", "s02", "s03")}
RATES = dict(zip(RATE_FIELDS, (1.0, 2.0, 0.1, 1.25, 2.0)))
CALL = {"status": 200, "input_tokens": 100, "cache_read_tokens": 1000, "cache_write_tokens": 500,
        "cache_write_1h_tokens": 200, "output_tokens": 10}


def meters(name):
    clock = Clock()
    return clock, {b: CacheMeter.of(SCENARIOS[name], b, clock, SESSIONS) for b in BACKENDS}


def buckets(usage):
    return usage["cache_read_tokens"], usage["cache_write_tokens"], usage["cache_write_1h_tokens"]


class ScenarioContract(unittest.TestCase):
    def test_cards_are_valid_and_give_every_reader_the_same_rates(self):
        self.assertEqual(len(SCENARIOS), 5)
        base = json.loads(FLEET_PATH.read_text())
        cases = experiment.workload(11)
        for name, scenario in SCENARIOS.items():
            with self.subTest(name):
                fleet = scenario_fleet(base, scenario)
                parse_fleet(fleet)
                for pair in fleet["pair_tariffs"]:
                    rates = {k: pair[k] for k in RATE_FIELDS}
                    self.assertEqual(rates, scenario.backends[pair["backend_id"]].rates)
                    self.assertEqual([v * 1e6 for v in experiment._sdk_rates(fleet, pair["backend_id"]).values()],
                                     [rates[k] for k in RATE_FIELDS])
                times = [scenario.at_s(case) for case in cases]
                self.assertEqual(times, sorted(times))
                self.assertEqual((times[0], times[-1]), (0, scenario.turn_at_s[-1]))
        self.assertEqual(base, json.loads(FLEET_PATH.read_text()))

    def test_neutral_charge_does_not_depend_on_the_route(self):
        rates = [b.rates for b in SCENARIOS["equal-neutral"].backends.values()]
        charges = set()
        for read, write in ((0, 0), (1600, 0), (0, 1600)):
            call = {**CALL, "input_tokens": 1603 - read - write, "cache_read_tokens": read,
                    "cache_write_tokens": write, "cache_write_1h_tokens": 0}
            charges |= {fixture_charge(r, call) for r in rates}
        self.assertEqual(len(charges), 1)

    def test_only_the_declared_backend_starts_warm(self):
        _, at = meters("warm-expensive-cold-cheap")
        self.assertEqual(buckets(at["local-alternate"]("s01", 1600, 1603)), (1600, 0, 0))
        self.assertEqual(buckets(at["local-primary"]("s01", 1600, 1603)), (0, 1600, 0))
        for name in set(SCENARIOS) - {"warm-expensive-cold-cheap"}:
            self.assertFalse(any(m.expires for m in meters(name)[1].values()), name)

    def test_an_entry_lives_its_ttl_and_a_read_renews_it(self):
        clock, at = meters("mixed-ttl")
        for backend, ttl in (("local-primary", 300), ("local-alternate", 3600)):
            with self.subTest(backend):
                one_hour = 1600 if ttl == 3600 else 0
                clock.now_s = 0
                self.assertEqual(buckets(at[backend]("s01", 1600, 1603)), (0, 1600, one_hour))
                clock.now_s = ttl - 1
                self.assertEqual(buckets(at[backend]("s01", 1600, 1603)), (1600, 0, 0))
                clock.now_s = 2 * ttl - 2
                self.assertEqual(buckets(at[backend]("s01", 1600, 1603)), (1600, 0, 0))
                self.assertEqual(buckets(at[backend]("s02", 1600, 1603)), (0, 1600, one_hour))
                clock.now_s = 3 * ttl - 2
                self.assertEqual(buckets(at[backend]("s01", 1600, 1603)), (0, 1600, one_hour))

    def test_no_cache_below_the_minimum_or_without_a_ttl(self):
        _, at = meters("below-minimum")
        for backend, prefix in (("local-primary", 4095), ("local-alternate", 9000)):
            for _ in range(2):
                self.assertEqual(at[backend]("s01", prefix, prefix + 3)["input_tokens"], prefix + 3)
        self.assertEqual(buckets(at["local-primary"]("s02", 4096, 4099)), (0, 4096, 0))

    def test_every_turn_of_the_hidden_expiry_comes_after_the_entry(self):
        clock, at = meters("hidden-expiry")
        for now in SCENARIOS["hidden-expiry"].turn_at_s:
            clock.now_s = now
            self.assertEqual(buckets(at["local-primary"]("s01", 1600, 1603)), (0, 1600, 0))

    def test_charge_counts_each_token_once_and_leaves_the_unknown_out(self):
        # 100 x 1 + 1000 x 0.1 + 300 x 1.25 + 200 x 2 + 10 x 2, per million.
        self.assertAlmostEqual(fixture_charge(RATES, CALL), 995e-6, places=15)
        zero = {**dict.fromkeys(CALL, 0), "status": 503}
        self.assertEqual(fixture_charge(RATES, zero), 0)
        unknown = [{**CALL, "status": 429}, {**zero, "status": 500}, {**CALL, "cache_write_1h_tokens": 501}]
        for key in CALL:
            unknown.append({k: v for k, v in CALL.items() if k != key})
            unknown.append({k: v for k, v in zero.items() if k != key})
            unknown += [{**CALL, key: bad} for bad in (None, -1, True, 1.0, "1")]
        for call in unknown:
            with self.subTest(call=call):
                self.assertIsNone(fixture_charge(RATES, call))
        for key in RATE_FIELDS:
            for bad in (None, -1, True, "1", float("nan"), float("inf")):
                with self.subTest(rate=key, bad=bad):
                    self.assertIsNone(fixture_charge({**RATES, key: bad}, CALL))
            self.assertIsNone(fixture_charge({k: v for k, v in RATES.items() if k != key}, CALL))

    def test_a_503_with_usage_has_no_known_charge(self):
        zero = {**dict.fromkeys(CALL, 0), "status": 503}
        self.assertEqual(fixture_charge(RATES, zero), 0)
        self.assertIsNone(fixture_charge(RATES, {**CALL, "status": 503}))
        for key in set(CALL) - {"status"}:
            for count in (1, 100):
                with self.subTest(counter=key, count=count):
                    self.assertIsNone(fixture_charge(RATES, {**zero, key: count}))

    def test_a_number_too_large_for_a_charge_leaves_it_unknown(self):
        huge = 10**400
        zero = {**dict.fromkeys(CALL, 0), "status": 503}
        for rates in (RATES, {k: 1 for k in RATE_FIELDS}):
            for key in set(CALL) - {"status"}:
                with self.subTest(counter=key, rates=rates):
                    # The writes hold their 1h part, so that this one is refused for its size.
                    call = {**CALL, "cache_write_tokens": huge} if key == "cache_write_1h_tokens" else CALL
                    self.assertIsNone(fixture_charge(rates, {**call, key: huge}))
        for key in RATE_FIELDS:
            with self.subTest(rate=key):
                self.assertIsNone(fixture_charge({**RATES, key: huge}, CALL))
                self.assertIsNone(fixture_charge({**RATES, key: huge}, zero))
                # Each of these is finite, and their product is not.
                for rate in (1e308, 10**308):
                    self.assertIsNone(fixture_charge({**RATES, key: rate}, CALL))
        # Each product is finite, and their sum is not.
        one = {**dict.fromkeys(CALL, 1), "status": 200, "cache_write_1h_tokens": 0}
        self.assertIsNone(fixture_charge(dict.fromkeys(RATE_FIELDS, 1e308), one))

    def test_the_provider_logs_what_the_hook_counts_and_answers_the_inclusive_total(self):
        def post(provider, words):
            body = {"model": "m", "messages": [{"role": "system", "content": "w " * words},
                                               {"role": "user", "content": "a b c"}]}
            request = Request(provider.api_base + "/chat/completions", json.dumps(body).encode(),
                              {"Authorization": "Bearer " + MOCK_KEY})
            with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
                return json.loads(response.read())["usage"]

        meter = CacheMeter(TTL_SECONDS["1h"], 32, Clock())
        with LocalProvider("local-alternate", meter) as provider:
            cold, warm = post(provider, 40), post(provider, 40)
            provider.fail_next()
            with self.assertRaises(HTTPError):
                post(provider, 50)
            calls = provider.calls
        self.assertEqual([(u["prompt_tokens"], u["prompt_tokens_details"]["cached_tokens"]) for u in (cold, warm)],
                         [(43, 0), (43, 40)])
        self.assertEqual([(c["status"], c["input_tokens"], *buckets(c)) for c in calls],
                         [(200, 3, 0, 40, 40), (200, 3, 40, 0, 0), (503, 0, 0, 0, 0)])
        self.assertEqual(len(meter.expires), 1)
        with LocalProvider("local-primary") as provider:
            post(provider, 40)
            self.assertNotIn("cache_write_1h_tokens", provider.calls[0])

    def test_an_incomplete_suite_writes_no_aggregate(self):
        def fake(cost_of):
            def run(seed, out, scenario):
                out.mkdir()
                rows = [{"schema": experiment.SCHEMA, "experiment_id": f"{scenario}-{baseline}", "gateway": "g",
                         "evidence": "synthetic", "arm": arm, "case_id": "c", "request_id": "r",
                         "status": "success", **cost_of(scenario)}
                        for baseline in ("default", "affinity") for arm in ("native_baseline", "sidecar")]
                (out / "observations.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
                return {"physical_policy_runs": 3, "cases_per_policy": 1}
            return run

        def fails(scenario):
            if scenario == "mixed-ttl":
                raise experiment.HarnessError("worker failed")
            return priced(scenario)

        def priced(_):
            return {"cost": {"source": "fixture", "usd": 0.5}}

        def unpriced_once(scenario):
            return {} if scenario == "hidden-expiry" else priced(scenario)

        for name, cost_of, complete in (("all", priced, True), ("failed", fails, False),
                                        ("no charge", unpriced_once, False)):
            with self.subTest(name), tempfile.TemporaryDirectory() as temp:
                out = Path(temp) / "suite"
                with patch.object(experiment, "run", fake(cost_of)):
                    if complete:
                        self.assertEqual(experiment.run_suite(11, out)["matched_groups"], 10)
                    else:
                        with self.assertRaises(experiment.HarnessError):
                            experiment.run_suite(11, out)
                files = {p.name for p in out.iterdir() if p.is_file()}
                self.assertEqual(files, {"manifest.json", "observations.jsonl", "report.json"} if complete else set())


if __name__ == "__main__":
    unittest.main()
