"""Offline fixture/contract coverage for the write-tier calibration."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import export_v2
import tier_calibration as subject

HERE = Path(__file__).resolve().parent
PATHS = [HERE / f"example.tier-{name}" for name in
         ("host.synthetic.json", "decisions.synthetic.json", "trace.synthetic.jsonl")]
PRIMARY = {"model_id": "primary", "backend_id": "node-a"}
ALTERNATE = {"model_id": "alternate", "backend_id": "node-b"}


class TierCalibrationTest(unittest.TestCase):
    def setUp(self):
        host, decisions, trace = (path.read_text() for path in PATHS)
        self.host, self.decisions = json.loads(host), json.loads(decisions)
        self.trace = [json.loads(line) for line in trace.splitlines()]

    def run_report(self):
        return subject.calibrate(self.host, self.decisions, (json.dumps(row) for row in self.trace))

    def request(self, rid):
        """The matched row of one request, or the reason why it has none."""
        result = self.run_report()
        rows = [row for row in result["matched"] + result["unmatched"] if row["request_id"] == rid]
        self.assertEqual(len(rows), 1)
        self.assertEqual(result["matched_requests"] + result["unmatched_requests"],
                         len(self.host["requests"]))
        return rows[0].get("reason", rows[0])

    def decision(self, rid):
        return next(row for row in self.decisions["decisions"] if row["request_id"] == rid)

    def event(self, **fields):
        return next(row for row in self.trace if fields.items() <= row.items())

    def withheld(self, rid="t2"):
        row = self.request(rid)
        share, charge = row["write_share_1h"], row["modeled_write_only_charge"]
        self.assertEqual(share["observed"] is None, bool(share["withheld"]))
        self.assertEqual(share["observed_minus_estimated"] is None, bool(share["withheld"]))
        self.assertEqual(charge["usd"] is None, bool(charge["withheld"]))
        return share["withheld"], charge["withheld"]

    def test_breakpoint_cap_shows_a_layout_gap_and_no_bill(self):
        row = self.request("t1")
        self.assertEqual(row["estimated"], {"prefix_tokens": 8000, "tokens_1h": 6000, "share_1h": .75})
        layout = row["emitted_layout"]
        self.assertEqual((layout["recommended_1h_segments"], layout["breakpoints_1h"]), (3, 2))
        self.assertEqual(layout["recommended_1h_without_own_breakpoint"], ["retrieved"])
        self.assertEqual(row["observed_usage"],
                         {"source": "fixture", "cache_read_tokens": 0, "cache_write_tokens": 0})
        share, charge = self.withheld("t1")
        self.assertIn("write_1h_unknown", share)
        self.assertEqual(charge, ["write_1h_unknown"])
        # The cap and the recommendation alone establish no layout.
        del self.decision("t1")["layout"]
        self.assertIsNone(self.request("t1")["emitted_layout"])

    def test_attested_cold_prefix_compares_shares_and_models_writes(self):
        row = self.request("t2")
        self.assertEqual(row["write_share_1h"],
                         {"observed": .5, "observed_minus_estimated": -.25, "withheld": []})
        self.assertEqual(row["modeled_write_only_charge"], {"usd": .013, "withheld": []})

    def test_each_missing_fact_withholds_only_what_needs_it(self):
        usage = self.event(event_id="e2")["usage"]
        original = dict(usage)
        for change, share, charge in (
            ({"cache_write_tokens": 0, "cache_write_1h_tokens": 0}, ["no_cache_writes"], []),
            ({"cache_write_1h_tokens": None}, ["write_1h_unknown"], ["write_1h_unknown"]),
            ({"cache_read_tokens": 1}, ["cache_reads_present"], []),
        ):
            with self.subTest(change=change):
                usage.clear()
                usage.update({k: v for k, v in {**original, **change}.items() if v is not None})
                self.assertEqual(self.withheld(), (share, charge))
        usage.clear()
        usage.update(original)
        attested = self.decision("t2").pop("full_cold_prefix")
        self.assertEqual(self.withheld(), (["full_cold_prefix_not_attested"], []))
        self.decision("t2")["full_cold_prefix"] = {**attested, "event_id": "e1"}
        self.assertEqual(self.withheld(), (["full_cold_prefix_not_attested"], []))
        self.decision("t2")["full_cold_prefix"] = attested
        del self.decisions["write_tariffs"]
        self.assertEqual(self.withheld(), ([], ["write_tariff_unknown"]))

    def test_known_zero_split_is_a_known_zero_charge(self):
        self.event(event_id="e1")["usage"]["cache_write_1h_tokens"] = 0
        self.assertEqual(self.request("t1")["modeled_write_only_charge"], {"usd": 0, "withheld": []})

    def test_usage_provenance_is_kept_and_an_estimate_is_not_an_observation(self):
        self.host["evidence"] = self.decisions["evidence"] = "actual_provider"
        for request in self.host["requests"]:
            request["usage_source"] = "gateway_estimate"
        self.assertEqual(self.withheld(), (["usage_is_gateway_estimate"],) * 2)
        self.assertEqual(self.request("t2")["observed_usage"]["source"], "gateway_estimate")
        for request in self.host["requests"]:
            request["usage_source"] = "provider_reported"
        self.assertEqual(self.withheld(), ([], []))
        for request in self.host["requests"]:
            del request["usage_source"]
        self.assertEqual(self.withheld(), (["usage_unknown"],) * 2)
        self.assertIsNone(self.request("t2")["observed_usage"])

    def test_only_the_exact_winner_matches(self):
        # A losing hedge on the recommended pair has usage, a layout and an attestation.
        self.assertEqual(self.request("t3"), "served_by_another_pair")
        self.assertEqual(self.request("t4"), "missing_final")
        self.trace.remove(self.event(event_id="e2"))
        self.assertEqual(self.request("t2"), "missing_served_attempt")

    def test_layout_of_another_attempt_is_not_shown(self):
        for key, value in (("attempt_id", "try9"), ("event_id", "e9")):
            with self.subTest(key=key):
                layout = self.decision("t2")["layout"]
                kept, layout[key] = layout[key], value
                self.assertIsNone(self.request("t2")["emitted_layout"])
                layout[key] = kept

    def test_other_decisions_and_pairs_are_not_promoted(self):
        # Another plan of the same request, with its own recommendation, was not the one delivered.
        other = {**copy.deepcopy(self.decision("t2")), "decision_id": "d2-other"}
        for segment in other["segments"]:
            segment["ttl"] = "5m"
        self.decisions["decisions"].insert(0, other)
        self.assertEqual(self.request("t2")["estimated"]["share_1h"], .75)
        self.decisions["decisions"].remove(self.decisions["decisions"][2])
        self.assertEqual(self.request("t2"), "recommendation_is_for_another_decision")
        other["decision_id"] = "d2"
        self.assertEqual(self.request("t2")["estimated"]["share_1h"], 0)
        other["recommended"] = ALTERNATE
        self.assertEqual(self.request("t2"), "recommendation_is_for_another_pair")
        self.decisions["decisions"].remove(other)
        self.assertEqual(self.request("t2"), "missing_recommendation")

    def test_failed_and_cancelled_delivery_keep_no_usage(self):
        final = self.event(event="outcome_final", request_id="t2")
        for key in ("served_attempt_id", "served_attempt_event_id", "actual"):
            del final[key]
        for outcome, reason in (("failed", "delivery_failure"), ("cancelled", "delivery_cancelled")):
            final["outcome"] = outcome
            self.assertEqual(self.request("t2"), reason)

    def test_conflicting_or_unsupported_manifests_fail_closed(self):
        def edit(path, value):
            def apply(decision):
                *parents, last = path
                for key in parents:
                    decision = decision[key]
                decision[last] = value
            return apply

        points = ("layout", "breakpoints")
        for change in (
            edit(("segments",), []),
            edit(("segments", 0, "estimated_tokens"), 0),
            edit(("segments", 0, "estimated_tokens"), True),
            edit(("segments", 0, "ttl"), "24h"),
            edit(("segments", 0, "segment"), "system"),
            edit(("segments", 0, "text"), "SECRET"),
            edit(("prompt",), "SECRET"),
            edit(("decision_id",), "d1"),
            edit(("request_id",), "elsewhere"),
            edit(("capabilities", "max_breakpoints"), 1),
            edit(("capabilities", "ttl_options"), ["5m"]),
            edit((*points, 1, "segment"), "user"),
            edit((*points, 0, "ttl"), "5m"),
            edit((*points, 0, "ttl"), ["1h"]),
        ):
            self.setUp()
            change(self.decision("t2"))
            with self.assertRaises(ValueError) as caught:
                self.run_report()
            self.assertNotIn("SECRET", str(caught.exception))
        for key, value in (("gateway", "another-gateway"), ("schema", "v0"), ("decisions", {}),
                           ("write_tariffs", self.decisions["write_tariffs"] * 2),
                           ("write_tariffs", [{**PRIMARY, "usd_per_mtok_5m": 1.25}]),
                           ("write_tariffs", [{**PRIMARY, "usd_per_mtok_5m": -1, "usd_per_mtok_1h": 2}])):
            self.setUp()
            self.decisions[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.run_report()
        # The trace says that decision d2 is of request t2.
        self.setUp()
        self.decision("t2")["request_id"] = "t1"
        with self.assertRaises(ValueError):
            self.run_report()

    def test_accepted_writes_contradict_an_unavailable_tier(self):
        # 8,000 accepted write tokens: `long` at 1h, so the rest at 5m; None is an unknown split.
        for options, long, refused in (
            (["1h"], 4000, True), (["1h"], 0, True), (["1h"], 8000, False), (["1h"], None, False),
            (["5m"], 4000, True), (["5m"], 8000, True), (["5m"], 0, False), (["5m"], None, False),
        ):
            for price in (1.25, 0):  # a free tier is still a tier that the pair lacks
                self.setUp()
                self.decisions["write_tariffs"][0].update(usd_per_mtok_5m=price, usd_per_mtok_1h=price)
                decision, usage = self.decision("t2"), self.event(event_id="e2")["usage"]
                del decision["layout"]
                decision["capabilities"]["ttl_options"] = options
                usage["cache_write_1h_tokens"] = long
                if long is None:
                    del usage["cache_write_1h_tokens"]
                with self.subTest(options=options, long=long, price=price):
                    if refused:
                        with self.assertRaises(ValueError):
                            self.run_report()
                    elif long is None:
                        self.assertEqual(self.withheld(), (["write_1h_unknown"],) * 2)
                    else:
                        self.assertEqual(self.request("t2")["modeled_write_only_charge"],
                                         {"usd": 8000 * price / 1_000_000, "withheld": []})
        for options in (["5m"], ["1h"]):
            self.setUp()
            decision, usage = self.decision("t2"), self.event(event_id="e2")["usage"]
            del decision["layout"]
            decision["capabilities"]["ttl_options"] = options
            usage.update(cache_write_tokens=0, cache_write_1h_tokens=0)
            with self.subTest(options=options, writes=0):
                self.assertEqual(self.withheld(), (["no_cache_writes"], []))

    def test_exporter_rows_have_no_calibration_fields(self):
        rows, _ = export_v2.export(self.host, map(json.dumps, self.trace))
        self.assertEqual({key for row in rows for key in row}, {
            "schema", "experiment_id", "gateway", "evidence", "request_id", "case_id", "arm",
            "status", "usage", "selected_route", "served_route"})

    def test_command_line(self):
        def run(*paths):
            return subprocess.run([sys.executable, "-B", str(HERE / "tier_calibration.py"), *map(str, paths)],
                                  capture_output=True, text=True)

        done = run(*PATHS)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(json.loads(done.stdout), self.run_report())
        # Overlapping rotations are one receipt each.
        self.assertEqual(run(*PATHS, PATHS[2]).stdout, done.stdout)
        with tempfile.TemporaryDirectory() as folder:
            complete = Path(folder) / "host.json"
            complete.write_text(json.dumps({**self.host, "requests": self.host["requests"][:2]}))
            only = Path(folder) / "decisions.json"
            only.write_text(json.dumps({**self.decisions, "decisions": self.decisions["decisions"][:2]}))
            self.assertEqual(run(complete, only, PATHS[2]).returncode, 0)
            broken = Path(folder) / "broken.json"
            broken.write_text('{"prompt": "SECRET", "prompt": 1}')
            for paths in ((PATHS[0], broken, PATHS[2]), (PATHS[0], Path(folder) / "none", PATHS[2])):
                failed = run(*paths)
                self.assertEqual((failed.returncode, failed.stdout), (1, ""))
                self.assertNotIn("SECRET", failed.stderr)


if __name__ == "__main__":
    unittest.main()
