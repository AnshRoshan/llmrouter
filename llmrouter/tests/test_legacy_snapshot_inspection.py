"""Read-only source inspection, never snapshot restore or migration."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "llmrouter/scripts/inspect_legacy_snapshot.py"
FIXTURES = Path(__file__).parent / "fixtures"
SPEC = importlib.util.spec_from_file_location("inspect_legacy_snapshot", SCRIPT)
subject = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(subject)

SECRET = "private-fixture-identifier-do-not-emit"
PINS = {
    "node": "07d806d2f8930aedb2b45fd00e267ec01adf735e9e9dc7868f25516da2175ff0",
    "python": "5befd4bc875238de3c1ab325c2d15f38997255c3b6eb36639b58893cfbbfe17c",
}


def snapshot(**fields):
    return {"format": "llmrouter-state-v1", "version": 1, "saved_wall": 1_000_000,
            "sessions": {}, **fields}


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


def cli(path, *options):
    return subprocess.run([sys.executable, "-ISB", str(SCRIPT), str(path), *options],
                          capture_output=True, timeout=10)


class LegacySnapshotInspectionTest(unittest.TestCase):
    def test_actual_sdk_fixtures_agree_on_bound_but_not_sections(self):
        for runtime, pin in PINS.items():
            with self.subTest(runtime=runtime), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / "state.json"
                raw = (FIXTURES / f"legacy-inspection-{runtime}.json").read_bytes()
                source.write_bytes(raw)
                before = source.stat().st_mtime_ns
                self.assertEqual(hashlib.sha256(raw).hexdigest(), pin)
                result = cli(source, "--expected-sha256", pin)
                self.assertEqual((result.returncode, result.stderr), (0, b""))
                plain = json.loads(result.stdout)
                self.assertEqual(plain["source_sha256"], pin)
                self.assertEqual(plain["source_size_bytes"], len(raw))
                self.assertTrue(plain["source_sha256_expected_and_matched"])
                self.assertEqual(plain["writer_runtime"], "unknown")
                self.assertEqual(plain["saved_wall_clock_provenance"], "unverified")
                self.assertEqual(plain["sessions"], 1)
                self.assertEqual(plain["session_key_expiry_inventory"]["explicit"]["future_at_save"], 1)
                self.assertIsNone(plain["declared_clock_window"])
                self.assertFalse(plain["warm_import_authorized"])
                self.assertEqual(plain["section_counts"]["pair_profile_records"],
                                 1 if runtime == "python" else None)
                self.assertEqual(plain["section_counts"]["counter_fields"],
                                 4 if runtime == "python" else None)
                for uncert, bound in (("99", 1), ("100", 0), ("101", 0)):
                    timed = cli(source, "--declared-elapsed-s", "3500",
                                "--clock-uncertainty-s", uncert)
                    self.assertEqual((timed.returncode, timed.stderr), (0, b""))
                    report = json.loads(timed.stdout)
                    self.assertFalse(report["warm_import_authorized"])
                    self.assertEqual(report["declared_clock_window"], {
                        "clock_provenance": "operator_declared_not_verified",
                        "declared_elapsed_s": 3500, "clock_uncertainty_s": int(uncert),
                        "explicit_future_at_save": 1,
                        "positive_whole_second_bounds": int(bound > 0),
                        "zero_whole_second_bounds": int(bound == 0),
                        "maximum_remaining_whole_seconds_bound": bound,
                    })
                    for private in (b"synthetic-tenant/session-1", b"synthetic-model",
                                    b"synthetic-backend", str(source).encode()):
                        self.assertNotIn(private, timed.stdout)
                self.assertEqual(source.read_bytes(), raw)
                self.assertEqual(source.stat().st_mtime_ns, before)
                self.assertEqual(list(Path(folder).iterdir()), [source])

    def test_all_key_expiry_classes_and_only_explicit_future_bound(self):
        rows = {}
        prefixes = ("sid:", "ctx:", "fp:", "arbitrary:")
        ages = ({"expires_in": -2.5}, {"expires_in": 5},
                {"expires_in": -0.0, "expires_at_set": True}, {})
        for prefix in prefixes:
            for i, row in enumerate(ages):
                rows[f"{prefix}{SECRET}-{i}"] = row
        rows["sid:extra"] = {"expires_in": -3.9}
        rows["sid:"] = {"expires_in": None}
        rows["sid:null"] = {"expires_in": None}
        rows["sid:zero"] = {"expires_in": 0}
        value = snapshot(sessions=rows, pairs={}, counters={}, backend_health={},
                         fingerprints={"map": {}, "seen_by_client": {}},
                         **{SECRET: {"value": SECRET}})
        out = subject.inspect(encode(value), declared_elapsed_s=1, clock_uncertainty_s=1)
        expected = {kind: dict.fromkeys(subject.EXPIRY_KINDS, 1) for kind in subject.KEY_KINDS}
        expected["explicit"]["future_at_save"] += 1
        expected["explicit"]["unknown_or_unset"] += 2
        expected["other"]["unknown_or_unset"] += 1
        self.assertEqual(out["session_key_expiry_inventory"], expected)
        self.assertEqual(sum(sum(r.values()) for r in expected.values()), out["sessions"])
        self.assertEqual(out["declared_clock_window"]["positive_whole_second_bounds"], 1)
        self.assertEqual(out["declared_clock_window"]["zero_whole_second_bounds"], 1)
        self.assertEqual(out["declared_clock_window"]["maximum_remaining_whole_seconds_bound"], 1)
        self.assertEqual(out["section_counts"]["other_top_level_sections"], 1)
        self.assertEqual(out["section_counts"]["pair_profile_records"], 0)
        self.assertEqual(out["writer_runtime"], "unknown")
        self.assertNotIn(SECRET, json.dumps(out))
        self.assertFalse(out["warm_import_authorized"])

    def test_decimal_and_binary64_floor_never_round_up(self):
        raw = encode(snapshot(sessions={"sid:x": {"expires_in": 7}}))
        for age, expected in (
            (b"-0.99999999999999999", 0), (b"-1.99999999999999999", 1),
            (b"-1.00000000000000000000000001", 1), (b"-5e-324", 0),
            (b"-9007199254740991", 9007199254740991),
        ):
            with self.subTest(age=age):
                out = subject.inspect(raw.replace(b'"expires_in":7', b'"expires_in":'+age),
                                      declared_elapsed_s=0, clock_uncertainty_s=0)
                self.assertEqual(out["declared_clock_window"]["maximum_remaining_whole_seconds_bound"],
                                 expected)
        empty = subject.inspect(encode(snapshot()), declared_elapsed_s=0, clock_uncertainty_s=0)
        self.assertIsNone(empty["declared_clock_window"]["maximum_remaining_whole_seconds_bound"])
        self.assertFalse(empty["warm_import_authorized"])

    def test_refuses_ambiguous_or_malformed_input_without_disclosure(self):
        extra = encode(snapshot(sessions={SECRET: {"expires_in": 1}}))
        failures = (
            (b"", "invalid_source_size"),
            (b"\xff", "invalid_json"),
            (b'{"format":"llmrouter-state-v1","form\\u0061t":"llmrouter-state-v1"}', "duplicate_json_field"),
            (extra.replace(b'"expires_in":1', b'"expires_in":1,"expires_\\u0069n":0'), "duplicate_json_field"),
            (encode(snapshot(**{SECRET: "\ud800"})), "invalid_json"),
            (encode(snapshot(**{"unrelated": float("inf")})), "nonfinite_json_number"),
            (extra.replace(b'"expires_in":1', b'"expires_in":1e10000'), "nonfinite_json_number"),
            (encode(snapshot(version=True)), "not_a_legacy_v1_snapshot"),
            (encode(snapshot(version=2, format="llmrouter-state-canonical-v2")), "not_a_legacy_v1_snapshot"),
            (encode(snapshot(writer_runtime="python")), "not_a_legacy_v1_snapshot"),
            (encode(snapshot(identity_namespace="private")), "not_a_legacy_v1_snapshot"),
            (encode(snapshot(saved_wall=-1)), "invalid_saved_wall"),
            (encode(snapshot(saved_wall=None)), "invalid_saved_wall"),
            (encode(snapshot(sessions=[])), "invalid_sessions_section"),
            (encode(snapshot(sessions={SECRET: []})), "invalid_session_shape"),
            (encode(snapshot(sessions={SECRET: {"expires_in": False}})), "invalid_session_expiry"),
            (extra.replace(b'"expires_in":1', b'"expires_in":-1e-10000'), "invalid_session_expiry"),
            (extra.replace(b'"expires_in":1', b'"expires_in":-9007199254740992'), "invalid_session_expiry"),
            (encode(snapshot(sessions={SECRET: {"expires_in": 1, "expires_at_set": True}})), "invalid_session_expiry_marker"),
            (encode(snapshot(sessions={SECRET: {"expires_at_set": True}})), "invalid_session_expiry_marker"),
            (encode(snapshot(sessions={SECRET: {"expires_in": 0, "expires_at_set": False}})), "invalid_session_expiry_marker"),
            (encode(snapshot(fingerprints={"map": []})), "invalid_section_shape"),
            (encode(snapshot(**{SECRET: [[[[0]]]]})).replace(b"[[[[0]]]]", b"["*65+b"0"+b"]"*65),
             "source_depth_exceeded"),
        )
        with tempfile.TemporaryDirectory(prefix=SECRET) as folder:
            source = Path(folder) / SECRET
            for data, error in failures:
                with self.subTest(error=error):
                    source.write_bytes(data)
                    before = source.stat().st_mtime_ns
                    result = cli(source)
                    self.assertEqual((result.returncode, result.stdout), (2, b""))
                    self.assertEqual(result.stderr, f"legacy snapshot inspection refused: {error}\n".encode())
                    self.assertNotIn(SECRET.encode(), result.stderr)
                    self.assertEqual(source.read_bytes(), data)
                    self.assertEqual(source.stat().st_mtime_ns, before)

    def test_hash_time_args_bounds_and_read_only_regular_file(self):
        with tempfile.TemporaryDirectory(prefix=SECRET) as folder:
            source = Path(folder) / SECRET
            raw = encode(snapshot())
            source.write_bytes(raw)
            before = source.stat().st_mtime_ns
            for opts, error in (
                (("--expected-sha256", "0"*64), "source_sha256_mismatch"),
                (("--expected-sha256", SECRET), "invalid_expected_sha256"),
                (("--declared-elapsed-s", "0"), "invalid_declared_clock_window"),
                (("--clock-uncertainty-s", "0"), "invalid_declared_clock_window"),
                (("--declared-elapsed-s", "-1", "--clock-uncertainty-s", "0"), "invalid_declared_clock_window"),
                (("--declared-elapsed-s", "1.5", "--clock-uncertainty-s", "0"), "invalid_declared_clock_window"),
                (("--declared-elapsed-s", "9007199254740992", "--clock-uncertainty-s", "0"), "invalid_declared_clock_window"),
                (("--"+SECRET,), "invalid_arguments"),
            ):
                result = cli(source, *opts)
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertEqual(result.stderr, f"legacy snapshot inspection refused: {error}\n".encode())
                self.assertEqual(source.read_bytes(), raw)
                self.assertEqual(source.stat().st_mtime_ns, before)
            self.assertEqual(cli(Path(folder)).stderr, b"legacy snapshot inspection refused: source_not_regular_file\n")
            self.assertEqual(cli(Path(folder)/"absent").stderr, b"legacy snapshot inspection refused: source_read_failed\n")
            with source.open("wb") as stream:
                stream.truncate(subject.MAX_BYTES+1)
            self.assertEqual(cli(source).stderr, b"legacy snapshot inspection refused: invalid_source_size\n")
            self.assertEqual(source.stat().st_size, subject.MAX_BYTES+1)


if __name__ == "__main__":
    unittest.main()
