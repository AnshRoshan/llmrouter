"""Independent per-arm first-dispatch diagnostic controls."""
from __future__ import annotations

import json
from itertools import product
from pathlib import Path
import subprocess
import sys
import unittest

import export_v2
import report as subject

HERE = Path(__file__).parent
FIXTURE = HERE / "example.first-dispatch.synthetic.jsonl"
A = {"provider": "mock-a", "model": "smoke-model", "backend": "backend-a"}
B = {"provider": "mock-b", "model": "smoke-model", "backend": "backend-b"}
C = {"provider": "mock-a", "model": "smoke-model", "backend": "backend-c"}
UNKNOWN_BACKEND = {"provider": "mock-a", "model": "smoke-model"}
CLASSES = ("match", "different", "unknown")


def raw(i=0, **fields):
    return {"schema": subject.SCHEMA, "experiment_id": "synthetic-test", "gateway": "local",
            "case_id": str(i), "request_id": str(i), "evidence": "synthetic",
            "arm": "sidecar", "status": "success", **fields}


def summary(*rows):
    out = subject.report((subject.validate(r, first_dispatch=True) for r in rows), first_dispatch=True)
    return out["groups"][0]["arms"]["sidecar"]["first_dispatch_diagnostic"]


def cli(*args, stdin=None):
    return subprocess.run([sys.executable, "-ISB", subject.__file__, *args], input=stdin,
                          capture_output=True, timeout=10)


