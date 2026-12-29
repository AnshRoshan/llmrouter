"""Independent invented metadata oracle through the actual source CLI."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
SCRIPT = ROOT / "llmrouter" / "scripts"
AT = "2026-06-01T00:00:00Z"
FLEET_PIN = "bb813cbe6e27fe74a44f3ade549e526e067be47d55f8ab01b2cb56da3b57bfb3"
DECL_PIN = "0ba7c2554082f3dff58b2b96c97e0c1025b3d0bbf0aa36c0ccf90dd2bea08170"
DECL = DOCS / "cache-contract.example.json"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def run(script, args):
    return subprocess.run([sys.executable, "-ISB", str(SCRIPT / script), *map(str, args)],
                          capture_output=True, timeout=30)


class CacheContractAuditTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.fleet = self.dir / "fleet.json"
        # Actual existing CLI emits the reviewed deterministic v2 bytes. The
        # deliberately pinned expected digest comes from independent fixture docs.
        r = run("compile_fleet_tariffs.py", [
            "--base", DOCS / "fleet-catalog.base.example.json",
            "--base-sha256", "5d0768b401d785526b6a98fe82ded5652c7f32214c11a7af456c0e3da8e03b3c",
            "--catalog", DOCS / "fleet-catalog.example.json",
            "--catalog-sha256", "6fcaa4ae01f33b1a70715ce2397c1b3ad2e79995cc341403a11d0be3c4b4fc33",
            "--at", AT, "--emit-fleet", self.fleet])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(digest(self.fleet.read_bytes()), FLEET_PIN)
        self.assertEqual(digest(DECL.read_bytes()), DECL_PIN)
        self.decl = json.loads(DECL.read_bytes())

    def invoke(self, at=AT, doc=None, raw=None, fleet=None, fleet_pin=None, decl_pin=None, error=None):
        path = self.dir / "decl.json"
        if raw is None:
            raw = DECL.read_bytes() if doc is None else json.dumps(doc).encode()
        path.write_bytes(raw)
        fleet = fleet or self.fleet
        before = fleet.read_bytes()
        args = ["--fleet", fleet, "--fleet-sha256", fleet_pin or digest(before),
                "--declarations", path, "--declarations-sha256", decl_pin or digest(raw), "--at", at]
        r = run("audit_cache_contract.py", args)
        self.assertEqual(fleet.read_bytes(), before)
        self.assertEqual(path.read_bytes(), raw)
        if error is not None:
            self.assertEqual(r.returncode, 2, r.stdout[:500])
            self.assertFalse(r.stdout)
            self.assertIn(error, r.stderr.decode())
            self.assertNotIn(b"Traceback", r.stderr)
            return
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(r.stderr)
        return json.loads(r.stdout)

    def test_exact_same_model_two_different_declared_lifecycles(self):
        r = self.invoke(fleet_pin=FLEET_PIN, decl_pin=DECL_PIN)
        self.assertEqual(r, self.invoke())
        self.assertEqual(r["counts"], {"limited_shape_match_not_verified": 1, "mismatch": 1, "unknown": 1})
        self.assertEqual((r["fleet_sha256"], r["declarations_sha256"]), (FLEET_PIN, DECL_PIN))
        a, b, local = r["pairs"]
        self.assertEqual([x["backend_id"] for x in r["pairs"]],
                         ["cloud-region-a", "cloud-region-b", "local-region-a"])
        expected = {"ttl_seconds": [300, 3600], "read_refresh": "same_tier_restart",
                    "mixed_ttl": True, "min_cacheable_tokens": 1024, "max_breakpoints": 4}
        for x in (a, b):
            self.assertEqual(x["configured_model_metadata"], expected)
            self.assertEqual(x["configured_rate_basis"], "flat_exact_pair")
        self.assertEqual(local["configured_rate_basis"], "retained_v1")
        self.assertEqual(a["status"], "limited_shape_match_not_verified")
        self.assertEqual((a["mismatches"], a["unknown_fields"]), ([], []))
        self.assertEqual(b["status"], "mismatch")
        self.assertEqual(set(b["mismatches"]), {"ttl_seconds", "read_refresh", "max_breakpoints",
                                                "retention_kind", "flat_five_lane_shape"})
        self.assertEqual(b["unknown_fields"], ["min_cacheable_tokens"])
        self.assertEqual(local["reason"], "missing_declaration")
        for x in (a, b, local):
            self.assertEqual(x["physical_cache_residency"], "unknown")
            self.assertFalse(x["source_document_verified"])
            self.assertFalse(x["placement_compared"])
            self.assertNotIn("rate", x)

    def test_half_open_date_and_unknown_fields_and_missing_records(self):
        for at in ("2026-05-31T23:59:59Z", "2026-07-01T00:00:00Z"):
            with self.subTest(at=at):
                r = self.invoke(at=at)
                self.assertEqual(r["counts"]["unknown"], 3)
                self.assertEqual(r["pairs"][0]["reason"], "outside_declared_validity")
        doc = deepcopy(self.decl)
        doc["records"][0]["provenance"]["recorded_at_utc"] = "2026-06-01T00:00:01Z"
        self.assertEqual(self.invoke(doc=doc)["pairs"][0]["reason"], "declared_after_as_of")
        doc = deepcopy(self.decl)
        doc["records"][0]["placement"] = None
        row = self.invoke(doc=doc)["pairs"][0]
        self.assertEqual((row["status"], row["unknown_fields"]), ("unknown", ["placement"]))
        doc["records"] = []
        self.assertEqual(self.invoke(doc=doc)["counts"]["unknown"], 3)
        self.invoke(at="2026-06-01T00:00:00+00:00", error="expected YYYY")

    def test_every_known_dimension_changes_the_report_and_order_is_irrelevant(self):
        for field, value in (("ttl_seconds", [300]), ("read_refresh", "no_refresh"),
                             ("retention_kind", "best_effort"), ("mixed_ttl", False),
                             ("min_cacheable_tokens", 512), ("max_breakpoints", 5),
                             ("flat_five_lane_shape", False)):
            with self.subTest(field=field):
                doc = deepcopy(self.decl)
                doc["records"][0]["mixed_ttl"] = False
                # For removing one tier, mixed=false is necessary to avoid the
                # rejected contradiction; additional mismatch is acceptable.
                doc["records"][0][field] = value
                r = self.invoke(doc=doc)["pairs"][0]
                self.assertEqual(r["status"], "mismatch")
                self.assertIn(field, r["mismatches"])
        doc = deepcopy(self.decl)
        doc["records"][0]["ttl_seconds"].reverse()
        doc["records"].reverse()
        self.assertEqual(self.invoke(doc=doc)["pairs"][0]["status"], "limited_shape_match_not_verified")

    def test_no_placement_is_not_no_physical_cache(self):
        # No declared placement/control cannot be combined with known
        # positive breakpoints or mixed placement. Both individually fail.
        for mixed, breakpoints in ((True, 4), (True, 0), (False, 4)):
            with self.subTest(mixed=mixed, breakpoints=breakpoints):
                doc = deepcopy(self.decl)
                doc["records"][0].update(placement="none", mixed_ttl=mixed,
                                          max_breakpoints=breakpoints)
                self.invoke(doc=doc, error="contradictory no-placement metadata")
        doc = deepcopy(self.decl)
        a = doc["records"][0]
        # Named request-scope duration without placement is allowed but
        # disagrees with this model's known mixed/4-breakpoint metadata.
        a.update(placement="none", mixed_ttl=False, max_breakpoints=0)
        row = self.invoke(doc=doc)["pairs"][0]
        self.assertEqual(row["status"], "mismatch")
        self.assertEqual(set(row["mismatches"]), {"mixed_ttl", "max_breakpoints"})
        # A separate model has matching zero-breakpoint metadata. This still
        # says nothing about physical cache residency or actual placement.
        local = dict(a, model_id="example/local-small", backend_id="local-region-a",
                     deployment_ref="invented-local", api_scope_ref="invented-local-api",
                     ttl_seconds=[], min_cacheable_tokens=512, read_refresh="no_refresh")
        doc["records"].append(local)
        row = self.invoke(doc=doc)["pairs"][2]
        self.assertEqual(row["status"], "limited_shape_match_not_verified")
        self.assertFalse(row["placement_compared"])
        self.assertEqual(row["physical_cache_residency"], "unknown")

    def test_invalid_and_ambiguous_declarations_fail_closed(self):
        for field, value, message in (
            ("backend_id", "not-in-fleet", "unknown configured exact pair"),
            ("deployment_ref", "https://not-an-opaque-ref", "opaque metadata reference"),
            ("ttl_seconds", [300, 300], "distinct retention tiers"),
            ("ttl_seconds", [True, 3600], "distinct retention tiers"),
            ("ttl_seconds", [300], "contradictory mixed TTL"),
            ("read_refresh", "invented-incompatible-mode", "invalid declared value"),
            ("flat_five_lane_shape", 0, "expected boolean"),
            ("max_breakpoints", 1, "contradictory mixed TTL"),
            ("valid_until", AT, "reversed validity"),
            ("provenance", {"source_ref": "fixture", "source_sha256": "no",
                            "recorded_at_utc": AT}, "declared source digest"),
        ):
            with self.subTest(field=field):
                doc = deepcopy(self.decl)
                doc["records"][0][field] = value
                self.invoke(doc=doc, error=message)
        doc = deepcopy(self.decl)
        doc["records"].append(doc["records"][0])
        self.invoke(doc=doc, error="duplicate exact pair")
        doc = deepcopy(self.decl)
        doc["records"][1]["rates"] = {"input_per_mtok": 0}
        self.invoke(doc=doc, error="unsupported object fields")
        self.invoke(raw=b'{"schema":"x","schema":"y"}', error="duplicate JSON")
        self.invoke(raw=b" "*((1 << 20)+1), error="1 MiB")

    def test_pin_and_fleet_content_binding_are_distinct_and_no_write(self):
        self.invoke(fleet_pin="0"*64, error="SHA-256 mismatch")
        self.invoke(decl_pin="0"*64, error="SHA-256 mismatch")
        changed = self.dir / "changed-fleet.json"
        changed.write_bytes(self.fleet.read_bytes()+b"\n")
        self.invoke(fleet=changed, error="fleet content binding mismatch")
        self.invoke(fleet=DOCS/"fleet-catalog.base.example.json", error="fleet-v2")
        doc = deepcopy(self.decl)
        doc["records"][0]["provenance"]["source_sha256"] = "a"*64
        row = self.invoke(doc=doc)["pairs"][0]
        self.assertFalse(row["source_document_verified"])
        self.assertEqual(row["declaration"]["provenance"]["source_sha256"], "a"*64)


if __name__ == "__main__":
    unittest.main()
