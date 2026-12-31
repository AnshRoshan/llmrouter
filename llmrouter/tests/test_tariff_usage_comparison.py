"""Actual offline tariff comparison CLI, independent decimal anchors and refusals."""
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "llmrouter/scripts/compare_tariff_usage.py"
FILES = {
    "base": ROOT / "docs/fleet-catalog.base.example.json",
    "catalog": ROOT / "docs/fleet-catalog.example.json",
    "usage": ROOT / "docs/tariff-usage.example.json",
}
PINS = {
    "base": "5d0768b401d785526b6a98fe82ded5652c7f32214c11a7af456c0e3da8e03b3c",
    "catalog": "6fcaa4ae01f33b1a70715ce2397c1b3ad2e79995cc341403a11d0be3c4b4fc33",
    "usage": "11c7dfd4d6e52914152d56c1b5bf56c42d667e0fa089d67a853c00b2fcbc9404",
}
BEFORE = "2026-05-31T23:59:59Z"
AFTER = "2026-06-01T00:00:00Z"
JULY = "2026-07-01T00:00:00Z"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


class TestTariffUsageComparison(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.assertEqual({name: digest(path) for name, path in FILES.items()}, PINS)

    def changed(self, name, value):
        path = self.dir / f"{name}.json"
        path.write_bytes(value if type(value) is bytes else json.dumps(value).encode())
        return {**FILES, name: path}

    def invoke(self, files=FILES, *, before=BEFORE, after=AFTER, pins=None):
        args = []
        for name, path in files.items():
            args += ["--" + name, str(path), "--" + name + "-sha256",
                     (pins or {}).get(name, digest(path))]
        unchanged = {p: (digest(p), p.stat().st_mtime_ns) for p in files.values()}
        listed = sorted(self.dir.iterdir())
        run = subprocess.run([sys.executable, "-ISB", str(SCRIPT), *args,
                              "--before", before, "--after", after], cwd=self.dir,
                             capture_output=True, timeout=30)
        self.assertEqual(unchanged, {p: (digest(p), p.stat().st_mtime_ns) for p in files.values()})
        self.assertEqual(listed, sorted(self.dir.iterdir()))
        return run

    def accept(self, *args, **kwargs):
        result = self.invoke(*args, **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.stdout, self.invoke(*args, **kwargs).stdout)
        return json.loads(result.stdout)

    def refuse(self, *args, message, **kwargs):
        result = self.invoke(*args, **kwargs)
        self.assertEqual(result.returncode, 2, result.stderr.decode())
        self.assertEqual(result.stdout, b"")
        self.assertIn(message, result.stderr.decode())

    def test_cross_boundary_independent_five_lane_ledger(self):
        report = self.accept(pins=PINS)
        self.assertEqual(report["scope"],
            "fixed_declared_exact_pair_usage_flat_tariff_estimate_not_billing_or_routing")
        self.assertEqual(report["usage_sha256"], PINS["usage"])
        self.assertEqual((report["declared_pair_count"], report["omitted_pair_count"]), (3, 0))
        self.assertEqual(report["before_snapshot"]["compiled_fleet_sha256"],
                         "364a3df7e8a3f95e6495ce1c7fec175187473385a9643b1621d17059d2bbcaba")
        self.assertEqual(report["after_snapshot"]["compiled_fleet_sha256"],
                         "bb813cbe6e27fe74a44f3ade549e526e067be47d55f8ab01b2cb56da3b57bfb3")
        self.assertEqual(report["after_snapshot"]["compile_report_sha256"],
                         "48d6560903dedb91688d7cdf0e779cc209e2c66cb9acb464f5f08fcff02438a0")
        self.assertEqual(report["before_snapshot"]["catalog_next_boundary_utc"], AFTER)
        self.assertEqual(report["after_snapshot"]["catalog_next_boundary_utc"], JULY)
        # Not derived from implementation or compiler math: fixed token vector
        # times the stated effective USD/Mtok rates, all five disjoint buckets.
        a, b, retained = report["rows"]
        lanes = ("ordinary_input_tokens", "output_tokens", "cache_read_tokens",
                 "cache_write_5m_tokens", "cache_write_1h_tokens")
        anchors = ((a, ("10", "0.4", "0.75", "1.1", "1"), ("9", "0.6", "0.75", "1", "0.9")),
                   (b, ("0.4", "0.8", "4", "0.15", "0.1"), ("0.3", "0.7", "3", "0.1", "0.08")),
                   (retained, ("0.1", "0.2", "0", "0", "0"), ("0.1", "0.2", "0", "0", "0")))
        for row, old, new in anchors:
            for lane, before, after in zip(lanes, old, new):
                actual = row["lane_estimates_usd"][lane]
                self.assertEqual(actual["before_usd"], before)
                self.assertEqual(actual["after_usd"], after)
                self.assertEqual(Decimal(actual["after_minus_before_usd"]), Decimal(after)-Decimal(before))
            self.assertEqual(Decimal(row["estimate_usd"]["before_usd"]), sum(map(Decimal, old)))
            self.assertEqual(Decimal(row["estimate_usd"]["after_usd"]), sum(map(Decimal, new)))
        self.assertEqual(report["declared_usage_estimate_usd"],
                         {"before_usd": "19", "after_usd": "16.73", "after_minus_before_usd": "-2.27"})
        self.assertEqual(b["after_tariff"]["mode"], "operator_override")
        self.assertEqual(retained["after_tariff"]["mode"], "retain_v1")
        self.assertIsNone(retained["after_tariff"]["selected"])
        self.assertFalse(a["after_tariff"]["selected"]["source_document_verified"])
        self.assertTrue(a["selection_changed"])
        self.assertTrue(a["rates_changed"])
        self.assertFalse(retained["selection_changed"])
        self.assertFalse(retained["rates_changed"])
        # Override expiry restores original B row, not stale override pricing.
        july = self.accept(before=AFTER, after=JULY)
        self.assertEqual(july["rows"][1]["after_tariff"]["mode"], "catalog_tariff")
        self.assertEqual(july["declared_usage_estimate_usd"],
                         {"before_usd": "16.73", "after_usd": "18", "after_minus_before_usd": "1.27"})

    def test_same_interval_and_equal_rates_different_declared_provenance(self):
        unchanged = self.accept(before="2026-05-01T00:00:00Z", after=BEFORE)
        self.assertEqual(unchanged["declared_usage_estimate_usd"]["after_minus_before_usd"], "0")
        self.assertEqual(unchanged["before_snapshot"]["compiled_fleet_sha256"],
                         unchanged["after_snapshot"]["compiled_fleet_sha256"])
        self.assertTrue(all(not r["selection_changed"] and not r["rates_changed"] for r in unchanged["rows"]))
        catalog = json.loads(FILES["catalog"].read_bytes())
        catalog["tariffs"][1]["rates"] = deepcopy(catalog["tariffs"][0]["rates"])
        catalog["overrides"] = []
        report = self.accept(self.changed("catalog", catalog))
        self.assertEqual(report["before_snapshot"]["compiled_fleet_sha256"],
                         report["after_snapshot"]["compiled_fleet_sha256"])
        self.assertNotEqual(report["before_snapshot"]["compile_report_sha256"],
                            report["after_snapshot"]["compile_report_sha256"])
        self.assertTrue(report["rows"][0]["selection_changed"])
        self.assertFalse(report["rows"][0]["rates_changed"])
        self.assertEqual(report["declared_usage_estimate_usd"]["after_minus_before_usd"], "0")

    def test_zero_declared_usage_does_not_infer_omitted_pairs(self):
        usage = json.loads(FILES["usage"].read_bytes())
        usage["rows"] = [usage["rows"][0]]
        usage["rows"][0] = {k: 0 if k.endswith("tokens") else v for k, v in usage["rows"][0].items()}
        report = self.accept(self.changed("usage", usage))
        self.assertEqual((report["declared_pair_count"], report["omitted_pair_count"]), (1, 2))
        self.assertEqual(report["declared_usage_estimate_usd"],
                         {"before_usd": "0", "after_usd": "0", "after_minus_before_usd": "0"})
        self.assertTrue(report["rows"][0]["rates_changed"])

    def test_refuses_unknown_or_ambiguous_usage(self):
        usage = json.loads(FILES["usage"].read_bytes())
        for value in (None, False, -1, 1.5, 1.0, "3", 10**12+1):
            with self.subTest(value=value):
                bad = deepcopy(usage)
                bad["rows"][0]["cache_write_1h_tokens"] = value
                self.refuse(self.changed("usage", bad), message="expected known nonnegative integer")
        for field, mutation, error in (
                ("ordinary_input_tokens", None, "unsupported object fields"),
                ("input_tokens", 2, "unsupported object fields"),
                ("backend_id", "unknown", "unknown configured exact pair")):
            bad = deepcopy(usage)
            if mutation is None:
                del bad["rows"][0][field]
            else:
                bad["rows"][0][field] = mutation
            self.refuse(self.changed("usage", bad), message=error)
        bad = deepcopy(usage)
        bad["rows"].append(deepcopy(bad["rows"][0]))
        self.refuse(self.changed("usage", bad), message="duplicate exact pair")
        self.refuse(self.changed("usage", {**usage, "rows": []}), message="no exact pairs declared")
        self.refuse(self.changed("usage", {**usage, "evidence": "actual_invoice"}), message="expected synthetic")
        self.refuse(self.changed("usage", FILES["usage"].read_bytes().replace(
            b'"output_tokens": 200000,', b'"output_tokens": 200000, "output_tokens": 0,')),
            message="non-strict JSON")

    def test_refuses_unknown_or_non_flat_catalog_even_for_zero_usage(self):
        catalog = json.loads(FILES["catalog"].read_bytes())
        usage = json.loads(FILES["usage"].read_bytes())
        usage["rows"][0]["ordinary_input_tokens"] = 0
        zero_usage = self.changed("usage", usage)["usage"]
        for mutation, error in ((None, "unknown rate"), ({"tier": 2}, "expected flat USD/Mtok")):
            bad = deepcopy(catalog)
            bad["tariffs"][1]["rates"]["input_per_mtok"] = mutation
            self.refuse({**self.changed("catalog", bad), "usage": zero_usage}, message=error)
        self.refuse(after="2027-01-01T00:00:00Z", message="no active tariff")

    def test_small_nonzero_declared_rate_is_not_rounded_to_free(self):
        catalog = json.loads(FILES["catalog"].read_bytes())
        catalog["tariffs"][1]["rates"]["input_per_mtok"] = 1e-323
        usage = json.loads(FILES["usage"].read_bytes())
        usage["rows"] = [usage["rows"][0]]
        usage["rows"][0] = {k: 0 if k.endswith("tokens") else v for k, v in usage["rows"][0].items()}
        usage["rows"][0]["ordinary_input_tokens"] = 10**12
        files = {**self.changed("catalog", catalog), "usage": self.changed("usage", usage)["usage"]}
        report = self.accept(files)
        value = report["declared_usage_estimate_usd"]
        self.assertEqual(value["before_usd"], "10000000")
        self.assertEqual(Decimal(value["after_usd"]), Decimal("1e-317"))
        self.assertNotEqual(value["after_usd"], "0")
        self.assertEqual(value["after_minus_before_usd"], "-9999999." + "9"*317)

    def test_pins_and_explicit_time_order(self):
        for name in PINS:
            self.refuse(pins={name: "0"*64}, message=f"{name}: SHA-256 mismatch")
        self.refuse(after=BEFORE, message="before < after")
        self.refuse(before=AFTER, after=BEFORE, message="before < after")
        self.refuse(before="2026-05-31T23:59:59+00:00", message="expected YYYY-MM-DD")


if __name__ == "__main__":
    unittest.main()
