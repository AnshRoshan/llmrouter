"""Actual offline compile/verify CLI journeys and exact review boundaries."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
COMPILER = ROOT / "llmrouter/scripts/compile_fleet_tariffs.py"
VERIFIER = ROOT / "llmrouter/scripts/verify_fleet_tariff_snapshot.py"
BASE = ROOT / "docs/fleet-catalog.base.example.json"
CATALOG = ROOT / "docs/fleet-catalog.example.json"
BASE_PIN = "5d0768b401d785526b6a98fe82ded5652c7f32214c11a7af456c0e3da8e03b3c"
CATALOG_PIN = "6fcaa4ae01f33b1a70715ce2397c1b3ad2e79995cc341403a11d0be3c4b4fc33"
START = "2026-01-01T00:00:00Z"
BOUNDARY = "2026-06-01T00:00:00Z"
LAST = "2026-05-31T23:59:59Z"
NEXT = "2026-07-01T00:00:00Z"
STAMP = "2026-05-01T00:00:00Z"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canon(obj):
    return (json.dumps(obj, ensure_ascii=True, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def cli(script, args):
    return subprocess.run([sys.executable, "-ISB", str(script), *args],
                          capture_output=True, timeout=30)


class TestTariffSnapshotPreflight(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.assertEqual(digest(BASE.read_bytes()), BASE_PIN)
        self.assertEqual(digest(CATALOG.read_bytes()), CATALOG_PIN)

    def compile(self, label, at=START, base=BASE, catalog=CATALOG):
        fleet = self.dir / f"{label}-fleet.json"
        report = self.dir / f"{label}-report.json"
        result = cli(COMPILER, ["--base", str(base), "--base-sha256", digest(base.read_bytes()),
                                "--catalog", str(catalog), "--catalog-sha256", digest(catalog.read_bytes()),
                                "--at", at, "--emit-fleet", str(fleet)])
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        report.write_bytes(result.stdout)
        return {"base": base, "catalog": catalog, "report": report, "fleet": fleet}

    def verify(self, files, at=STAMP, *, pins=None, extra=()):
        args = []
        for name, path in files.items():
            args.extend(("--" + name, str(path), "--" + name + "-sha256",
                         (pins or {}).get(name, digest(path.read_bytes()))))
        before = {p.name: (digest(p.read_bytes()), p.stat().st_mtime_ns)
                  for p in self.dir.iterdir() if p.is_file()}
        result = cli(VERIFIER, [*args, "--at", at, *extra])
        after = {p.name: (digest(p.read_bytes()), p.stat().st_mtime_ns)
                 for p in self.dir.iterdir() if p.is_file()}
        self.assertEqual(after, before, "preflight must not create or modify artifacts")
        return result

    def accept(self, files, at=STAMP):
        result = self.verify(files, at)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stderr, b"")
        out = json.loads(result.stdout)
        self.assertEqual(out["schema"], "llmrouter-tariff-snapshot-review-v1")
        self.assertEqual(out["status"], "matches_reviewed_static_snapshot")
        self.assertEqual(out["check_at_utc"], at)
        for name, key in (("base", "base_fleet_sha256"), ("catalog", "catalog_sha256"),
                          ("report", "compile_report_sha256"), ("fleet", "compiled_fleet_sha256")):
            self.assertEqual(out[key], digest(files[name].read_bytes()))
        self.assertEqual(out["scope"],
                         "operator_pinned_bytes_and_catalog_interval_only_not_provider_or_rollout_validation")
        self.assertEqual(self.verify(files, at).stdout, result.stdout)
        return out

    def refuse(self, files, at=STAMP, message="", *, pins=None, extra=()):
        result = self.verify(files, at, pins=pins, extra=extra)
        self.assertEqual(result.returncode, 2, result.stderr.decode())
        self.assertEqual(result.stdout, b"")
        self.assertIn(message, result.stderr.decode())

    def change(self, files, name, raw):
        path = self.dir / (name + "-changed.json")
        path.write_bytes(raw)
        return {**files, name: path}

    def test_actual_compiler_and_half_open_review_interval(self):
        old = self.compile("old")
        r = self.accept(old, START)
        self.assertEqual((r["compiled_as_of_utc"], r["catalog_next_boundary_utc"]), (START, BOUNDARY))
        self.accept(old, LAST)
        self.refuse(old, "2025-12-31T23:59:59Z", "precedes compiler review")
        for date in (BOUNDARY, "2026-06-01T00:00:01Z", NEXT):
            with self.subTest(date=date):
                self.refuse(old, date, "review interval expired")
        fresh = self.compile("fresh", BOUNDARY)
        self.assertNotEqual(old["fleet"].read_bytes(), fresh["fleet"].read_bytes())
        fresh_out = self.accept(fresh, BOUNDARY)
        self.assertEqual(fresh_out["catalog_next_boundary_utc"], NEXT)
        # The documented literal reviewed-artifact pins, not computed guesses.
        self.assertEqual(fresh_out["compile_report_sha256"],
                         "48d6560903dedb91688d7cdf0e779cc209e2c66cb9acb464f5f08fcff02438a0")
        self.assertEqual(fresh_out["compiled_fleet_sha256"],
                         "bb813cbe6e27fe74a44f3ade549e526e067be47d55f8ab01b2cb56da3b57bfb3")
        self.refuse(fresh, NEXT, "review interval expired")

    def test_same_artifact_bytes_different_provenance_still_expires(self):
        catalog = json.loads(CATALOG.read_bytes())
        catalog["tariffs"][1]["rates"] = deepcopy(catalog["tariffs"][0]["rates"])
        catalog["overrides"] = []
        path = self.dir / "equal-rates.json"
        path.write_bytes(canon(catalog))
        old = self.compile("same-old", LAST, catalog=path)
        new = self.compile("same-new", BOUNDARY, catalog=path)
        self.assertEqual(old["fleet"].read_bytes(), new["fleet"].read_bytes())
        def source(files):
            report = json.loads(files["report"].read_bytes())
            row = next(r for r in report["pairs"] if r["backend_id"] == "cloud-region-a")
            return row["selected"]["provenance"]["source_ref"]
        self.assertEqual((source(old), source(new)), ("fixture-a-first", "fixture-a-second"))
        self.accept(old, LAST)
        self.refuse(old, BOUNDARY, "review interval expired")
        self.accept(new, BOUNDARY)

    def test_each_independently_supplied_byte_pin_is_required(self):
        files = self.compile("pinned")
        for name in files:
            with self.subTest(name=name):
                self.refuse(files, message=f"{name}: SHA-256 mismatch", pins={name: "0" * 64})
                self.refuse(files, message="lowercase SHA-256", pins={name: "NOT-A-DIGEST"})

    def test_repinned_tampered_review_fields_and_fleet_fail(self):
        files = self.compile("approved")
        original = json.loads(files["report"].read_bytes())
        amendments = [
            {"catalog_next_boundary_utc": "2027-01-01T00:00:00Z"},
            {"catalog_next_boundary_utc": None},
            {"compiled_fleet_sha256": "1" * 64},
            {"base_fleet_sha256": "1" * 64},
            {"catalog_sha256": "1" * 64},
            {"extra": "unknown"},
            {"as_of_utc": BOUNDARY},
        ]
        for amendment in amendments:
            with self.subTest(amendment=amendment):
                changed = self.change(files, "report", canon({**original, **amendment}))
                self.refuse(changed, message="does not reproduce exact compiler output")
        # Within an unchanged interval, a different as-of can yield exactly
        # the same bytes as a newly compiled report except for that timestamp.
        # A prior approval pin rejects it, but a new explicit pin of the
        # compiler-equivalent report cannot prove whether anyone reviewed it.
        equivalent = self.change(files, "report", canon({**original, "as_of_utc": STAMP}))
        self.refuse(equivalent, message="report: SHA-256 mismatch",
                    pins={"report": digest(files["report"].read_bytes())})
        fresh = self.compile("same-interval", STAMP)
        self.assertEqual(equivalent["report"].read_bytes(), fresh["report"].read_bytes())
        self.assertEqual(files["fleet"].read_bytes(), fresh["fleet"].read_bytes())
        self.accept(equivalent, STAMP)
        embedded = deepcopy(original)
        embedded["pairs"][0]["selected"]["provenance"]["source_ref"] = "changed-source"
        self.refuse(self.change(files, "report", canon(embedded)), message="does not reproduce exact compiler output")
        self.refuse(self.change(files, "report", files["report"].read_bytes() + b"\n"),
                    message="does not reproduce exact compiler output")
        fleet = json.loads(files["fleet"].read_bytes())
        fleet["pair_tariffs"][0]["input_per_mtok"] += 1
        self.refuse(self.change(files, "fleet", canon(fleet)), message="does not reproduce exact compiler artifact")
        self.refuse(self.change(files, "fleet", files["fleet"].read_bytes() + b"\n"),
                    message="does not reproduce exact compiler artifact")

    def test_changed_current_catalog_or_base_cannot_reuse_old_report(self):
        files = self.compile("approved")
        # Even identical rates and artifact bytes need renewed provenance review.
        catalog = json.loads(CATALOG.read_bytes())
        catalog["tariffs"][0]["provenance"]["source_ref"] = "new-source"
        changed = self.change(files, "catalog", canon(catalog))
        self.refuse(changed, message="does not reproduce exact compiler output")
        compiled = self.compile("new-catalog", catalog=changed["catalog"])
        self.assertEqual(compiled["fleet"].read_bytes(), files["fleet"].read_bytes())
        self.accept(compiled)
        base = json.loads(BASE.read_bytes())
        base["backends"][0]["priority"] = 1
        self.refuse(self.change(files, "base", canon(base)), message="does not reproduce exact compiler output")

    def test_strict_report_parse_and_existing_catalog_refusals(self):
        files = self.compile("strict")
        original = files["report"].read_bytes()
        malformed = [b"\xff", b"{", b"[]", b'{"schema":"wrong"}',
                     b'{"schema":"llmrouter-tariff-compile-report-v1","schema":"wrong"}',
                     original.replace(b'"as_of_utc":', b'"as_of_utc":null,"as_of_utc":', 1),
                     original.replace(b'"as_of_utc":', b'"as_of_utc":NaN,"as_of_utc":', 1)]
        for i, raw in enumerate(malformed):
            with self.subTest(report=i):
                self.refuse(self.change(files, "report", raw), message="report:")
        for bad in ("2026-02-30T00:00:00Z", "2026-01-01T00:00:00+00:00", "", "2026-01-01"):
            with self.subTest(at=bad):
                self.refuse(files, bad, "check time:")
        cat = json.loads(CATALOG.read_bytes())
        cat["tariffs"][0]["rates"]["input_per_mtok"] = None
        self.refuse(self.change(files, "catalog", canon(cat)), message="active tariff has unknown rate")
        cat = json.loads(CATALOG.read_bytes())
        cat["tariffs"] = cat["tariffs"][1:]  # missing active interval for A
        self.refuse(self.change(files, "catalog", canon(cat)), message="no active tariff")
        cat = json.loads(CATALOG.read_bytes())
        cat["tariffs"][0]["rates"]["extra"] = 0
        self.refuse(self.change(files, "catalog", canon(cat)), message="unsupported object fields")
        self.refuse(files, message="unrecognized arguments", extra=("--emit-fleet", str(self.dir / "not-written")))

    def test_report_larger_than_one_mib_remains_verifiable(self):
        base, cat = json.loads(BASE.read_bytes()), json.loads(CATALOG.read_bytes())
        retained = cat["retain_v1_pairs"][0]["model_id"]
        # Many compact retain-v1 membership declarations can expand the
        # compiler's review JSON beyond 1 MiB without exceeding fleet bounds.
        for i in range(2200):
            key = f"local-{i:04d}"
            base["backends"].append({"backend_id": key, "models": [retained], "deployment": "self_hosted"})
            cat["retain_v1_pairs"].append({"model_id": retained, "backend_id": key})
        base_file, cat_file = self.dir / "large-base.json", self.dir / "large-catalog.json"
        base_file.write_bytes(canon(base))
        cat_file.write_bytes(canon(cat))
        files = self.compile("large", base=base_file, catalog=cat_file)
        self.assertGreater(files["report"].stat().st_size, 1 << 20)
        self.assertLessEqual(files["fleet"].stat().st_size, 1 << 20)
        self.accept(files)

    def test_report_size_bound_and_nonregular_input_refuse(self):
        files = self.compile("bounds")
        large = self.dir / "oversized-report.json"
        with large.open("wb") as stream:
            stream.truncate((16 << 20) + 1)
        self.refuse({**files, "report": large}, message="report: file exceeds 16 MiB")
        args = []
        for name, path in files.items():
            args.extend(("--" + name, str(self.dir if name == "report" else path),
                         "--" + name + "-sha256", digest(path.read_bytes())))
        result = cli(VERIFIER, [*args, "--at", STAMP])
        self.assertEqual(result.returncode, 2, result.stderr.decode())
        self.assertEqual(result.stdout, b"")
        self.assertIn("report:", result.stderr.decode())