class FirstDispatchTest(unittest.TestCase):
    def test_native_429_fixture_distinguishes_switch_reordering_from_fallback(self):
        # Independent observed per-turn anchors; aggregate counts alone
        # would not catch a reordered or misattributed fixture.
        rows = [json.loads(line) for line in FIXTURE.read_text().splitlines()]
        series = {
            "quota-native-scripted-stay": ("aaabb", "aaabb", "aabbb", [3]),
            "quota-native-scripted-switch": ("aaaaa", "aaabb", "aabbb", [3]),
            "quota-native-unchanged-router": ("bbbbb", "bbbbb", "bbbbb", []),
        }
        for name, expected in series.items():
            arm_rows = [r for r in rows if r["experiment_id"] == name]
            self.assertEqual([r["case_id"] for r in arm_rows], [f"turn-{i}" for i in range(1, 6)])
            for field, routes in zip(("selected_route", "first_attempt_route", "served_route"), expected[:3]):
                self.assertEqual([r[field] for r in arm_rows], [A if k == "a" else B for k in routes])
            self.assertEqual([i for i, r in enumerate(arm_rows, 1) if r["fallback"]], expected[3])
        result = cli("--first-dispatch", str(FIXTURE))
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        groups = {g["experiment_id"]: g for g in json.loads(result.stdout)["groups"]}
        self.assertEqual(set(groups), {"quota-native-unchanged-router",
                                       "quota-native-scripted-stay", "quota-native-scripted-switch"})
        expected = {"quota-native-unchanged-router": (5, 0, 0),
                    "quota-native-scripted-stay": (4, 1, 0),
                    "quota-native-scripted-switch": (2, 1, 2)}
        for group_name, (both, later, earlier) in expected.items():
            arm = groups[group_name]["arms"]["sidecar"]
            d = arm["first_dispatch_diagnostic"]
            self.assertEqual(arm["requests"], 5)
            self.assertEqual(d["first_attempt_routes_observed"], 5)
            self.assertEqual(d["selected_vs_first_attempt_match"],
                             {"observed": 5, "missing": 0, "true": both+later, "rate": (both+later)/5})
            self.assertEqual(d["first_attempt_vs_served_match"],
                             {"observed": 5, "missing": 0, "true": both+earlier, "rate": (both+earlier)/5})
            matrix = d["agreement_patterns"]
            self.assertEqual(matrix, {
                "match": {"match": both, "different": later, "unknown": 0},
                "different": {"match": earlier, "different": 0, "unknown": 0},
                "unknown": {"match": 0, "different": 0, "unknown": 0}})
            # Existing fallback and selected-vs-served independent metrics.
            self.assertEqual(arm["fallback"]["true"], later)
            self.assertEqual(arm["selected_vs_served_match"]["true"], both)
            # Stipulated unit ledger is not USD; no cost was invented.
            self.assertEqual(arm["cost"]["rows_with_cost"], 0)
            self.assertEqual(groups[group_name]["arms"]["native_baseline"]["requests"], 0)
            self.assertEqual(groups[group_name]["paired_comparison"]["matched_cases"], 0)

    def test_all_nine_independent_patterns(self):
        rows = []
        for i, (left, right) in enumerate(product(CLASSES, repeat=2)):
            adjacent = {"match": A, "different": B, "unknown": None}
            rows.append(raw(i, selected_route=adjacent[left], first_attempt_route=A,
                            served_route=adjacent[right]))
        d = summary(*rows)
        self.assertEqual(d["agreement_patterns"], {a: dict.fromkeys(CLASSES, 1) for a in CLASSES})
        for key in ("selected_vs_first_attempt_match", "first_attempt_vs_served_match"):
            self.assertEqual(d[key], {"observed": 6, "missing": 3, "true": 3, "rate": .5})

    def test_exact_backend_and_unknown_partial_identity(self):
        # Known provider/model difference is definite; equal provider/model
        # without both backend IDs cannot establish an exact deployment match.
        d = summary(
            raw(0, selected_route=A, first_attempt_route=C, served_route=C),
            raw(1, selected_route=A, first_attempt_route=UNKNOWN_BACKEND, served_route=A),
            raw(2, selected_route=UNKNOWN_BACKEND, first_attempt_route=UNKNOWN_BACKEND,
                served_route=UNKNOWN_BACKEND),
            raw(3, selected_route=B, first_attempt_route=UNKNOWN_BACKEND, served_route=B),
        )
        self.assertEqual(d["agreement_patterns"]["different"]["match"], 1)
        self.assertEqual(d["agreement_patterns"]["unknown"]["unknown"], 2)
        self.assertEqual(d["agreement_patterns"]["different"]["different"], 1)

    def test_no_inference_from_served_attempt_count_failure_or_cache(self):
        d = summary(
            raw(0, selected_route=A, served_route=B, fallback=True,
                attempts=[{"actual": A}, {"actual": B}]),
            raw(1, selected_route=A, served_route=A, fallback=False),
            raw(2, selected_route=A, first_attempt_route=B, served_route=B, response_cache_hit=True),
            raw(3, selected_route=A, first_attempt_route=B, served_route=B, status="failure"),
            raw(4, selected_route=A, first_attempt_route=A, status="cancelled"),
            raw(5, selected_route=A, first_attempt_route=None, served_route=B),
        )
        self.assertEqual(d["response_cache_hit_requests"], 1)
        self.assertEqual(d["first_attempt_routes_observed"], 2)
        self.assertEqual(d["first_attempt_vs_served_match"],
                         {"observed": 0, "missing": 6, "true": 0, "rate": None})
        self.assertEqual(d["agreement_patterns"]["unknown"]["unknown"], 4)
        self.assertEqual(d["agreement_patterns"]["different"]["unknown"], 1)
        self.assertEqual(d["agreement_patterns"]["match"]["unknown"], 1)

    def test_v2_export_does_not_infer_first_dispatch_from_retained_receipts(self):
        manifest = json.loads((HERE / "example.v2-host.synthetic.json").read_text())
        receipts = (HERE / "example.v2-trace.synthetic.jsonl").read_text().splitlines()
        for input_order in (receipts, list(reversed(receipts))):
            with self.subTest(reversed=input_order != receipts):
                rows, coverage = export_v2.export(manifest, input_order)
                self.assertGreater(coverage["exported_requests"], 0)
                self.assertTrue(all("first_attempt_route" not in r for r in rows))
                extended = subject.report((subject.validate(r, first_dispatch=True) for r in rows),
                                          first_dispatch=True)
                for group in extended["groups"]:
                    for arm in group["arms"].values():
                        d = arm["first_dispatch_diagnostic"]
                        self.assertEqual(d["first_attempt_routes_observed"], 0)
                        self.assertEqual(d["agreement_patterns"]["unknown"]["unknown"], arm["requests"])
        # The v2 host manifest is a separate strict contract; its current
        # fields do not establish first dispatch. Do not smuggle new authority
        # into that exporter via an unrecognized field.
        manifest["requests"][0]["first_attempt_route"] = A
        with self.assertRaises(ValueError):
            export_v2.export(manifest, receipts)

    def test_default_output_unchanged_and_can_combine_opt_in_flags(self):
        a = cli(str(FIXTURE))
        b = cli("--first-dispatch", "--paired-outcomes", str(FIXTURE))
        old_rows = []
        for row in FIXTURE.read_text().splitlines():
            value = json.loads(row)
            value.pop("first_attempt_route")
            old_rows.append(json.dumps(value))
        c = cli("-", stdin=("\n".join(old_rows)+"\n").encode())
        self.assertEqual((a.returncode, b.returncode, c.returncode), (0, 0, 0))
        self.assertEqual(a.stdout, c.stdout)
        extended = json.loads(b.stdout)
        for g in extended["groups"]:
            g["paired_comparison"].pop("paired_outcome_diagnostic")
            for s in g["arms"].values():
                s.pop("first_dispatch_diagnostic")
        self.assertEqual(extended, json.loads(a.stdout))
        self.assertNotIn("first_attempt_route", subject.validate(raw(first_attempt_route=A)))

    def test_group_boundaries_and_malformed_opt_in_input(self):
        rows = [raw(0, selected_route=A, first_attempt_route=A),
                raw(0, evidence="actual_provider", selected_route=A, first_attempt_route=B),
                raw(0, gateway="other", first_attempt_route=A),
                raw(0, experiment_id="other", first_attempt_route=A),
                raw(0, arm="native_baseline", first_attempt_route=A)]
        extended = subject.report((subject.validate(r, first_dispatch=True) for r in rows), first_dispatch=True)
        self.assertEqual(len(extended["groups"]), 4)
        self.assertEqual(sum(g["arms"]["sidecar"]["requests"] for g in extended["groups"]), 4)
        self.assertEqual(sum(g["arms"]["native_baseline"]["requests"] for g in extended["groups"]), 1)
        # Unknown optional fields have no effect outside the explicit mode.
        bad = raw(first_attempt_route={"provider": "secret-marker", "model": False})
        payload = ("\n"+json.dumps(bad)+"\n").encode()
        ordinary, optin = cli("-", stdin=payload), cli("--first-dispatch", "-", stdin=payload)
        self.assertEqual(ordinary.returncode, 0)
        self.assertEqual((optin.returncode, optin.stdout), (2, b""))
        self.assertIn(b"line 2: first_attempt_route.model", optin.stderr)
        self.assertNotIn(b"secret-marker", optin.stderr)
        # Duplicate case/request still fails before producing partial output.
        duplicate = ("\n".join(json.dumps(r) for r in (rows[0], rows[0]))).encode()
        self.assertEqual(cli("--first-dispatch", "-", stdin=duplicate).returncode, 2)


if __name__ == "__main__":
    unittest.main()
