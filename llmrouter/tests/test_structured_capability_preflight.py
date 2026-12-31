"""Actual offline CLI controls for the declared compatibility subset."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "llmrouter/scripts/structured_capability_preflight.py"
FILES = {
    "manifest": ROOT / "integrations/fixtures/structured-capabilities.synthetic.json",
    "pair-snapshot": ROOT / "integrations/fixtures/structured-pairs.synthetic.json",
}
PINS = {
    "manifest": "5b93af48a97c814bb3d200d97bdb427fa7f454f057506042e87c00ee39ba912f",
    "pair-snapshot": "cfbdbcec517882fc2eb876d7735ba30993ffee9ee449d2dd4fbc56a7450bd02a",
}
GENERATION = "a108baeb29749e50bae8bf860ff33183811873b63d4c00a482c183dd473ed8bb"
AT = "2026-01-15T00:00:00Z"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pair(backend):
    return {"model_id": "fixture-chat", "backend_id": backend}


class StructuredPreflightTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.assertEqual({name: digest(path) for name, path in FILES.items()}, PINS)
        self.manifest, self.grant = (json.loads(FILES[name].read_bytes())
                                     for name in ("manifest", "pair-snapshot"))

    def files(self, manifest=None, grant=None):
        paths = dict(FILES)
        for name, value in (("manifest", manifest), ("pair-snapshot", grant)):
            if value is not None:
                path = self.root / f"{name}.json"
                path.write_bytes(value if type(value) is bytes else json.dumps(value).encode())
                paths[name] = path
        return paths

    def run_cli(self, files=FILES, *, require="json_schema_passthrough", at=AT,
                generation=GENERATION, pins=None):
        args = []
        for name, path in files.items():
            args += [f"--{name}", str(path), f"--{name}-sha256",
                     (pins or {}).get(name, digest(path))]
        before = {p: (digest(p), p.stat().st_mtime_ns) for p in files.values()}
        names = sorted(self.root.iterdir())
        result = subprocess.run(
            [sys.executable, "-ISB", str(SCRIPT), *args, "--expected-generation-sha256", generation,
             "--at", at, "--require", require], cwd=self.root, capture_output=True, timeout=10)
        self.assertEqual(names, sorted(self.root.iterdir()))
        self.assertEqual(before, {p: (digest(p), p.stat().st_mtime_ns) for p in files.values()})
        return result

    def report(self, *args, code=0, **kwargs):
        result = self.run_cli(*args, **kwargs)
        self.assertEqual(result.returncode, code, result.stderr.decode())
        self.assertEqual(result.stderr, b"")
        return json.loads(result.stdout)

    def refused(self, *args, **kwargs):
        result = self.run_cli(*args, **kwargs)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(b"private-fixture-marker", result.stderr)

    def test_independent_exact_pair_subset_and_distinct_capabilities(self):
        schema = self.report(pins=PINS)
        obj = self.report(require="json_object", pins=PINS)
        self.assertEqual(schema["scope"], "offline_declared_compatibility_subset_not_authorization_or_dispatch")
        self.assertEqual(schema["candidate_pairs"], [pair("local-alternate")])
        self.assertEqual(schema["excluded_input_pairs"], [{**pair("local-primary"), "reason": "unknown"}])
        self.assertEqual(obj["candidate_pairs"], [pair("local-primary")])
        self.assertEqual(obj["excluded_input_pairs"], [{**pair("local-alternate"), "reason": "unknown"}])
        self.assertEqual(schema["declared_input_pairs"], 2)
        self.assertEqual(schema["configuration_generation_sha256"], GENERATION)
        self.assertEqual(schema["review_until_utc"], "2026-02-01T00:00:00Z")
        self.assertEqual(schema["capability_manifest_sha256"], PINS["manifest"])
        self.assertEqual(schema["pair_snapshot_sha256"], PINS["pair-snapshot"])
        self.assertNotIn("local-denied", json.dumps(schema))
        self.assertEqual(self.run_cli(pins=PINS).stdout, self.run_cli(pins=PINS).stdout)

    def test_unknown_unsupported_unlisted_and_empty_are_not_eligible(self):
        manifest = deepcopy(self.manifest)
        manifest["routes"][1]["json_schema_passthrough"] = "unsupported"
        report = self.report(self.files(manifest), code=3)
        self.assertEqual(report["candidate_pairs"], [])
        self.assertEqual(report["status"], "no_known_compatible_pairs")
        self.assertEqual(report["excluded_input_pairs"], [
            {**pair("local-alternate"), "reason": "unsupported"},
            {**pair("local-primary"), "reason": "unknown"},
        ])
        manifest["routes"].pop(1)
        report = self.report(self.files(manifest), code=3)
        self.assertEqual(report["excluded_input_pairs"][0], {**pair("local-alternate"), "reason": "unlisted"})
        grant = deepcopy(self.grant)
        grant["routes"] = []
        report = self.report(self.files(grant=grant), code=3)
        self.assertEqual(report["candidate_pairs"], [])
        self.assertEqual(report["declared_input_pairs"], 0)

    def test_generation_evidence_and_validity_mismatches_fail_closed(self):
        for generation in ("b" * 64, "private-fixture-marker"):
            self.refused(generation=generation)
        for at in ("2025-12-31T23:59:59Z", "2026-02-01T00:00:00Z", "2026-01-32T00:00:00Z",
                   "2026-01-15T00:00:00+00:00"):
            self.refused(at=at)
        for field, value in (("config_generation_sha256", "b" * 64), ("evidence", "operator_declared"),
                             ("valid_until_utc", AT), ("valid_from_utc", "2026-01-16T00:00:00Z")):
            grant = deepcopy(self.grant)
            grant[field] = value
            self.refused(self.files(grant=grant))
        grant = deepcopy(self.grant)
        grant["valid_until_utc"] = "2026-01-16T00:00:00Z"
        self.assertEqual(self.report(self.files(grant=grant))["review_until_utc"],
                         "2026-01-16T00:00:00Z")

    def test_same_symbolic_pair_with_different_concrete_identity_refused(self):
        for field in ("provider_id", "provider_model"):
            grant = deepcopy(self.grant)
            grant["routes"][1][field] = "private-fixture-marker"
            self.refused(self.files(grant=grant))
        # Even an unsupported candidate with drift is not silently ignored.
        grant = deepcopy(self.grant)
        grant["routes"][0]["provider_model"] = "different-config"
        self.refused(self.files(grant=grant))

    def test_bad_verdict_raw_schema_and_duplicate_decoded_fields_refused(self):
        for value in (None, True, "known", "private-fixture-marker", 1, {}):
            manifest = deepcopy(self.manifest)
            manifest["routes"][0]["json_schema_passthrough"] = value
            self.refused(self.files(manifest))
        manifest = deepcopy(self.manifest)
        del manifest["routes"][0]["json_schema_passthrough"]
        self.refused(self.files(manifest))
        manifest = deepcopy(self.manifest)
        manifest["response_format"] = {"type": "json_schema", "schema": {"description": "private-fixture-marker"}}
        self.refused(self.files(manifest))
        manifest = deepcopy(self.manifest)
        manifest["routes"][0]["provider_model"] = "https://private-fixture-marker"
        self.refused(self.files(manifest))
        duplicate = FILES["manifest"].read_bytes().replace(b'"json_object": "supported"',
            b'"json_object": "supported", "json_\\u006fbject": "unknown"', 1)
        self.refused(self.files(duplicate))
        duplicate = FILES["pair-snapshot"].read_bytes().replace(b'"routes": [',
            b'"routes": [], "r\\u006futes": [', 1)
        self.refused(self.files(grant=duplicate))

    def test_duplicate_pairs_pins_and_input_bounds(self):
        for name in ("manifest", "pair-snapshot"):
            d = deepcopy(self.manifest if name == "manifest" else self.grant)
            d["routes"].append(deepcopy(d["routes"][0]))
            self.refused(self.files(manifest=d) if name == "manifest" else self.files(grant=d))
        self.refused(pins={**PINS, "manifest": "0" * 64})
        self.refused(pins={**PINS, "pair-snapshot": "G" * 64})
        self.refused(self.files(b" " * (1024 * 1024 + 1)))
        self.refused(self.files(b"[" * 2000 + b"]" * 2000))
        self.refused(self.files(b'{"a": Infinity}'))
        self.refused(self.files(b'\xff'))
        self.refused(require="text")
        self.refused(require="private-fixture-marker")
        manifest = deepcopy(self.manifest)
        manifest["routes"] *= 1366  # 4098 rows
        self.refused(self.files(manifest))
        manifest = deepcopy(self.manifest)
        manifest["routes"][0]["model_id"] = "x" * 129
        self.refused(self.files(manifest))
