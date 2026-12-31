"""Inspect one legacy snapshot's declared state without restoring or migrating it."""
from __future__ import annotations

import argparse
from decimal import Decimal, ROUND_FLOOR, DecimalException
import hashlib
import json
import math
import os
import re
import stat
import sys

MAX_BYTES = 16 * 1024 * 1024
MAX_DEPTH = 64
MAX_NUMBER = (1 << 53) - 1
KEY_KINDS = ("explicit", "implicit_context", "implicit_fingerprint", "other")
EXPIRY_KINDS = ("future_at_save", "expired_at_save", "due_at_save", "unknown_or_unset")
SECTIONS = {"format", "version", "saved_wall", "sessions", "backend_health",
            "fingerprints", "pairs", "counters"}


class Refused(ValueError):
    """Fixed diagnostic code only; never include source paths or values."""


def _unique(items):
    out = {}
    for key, value in items:
        if key in out:
            raise Refused("duplicate_json_field")
        out[key] = value
    return out


def _nonfinite(_):
    raise Refused("nonfinite_json_number")


def _check_values(item, depth=0):
    if depth > MAX_DEPTH:
        raise Refused("source_depth_exceeded")
    # Bounded recursive iteration adds only O(depth) memory rather than
    # pushing a second full copy of every wide array/object onto a stack.
    if isinstance(item, str):
        item.encode("utf-8", errors="strict")
    elif type(item) in (int, Decimal):
        if not math.isfinite(float(item)):
            raise Refused("nonfinite_json_number")
    elif isinstance(item, dict):
        for key, entry in item.items():
            key.encode("utf-8", errors="strict")
            _check_values(entry, depth+1)
    elif isinstance(item, list):
        for entry in item:
            _check_values(entry, depth+1)


