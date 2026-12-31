"""Run: python -m unittest discover -s llmrouter/eval/gateway -p 'test_*.py'."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
from itertools import product
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import report as subject


def raw(arm="native_baseline", case_id="c1", **fields):
    return {
        "schema": subject.SCHEMA,
        "experiment_id": "test",
        "gateway": "example",
        "case_id": case_id,
        "request_id": f"{arm}-{case_id}",
        "evidence": "synthetic",
        "arm": arm,
        "status": "success",
        **fields,
    }


def run(*rows):
    return subject.report(subject.validate(r) for r in rows)["groups"]


class GatewayReportTest(unittest.TestCase):
    def test_pair_comparison_reports_cost_quality_and_timing(self):
        groups = run(
            raw(latency_ms=100, cost={"source": "fixture", "usd": .02},
                quality=[{"metric": "rubric-v1", "score": 1}]),
            raw("sidecar", latency_ms=80, cost={"source": "fixture", "usd": .01},
                quality=[{"metric": "rubric-v1", "score": .75}]),
        )
        comparison = groups[0]["paired_comparison"]
        self.assertTrue(comparison["complete_pair_coverage"])
        self.assertEqual(comparison["matched_cases"], 1)
        cost = comparison["cost_by_same_source"]["fixture"]
        self.assertEqual(cost["paired_subset_savings_pct"], 50)
        self.assertTrue(cost["full_cohort_comparable"])
        self.assertEqual(comparison["quality_by_same_metric"]["rubric-v1"]["mean_delta"], -.25)
        self.assertEqual(comparison["timing_ms_delta"]["latency_ms"]["p95"], -20)

    def test_paired_outcomes_cli_reveals_offsetting_status_changes(self):
        # Equal success counts and faster all-case mean hide a lost prior
        # success and slower latency for the one comparable timed success.
        rows = [
            raw(case_id="both", latency_ms=100, ttft_ms=30, decision_latency_ms=0),
            raw("sidecar", "both", latency_ms=120, ttft_ms=30, decision_latency_ms=0),
            raw(case_id="regression", latency_ms=1000),
            raw("sidecar", "regression", status="failure", latency_ms=10),
            raw(case_id="recovery", status="failure", latency_ms=500),
            raw("sidecar", "recovery", latency_ms=80),
            raw(case_id="unmeasured", ttft_ms=0),
            raw("sidecar", "unmeasured"),
            raw(case_id="native-only", latency_ms=999),
            raw("sidecar", "sidecar-only", latency_ms=1),
        ]
        payload = "\n".join(json.dumps(row) for row in rows)
        command = [sys.executable, "-ISB", subject.__file__]
        default = subprocess.run(command + ["-"], input=payload,
                                 text=True, capture_output=True, timeout=10)
        result = subprocess.run(command + ["--paired-outcomes", "-"], input=payload,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual((default.returncode, default.stderr), (0, ""))
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        output = json.loads(result.stdout)
        comparison = output["groups"][0]["paired_comparison"]
        diagnostic = comparison.pop("paired_outcome_diagnostic")
        self.assertEqual(output, json.loads(default.stdout))
        self.assertEqual(comparison["matched_cases"], 4)
        self.assertEqual(comparison["native_only_cases"], 1)
        self.assertEqual(comparison["sidecar_only_cases"], 1)
        self.assertFalse(comparison["complete_pair_coverage"])
        self.assertEqual(comparison["request_success_rate_delta"], 0)
        self.assertAlmostEqual(comparison["timing_ms_delta"]["latency_ms"]["mean"], -1390 / 3)
        self.assertEqual(diagnostic, {
            "status_transitions": {
                "success": {"success": 2, "failure": 1, "cancelled": 0},
                "failure": {"success": 1, "failure": 0, "cancelled": 0},
                "cancelled": {"success": 0, "failure": 0, "cancelled": 0},
            },
            "both_successful_cases": 2,
            "matched_cases_not_both_successful": 2,
            "both_successful_timing_ms_delta": {
                "latency_ms": {"observed": 1, "missing": 1, "mean": 20, "p50": 20, "p95": 20},
                "ttft_ms": {"observed": 1, "missing": 1, "mean": 0, "p50": 0, "p95": 0},
                "decision_latency_ms": {"observed": 1, "missing": 1, "mean": 0, "p50": 0, "p95": 0},
            },
        })

    def test_paired_outcomes_all_nine_transitions_and_empty_joint_success(self):
        rows = []
        for index, (native, sidecar) in enumerate(product(subject.STATUSES, repeat=2)):
            case = f"pair-{index}"
            rows += [raw(case_id=case, status=native),
                     raw("sidecar", case, status=sidecar)]

        def diagnostic(rows):
            [group] = subject.report((subject.validate(row) for row in rows),
                                     paired_outcomes=True)["groups"]
            return group["paired_comparison"]["paired_outcome_diagnostic"]

        all_transitions = diagnostic(rows)
        self.assertEqual(all_transitions["status_transitions"], {
            status: {"success": 1, "failure": 1, "cancelled": 1}
            for status in ("success", "failure", "cancelled")
        })
        self.assertEqual(all_transitions["both_successful_cases"], 1)
        self.assertEqual(all_transitions["matched_cases_not_both_successful"], 8)
        for timing in all_transitions["both_successful_timing_ms_delta"].values():
            self.assertEqual(timing, {"observed": 0, "missing": 1,
                                      "mean": None, "p50": None, "p95": None})

        for case_rows in ([raw(), raw("sidecar", status="failure", latency_ms=5)],
                          [raw(), raw("sidecar", "different")]):
            with self.subTest(case_rows=case_rows):
                empty = diagnostic(case_rows)
                self.assertEqual(empty["both_successful_cases"], 0)
                self.assertEqual(empty["matched_cases_not_both_successful"],
                                 int(case_rows[0]["case_id"] == case_rows[1]["case_id"]))
                for timing in empty["both_successful_timing_ms_delta"].values():
                    self.assertEqual(timing, {"observed": 0, "missing": 0,
                                              "mean": None, "p50": None, "p95": None})

    def test_paired_outcomes_preserves_group_boundaries_and_duplicate_rejection(self):
        rows = (
            raw(),
            raw("sidecar", evidence="actual_provider"),
            raw("sidecar", gateway="other"),
            raw("sidecar", experiment_id="second"),
        )
        result = subject.report((subject.validate(row) for row in rows), paired_outcomes=True)
        self.assertEqual(len(result["groups"]), 4)
        for group in result["groups"]:
            comparison = group["paired_comparison"]
            self.assertEqual(comparison["matched_cases"], 0)
            self.assertEqual(comparison["paired_outcome_diagnostic"]["both_successful_cases"], 0)
        with self.assertRaisesRegex(ValueError, "duplicate case or request"):
            subject.report((subject.validate(row) for row in (raw(), raw())), paired_outcomes=True)

    def test_paired_savings_overflow_does_not_lose_priced_coverage(self):
        cases = (
            (5e-324, 1.0, None),
            (1.0, 5e-324, 100.0),
            (5e-324, 5e-324, 0.0),
            (5e-324, 0.0, 100.0),
            (0.0, 1.0, None),
            (1e-300, 1.0, -100.0 / 1e-300),
            (.02, .01, 50.0),
        )
        rows = []
        for index, (native, sidecar, expected) in enumerate(cases):
            # Separate experiments avoid aggregation masking the extreme pair.
            experiment = f"extreme-{index}"
            pair = (
                raw(experiment_id=experiment, cost={"source": "fixture", "usd": native}),
                raw("sidecar", experiment_id=experiment, cost={"source": "fixture", "usd": sidecar}),
            )
            rows.extend(pair)
            with self.subTest(native=native, sidecar=sidecar):
                [group] = run(*pair)
                comparison = group["paired_comparison"]
                cost = comparison["cost_by_same_source"]["fixture"]
                self.assertTrue(comparison["complete_pair_coverage"])
                self.assertEqual(comparison["matched_cases"], 1)
                self.assertEqual(cost["paired_costs"], 1)
                self.assertEqual(cost["missing_or_different_source"], 0)
                self.assertTrue(cost["full_cohort_comparable"])
                self.assertEqual(cost["native_observed_total_usd"], native)
                self.assertEqual(cost["sidecar_observed_total_usd"], sidecar)
                self.assertEqual(cost["sidecar_minus_native_usd"], sidecar - native)
                self.assertEqual(cost["paired_subset_savings_pct"], expected)

        # Real offline CLI, using precisely those validated observations.
        result = subprocess.run(
            [sys.executable, "-B", subject.__file__, "-"],
            input="\n".join(json.dumps(row) for row in rows),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), subject.report(subject.validate(row) for row in rows))

    def test_unknown_is_not_zero_or_success(self):
        [group] = run(
            raw(cost={"source": "fixture", "usd": .02},
                usage={"source": "fixture", "total_input_tokens": 200, "input_tokens": 200,
                       "cache_read_tokens": 0}),
            raw(case_id="c2", status="failure"),
            raw("sidecar", cost={"source": "fixture", "usd": .01}),
        )
        base = group["arms"]["native_baseline"]
        self.assertEqual(base["request_success_rate"], .5)
        cost = base["cost"]["by_source"]["fixture"]
        self.assertEqual(cost["observed_total_usd"], .02)
        self.assertEqual(cost["missing"], 1)
        self.assertIsNone(cost["usd_per_successful_request"])
        usage = base["usage"]["by_source"]["fixture"]
        self.assertEqual(usage["cache_read_token_share"]["share"], 0)
        self.assertEqual(usage["prefix_cache_read_hit"]["observed"], 1)
        self.assertIsNone(usage["cache_write_tokens"]["observed_total"])
        self.assertEqual(base["rows_without_quality"], 2)
        self.assertIsNone(base["timing_ms"]["latency_ms"]["p95"])
        comparison = group["paired_comparison"]
        self.assertEqual(comparison["native_only_cases"], 1)
        self.assertFalse(comparison["complete_pair_coverage"])
        self.assertFalse(comparison["cost_by_same_source"]["fixture"]["full_cohort_comparable"])

    def test_coverage_keeps_zero_cost_and_counts_failed_spend(self):
        [group] = run(
            raw(cost={"source": "fixture", "usd": .02}),
            raw(case_id="c2", status="failure", cost={"source": "fixture", "usd": .01}),
            raw(case_id="c3", status="cancelled", cost={"source": "fixture", "usd": 0}),
        )
        native = group["arms"]["native_baseline"]
        self.assertEqual(native["cost"]["by_source"]["fixture"]["usd_per_successful_request"], .03)
        self.assertEqual(native["status"], {"success": 1, "failure": 1, "cancelled": 1})
        self.assertIsNone(group["arms"]["sidecar"]["request_success_rate"])
        self.assertIsNone(group["paired_comparison"]["request_success_rate_delta"])

    def test_routes_track_actual_service_not_prediction(self):
        route = {"provider": "p", "model": "m", "backend": "a"}
        [group] = run(
            raw("sidecar", selected_route=route, served_route={**route, "backend": "b"},
                fallback=True),
            raw("sidecar", "c2", selected_route=route,
                served_route={"provider": "p", "model": "m"}, fallback=False),
            raw("sidecar", "c3", selected_route=route, response_cache_hit=True),
        )
        side = group["arms"]["sidecar"]
        self.assertEqual(side["missing_served_route"], 1)
        self.assertEqual(side["selected_vs_served_match"], {
            "observed": 1, "missing": 2, "true": 0, "rate": 0.0
        })
        self.assertEqual(side["fallback"]["true"], 1)
        self.assertEqual(side["response_cache_hit"]["true"], 1)
        self.assertEqual({r["backend"] for r in side["served_routes"]}, {"b", None})

    def test_evidence_gateways_and_experiment_never_pooled(self):
        records = run(
            raw(),
            raw("sidecar", evidence="actual_provider"),
            raw("sidecar", gateway="other"),
            raw("sidecar", experiment_id="second"),
        )
        self.assertEqual(len(records), 4)
        self.assertTrue(all(g["paired_comparison"]["matched_cases"] == 0 for g in records))

    def test_only_same_cost_source_and_same_quality_metric_compare(self):
        [group] = run(
            raw(evidence="actual_provider", cost={"source": "invoice", "usd": .02},
                quality=[{"metric": "human-v1", "score": 1}]),
            raw("sidecar", evidence="actual_provider", cost={"source": "gateway_estimate", "usd": .01},
                quality=[{"metric": "judge-v2", "score": 0}]),
        )
        comp = group["paired_comparison"]
        self.assertEqual(comp["cost_by_same_source"], {})
        self.assertEqual(comp["quality_by_same_metric"]["human-v1"]["paired_judgments"], 0)
        self.assertIsNone(comp["quality_by_same_metric"]["judge-v2"]["mean_delta"])

    def test_validate_rejects_inconsistent_or_unsafe_metrics(self):
        invalid = [
            {"schema": "v0"},
            {"evidence": "labeled"}, {"arm": "bad"}, {"status": "unknown"},
            {"latency_ms": -1}, {"latency_ms": float("nan")},
            {"latency_ms": False}, {"latency_ms": 1.2, "ttft_ms": 2},
            {"cost": {"source": "invoice", "usd": 0}},
            {"cost": {"source": "fixture", "usd": "0.2"}},
            {"usage": {"source": "fixture", "total_input_tokens": 100, "input_tokens": 30,
                       "cache_read_tokens": 90, "cache_write_tokens": 20}},
            {"usage": {"source": "fixture", "input_tokens": 100, "cache_read_tokens": 80,
                       "cache_write_tokens": 20, "total_input_tokens": 201}},
            {"usage": {"source": "fixture", "cache_write_tokens": 20, "cache_write_1h_tokens": 21}},
            {"usage": {"source": "fixture", "total_input_tokens": 10, "cache_read_tokens": 9,
                       "cache_miss_tokens": 2}},
            {"usage": {"source": "fixture", "input_tokens": True}},
            {"quality": [{"metric": "x", "score": 1.01}]},
            {"quality": [{"metric": "x", "score": 0}, {"metric": "x", "score": 1}]},
            {"fallback": 0},
        ]
        for fields in invalid:
            with self.subTest(fields=fields):
                with self.assertRaises(ValueError):
                    subject.validate(raw(**fields))

    def test_duplicate_and_empty_experiment_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            run(raw(), raw(request_id="new"))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            run(raw(), raw(case_id="c2", request_id="native_baseline-c1"))
        with self.assertRaisesRegex(ValueError, "no gateway observations"):
            subject.report([])

    def test_ledger_event_normalization_disjoint_buckets(self):
        # Fixture of a future ledger-style attempt, not actual traffic.
        # Gateway exporter collapses attempts and enriches approved provider mapping,
        # evidence/source, outcome status and evaluation arm before import.
        ledger = {
            "request_id": "gw-001", "decision_id": "opaque-router-id",
            "event_id": "evt-1", "attempt_id": "try-2",
            "actual": {"model_id": "B", "backend_id": "b"},
            "outcome": "succeeded",
            "usage": {"input_tokens": 2000, "output_tokens": 100, "cache_read_tokens": 8000,
                      "cache_write_tokens": 0, "cache_miss_tokens": 2000, "cache_write_1h_tokens": 0},
            "latency_ms": 800,
        }
        candidate = raw("sidecar", request_id=ledger["request_id"],
                        selected_route={"provider": "p", "model": "A", "backend": "a"},
                        served_route={"provider": "p", "model": ledger["actual"]["model_id"],
                                      "backend": ledger["actual"]["backend_id"]},
                        fallback=True, latency_ms=ledger["latency_ms"],
                        usage={"source": "fixture", **ledger["usage"]})
        normalized = subject.validate(candidate)
        self.assertEqual(normalized["usage"]["total_input_tokens"], 10000)
        self.assertEqual(normalized["usage"]["input_tokens"], 2000)
        self.assertEqual(normalized["usage"]["cache_write_tokens"], 0)
        self.assertEqual(normalized["usage"]["cache_miss_tokens"], 2000)
        [group] = run(candidate)
        side = group["arms"]["sidecar"]
        u = side["usage"]["by_source"]["fixture"]
        self.assertEqual(u["total_input_tokens"]["observed_total"], 10000)
        self.assertEqual(u["cache_read_token_share"]["share"], .8)
        self.assertEqual(u["explicit_cache_hit_token_rate"]["share"], .8)
        self.assertEqual(u["cache_write_1h_tokens"]["observed_total"], 0)
        self.assertEqual(side["served_routes"][0]["model"], "B")
        self.assertEqual(side["selected_vs_served_match"]["true"], 0)
        self.assertEqual(side["cost"]["rows_without_cost"], 1)
        self.assertEqual(side["cost"]["by_source"], {})

    def test_partial_usage_preserves_unknowns_and_explicit_zeroes(self):
        complete = raw(usage={"source": "fixture", "input_tokens": 100,
                              "cache_read_tokens": 20, "cache_write_tokens": 30,
                              "cache_write_1h_tokens": 10, "cache_miss_tokens": 100,
                              "total_input_tokens": 150})
        partial = raw(case_id="c2", usage={"source": "fixture", "input_tokens": 100,
                                           "cache_read_tokens": 0, "cache_write_tokens": None})
        [group] = run(complete, partial)
        u = group["arms"]["native_baseline"]["usage"]["by_source"]["fixture"]
        self.assertEqual(u["total_input_tokens"]["observed"], 1)
        self.assertEqual(u["total_input_tokens"]["observed_total"], 150)
        self.assertEqual(u["prefix_cache_read_hit"]["rate"], .5)
        self.assertEqual(u["cache_read_token_share"]["observed"], 1)
        self.assertEqual(subject.validate(partial)["usage"], {
            "source": "fixture", "input_tokens": 100, "cache_read_tokens": 0})
        self.assertEqual(u["cache_miss_tokens"]["observed"], 1)
        self.assertEqual(u["cache_write_tokens"]["observed_total"], 30)

    def test_partial_input_usage_matches_small_integer_completion_oracle(self):
        # Every observed field is either absent or 0..3. If total is given,
        # unknown buckets cannot exceed it. Otherwise a witness (if feasible)
        # can choose unknown buckets <= max observed, including miss and 1h.
        # The exhaustive oracle checks the wire inequalities directly rather
        # than duplicating the reporter's interval arithmetic.
        fields = ("input_tokens", "cache_read_tokens", "cache_write_tokens",
                  "total_input_tokens", "cache_write_1h_tokens", "cache_miss_tokens")
        billing = fields[:3]
        completions = list(product(range(4), repeat=3))
        for values in product((None, 0, 1, 2, 3), repeat=len(fields)):
            observed = {k: v for k, v in zip(fields, values) if v is not None}
            feasible = any(
                all(observed.get(k, v) == v for k, v in zip(billing, (inp, reads, writes)))
                and observed.get("total_input_tokens", inp + reads + writes) == inp + reads + writes
                and observed.get("cache_write_1h_tokens", 0) <= writes
                and ("cache_miss_tokens" not in observed
                     or writes <= observed["cache_miss_tokens"] <= inp + writes)
                for inp, reads, writes in completions
            )
            with self.subTest(observed=observed):
                usage = {"source": "fixture", **observed}
                if not feasible:
                    with self.assertRaises(ValueError):
                        subject.validate(raw(usage=usage))
                    continue
                expected = dict(usage)
                if all(k in observed for k in billing):
                    expected.setdefault("total_input_tokens", sum(observed[k] for k in billing))
                self.assertEqual(subject.validate(raw(usage=usage))["usage"], expected)

    def test_cache_metadata_impossible_rows_and_unobserved_buckets(self):
        wrong = {"source": "fixture", "input_tokens": 0, "output_tokens": 1,
                 "cache_read_tokens": 90, "cache_write_tokens": 10, "cache_miss_tokens": 0}
        bad = [wrong,
               {"source": "fixture", "input_tokens": 2, "cache_write_tokens": 3, "cache_miss_tokens": 6},
               {"source": "fixture", "input_tokens": 30, "cache_read_tokens": 40,
                "total_input_tokens": 100, "cache_miss_tokens": 10},
               {"source": "fixture", "input_tokens": 0, "cache_read_tokens": 0,
                "total_input_tokens": 2, "cache_miss_tokens": 1},
               {"source": "fixture", "cache_write_1h_tokens": 5, "cache_miss_tokens": 4},
               {"source": "fixture", "cache_read_tokens": 10**18, "cache_miss_tokens": 1},
               {"source": "fixture", "cache_read_tokens": 1, "cache_write_1h_tokens": 10**18}]
        for usage in bad:
            stream = io.StringIO(json.dumps(raw(case_id="prior")) + "\n# comment\n\n"
                                 + json.dumps(raw(usage=usage)) + "\n")
            out, err = io.StringIO(), io.StringIO()
            with self.subTest(usage=usage), patch.object(sys, "stdin", stream), \
                    redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(subject.main(["-"]), 2)
                self.assertTrue(err.getvalue().startswith("invalid observations: line 4:"))
                self.assertEqual(out.getvalue(), "")
        corrected = {**wrong, "cache_miss_tokens": 10}
        [group] = run(raw(usage=corrected))
        metric = group["arms"]["native_baseline"]["usage"]["by_source"]["fixture"]
        self.assertEqual(metric["explicit_cache_hit_token_rate"]["share"], .9)
        partial = {"source": "fixture", "input_tokens": 0, "cache_read_tokens": 0,
                   "total_input_tokens": 2, "cache_miss_tokens": 2, "cache_write_tokens": None}
        self.assertEqual(subject.validate(raw(usage=partial))["usage"],
                         {k: v for k, v in partial.items() if v is not None})
        # No wire safe-integer or input-plus-output cap in this offline format.
        wide = {"source": "fixture", "input_tokens": 10**18, "output_tokens": 10**18,
                "cache_read_tokens": 0, "cache_write_tokens": 0, "cache_miss_tokens": 10**18}
        self.assertEqual(subject.validate(raw(usage=wide))["usage"],
                         {**wide, "total_input_tokens": 10**18})

    def test_decoded_duplicate_json_fields_refused_without_raw_values(self):
        prefix = json.dumps(raw())[:-1]
        cases = (
            ',"cost":null,"cost":{"source":"fixture","usd":0}}',
            ',"cost":{"source":"fixture","usd":0},"cost":null}',
            ',"cost":{"source":"fixture","usd":0},"cost":{"source":"fixture","usd":0}}',
            r',"cost":{"source":"fixture","usd":0.25,"\u0075sd":0}}',
            r',"cost":null,"\u0063ost":{"source":"fixture","usd":0}}',
            ',"request_id":"never-echo-request"}',
            ',"ignored":{"never-echo-key":"never-echo-value","never-echo-key":0}}',
        )
        for suffix in cases:
            stream = io.StringIO(json.dumps(raw(case_id="prior")) + "\n# comment\n\n" + prefix + suffix)
            out, err = io.StringIO(), io.StringIO()
            with self.subTest(suffix=suffix), patch.object(sys, "stdin", stream), \
                    redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(subject.main(["-"]), 2)
                self.assertEqual(err.getvalue(), "invalid observations: line 4: duplicate JSON field\n")
                self.assertEqual(out.getvalue(), "")
        # Ordinary unknown and known zero remain distinct, including on CLI input.
        rows = "\n".join(json.dumps(r) for r in (raw(cost=None), raw(case_id="c2", cost={"source": "fixture", "usd": 0})))
        [group] = subject.report(subject.read_jsonl(io.StringIO(rows)))["groups"]
        cost = group["arms"]["native_baseline"]["cost"]
        self.assertEqual((cost["rows_with_cost"], cost["rows_without_cost"]), (1, 1))
        self.assertEqual(cost["by_source"]["fixture"]["observed_total_usd"], 0)
        self.assertIsNone(cost["by_source"]["fixture"]["usd_per_successful_request"])

    def test_nearest_rank_latency_and_success_latency(self):
        obs = [raw(case_id=str(i), latency_ms=i, status="failure" if i == 20 else "success")
               for i in range(1, 21)]
        [group] = run(*obs)
        base = group["arms"]["native_baseline"]
        self.assertEqual(base["timing_ms"]["latency_ms"]["p95"], 19)
        self.assertEqual(base["timing_ms"]["latency_ms"]["p50"], 10.5)
        self.assertEqual(base["successful_timing_ms"]["latency_ms"]["observed"], 19)

    def test_cli_stdin_output_and_no_raw_content(self):
        rows = [raw(prompt="sensitive test payload"), raw("sidecar")]
        stream = io.StringIO("\n".join(json.dumps(r) for r in rows))
        out = io.StringIO()
        with patch.object(sys, "stdin", stream), redirect_stdout(out):
            self.assertEqual(subject.main(["-"]), 0)
        self.assertNotIn("sensitive test payload", out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["schema"], "llmrouter-gateway-report-v1")

    def test_invalid_json_cli_does_not_echo_raw(self):
        stream = io.StringIO('#comment\n{"secrets":"do not echo"')
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", stream), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(subject.main(["-"]), 2)
        self.assertIn("line 2", err.getvalue())
        self.assertNotIn("do not echo", err.getvalue())
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