def _document(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise Refused("invalid_source_size")
    try:
        value = json.loads(data.decode("utf-8", errors="strict"),
                           object_pairs_hook=_unique, parse_float=Decimal,
                           parse_constant=_nonfinite)
        # JSON's escape syntax can decode an unpaired surrogate even when the
        # source bytes are valid UTF-8. Check all names/values, not just keys
        # we consume. Bound depth independently of the JSON decoder's limits.
        _check_values(value)
        return value
    except Refused:
        raise
    except (ValueError, UnicodeError, RecursionError, OverflowError, DecimalException):
        raise Refused("invalid_json") from None


def _number(value, error):
    if type(value) not in (int, Decimal):
        raise Refused(error)
    n = Decimal(value)
    # Expiry fields enter both SDKs' binary64 monotonic arithmetic. Refuse
    # ambiguous underflow and out-of-range values rather than estimating.
    if not n.is_finite() or n.copy_abs() > MAX_NUMBER or (n and float(n) == 0):
        raise Refused(error)
    return n


def _kind(key):
    for prefix, kind in (("sid:", "explicit"), ("ctx:", "implicit_context"),
                         ("fp:", "implicit_fingerprint")):
        if key.startswith(prefix) and len(key) > len(prefix):
            return kind
    return "other"


def _expiry(row):
    if not isinstance(row, dict):
        raise Refused("invalid_session_shape")
    raw_age = row.get("expires_in")
    age = _number(raw_age, "invalid_session_expiry") if raw_age is not None else None
    if "expires_at_set" in row:
        if row["expires_at_set"] is not True or age is None or age != 0:
            raise Refused("invalid_session_expiry_marker")
        return "due_at_save", None
    if age is None or age == 0:
        return "unknown_or_unset", None
    if age > 0:
        return "expired_at_save", None
    # The signed legacy value is an age, not an expiry countdown. Use the
    # smaller floor of the exact decimal bytes and SDK's binary64 value, so
    # neither decimal rounding nor float rounding can increase the bound.
    whole_seconds = min(int(age.copy_abs().to_integral_value(rounding=ROUND_FLOOR)),
                        math.floor(-float(age)))
    return "future_at_save", whole_seconds


def _section_count(snap, name, nested=None):
    if name not in snap:
        return None
    data = snap[name]
    if not isinstance(data, dict):
        raise Refused("invalid_section_shape")
    if nested is not None:
        if nested not in data:
            return None
        data = data[nested]
        if not isinstance(data, dict):
            raise Refused("invalid_section_shape")
    return len(data)


def inspect(data: bytes, *, expected_sha256: str | None = None,
            declared_elapsed_s: int | None = None, clock_uncertainty_s: int | None = None):
    """Return aggregate source declarations, never a migration authorization."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise Refused("invalid_source_size")
    digest = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None:
        if (not isinstance(expected_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None):
            raise Refused("invalid_expected_sha256")
        if digest != expected_sha256:
            raise Refused("source_sha256_mismatch")
    if (declared_elapsed_s is None) != (clock_uncertainty_s is None):
        raise Refused("invalid_declared_clock_window")
    if declared_elapsed_s is not None and any(
        type(n) is not int or not 0 <= n <= MAX_NUMBER
        for n in (declared_elapsed_s, clock_uncertainty_s)
    ):
        raise Refused("invalid_declared_clock_window")
    snap = _document(data)
    if (not isinstance(snap, dict) or snap.get("format") != "llmrouter-state-v1"
            or type(snap.get("version")) is not int or snap["version"] != 1
            or "identity_namespace" in snap or "writer_runtime" in snap):
        raise Refused("not_a_legacy_v1_snapshot")
    if _number(snap.get("saved_wall"), "invalid_saved_wall") < 0:
        raise Refused("invalid_saved_wall")
    sessions = snap.get("sessions")
    if not isinstance(sessions, dict):
        raise Refused("invalid_sessions_section")
    inventory = {kind: dict.fromkeys(EXPIRY_KINDS, 0) for kind in KEY_KINDS}
    positive = zero = 0
    maximum: int | None = None
    for k, row in sessions.items():
        kind = _kind(k)
        expiry, remaining = _expiry(row)
        inventory[kind][expiry] += 1
        if (declared_elapsed_s is not None and kind == "explicit"
                and remaining is not None):
            bound = max(0, remaining-declared_elapsed_s-clock_uncertainty_s)
            positive += int(bound > 0)
            zero += int(bound == 0)
            maximum = bound if maximum is None else max(maximum, bound)
    window = None
    if declared_elapsed_s is not None:
        window = {
            "clock_provenance": "operator_declared_not_verified",
            "declared_elapsed_s": declared_elapsed_s,
            "clock_uncertainty_s": clock_uncertainty_s,
            "explicit_future_at_save": positive + zero,
            "positive_whole_second_bounds": positive,
            "zero_whole_second_bounds": zero,
            "maximum_remaining_whole_seconds_bound": maximum,
        }
    return {
        "schema": "llmrouter-legacy-snapshot-inspection-v1",
        "source_sha256": digest,
        "source_size_bytes": len(data),
        "source_sha256_expected_and_matched": expected_sha256 is not None,
        "scope": "source_declarations_only_not_full_validation",
        "writer_runtime": "unknown",
        "saved_wall_clock_provenance": "unverified",
        "sessions": len(sessions),
        "session_key_expiry_inventory": inventory,
        "section_counts": {
            "backend_health_records": _section_count(snap, "backend_health"),
            "fingerprint_registry_entries": _section_count(snap, "fingerprints", "map"),
            "fingerprint_client_entries": _section_count(snap, "fingerprints", "seen_by_client"),
            "pair_profile_records": _section_count(snap, "pairs"),
            "counter_fields": _section_count(snap, "counters"),
            "other_top_level_sections": len(snap.keys() - SECTIONS),
        },
        "declared_clock_window": window,
        "warm_import_authorized": False,
    }


def read_source(path: str) -> bytes:
    """Read bounded regular-file bytes; do not restore or write anything."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise Refused("source_not_regular_file")
        # NONBLOCK also protects from an ordinary FIFO replacement race on
        # platforms supporting it; fstat validates the actually opened file.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise Refused("source_not_regular_file")
            if not 0 < before.st_size <= MAX_BYTES:
                raise Refused("invalid_source_size")
            data = stream.read(MAX_BYTES+1)
            after = os.fstat(stream.fileno())
            if (len(data) != before.st_size or after.st_size != before.st_size
                    or after.st_mtime_ns != before.st_mtime_ns):
                raise Refused("source_changed_during_read")
            return data
    except (OSError, ValueError) as exc:
        if isinstance(exc, Refused):
            raise
        raise Refused("source_read_failed") from None


class _Parser(argparse.ArgumentParser):
    def error(self, _message):
        # argparse's default error may echo arbitrary argument text.
        self.exit(2, "legacy snapshot inspection refused: invalid_arguments\n")


def _seconds(value):
    if len(value) > 16 or not value.isascii() or not value.isdigit():
        raise Refused("invalid_declared_clock_window")
    n = int(value)
    if n > MAX_NUMBER:
        raise Refused("invalid_declared_clock_window")
    return n


def main(argv=None):
    parser = _Parser(description=__doc__)
    parser.add_argument("snapshot", help="quiesced, immutable legacy snapshot file")
    parser.add_argument("--expected-sha256", help="optional independently recorded source SHA-256")
    parser.add_argument("--declared-elapsed-s", help="operator-declared whole elapsed seconds, rounded up")
    parser.add_argument("--clock-uncertainty-s", help="operator-declared whole uncertainty seconds, rounded up")
    args = parser.parse_args(argv)
    try:
        report = inspect(
            read_source(args.snapshot), expected_sha256=args.expected_sha256,
            declared_elapsed_s=_seconds(args.declared_elapsed_s)
            if args.declared_elapsed_s is not None else None,
            clock_uncertainty_s=_seconds(args.clock_uncertainty_s)
            if args.clock_uncertainty_s is not None else None,
        )
    except Refused as exc:
        print(f"legacy snapshot inspection refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
