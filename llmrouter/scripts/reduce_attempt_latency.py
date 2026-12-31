"""Reduce separately pinned, declared single-attempt timings offline.

No network, provider execution, gateway authentication or route authorization.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

# Bounded regular-file reads, byte pins and duplicate decoded JSON keys are
# shared with the offline structured capability inspection tool.
from structured_capability_preflight import (
    DIGEST, MAX_BYTES, PreflightError, exact_obj, read_pinned, sha, unique_object,
)

EXPECTED = "llmrouter-expected-attempt-latency-v1"
TIMINGS = "llmrouter-declared-attempt-latency-v1"
REPORT = "llmrouter-attempt-latency-reduction-v1"
BOUNDARY = "single_physical_exact_pair_attempt_end_to_end"
METRIC = "successful_completed_exact_pair_attempt_p50_ms"
BINDINGS = ("scope_ref", "frame_ref", "source_ref", "source_epoch", "cohort_ref",
            "clock_ref", "configuration_generation_sha256")
WINDOW = ("window_start_ms", "window_end_ms")
PAIR = ("model_id", "backend_id")
MAX_MS = (1 << 53) - 1
MAX_RECORDS = 4096
MAX_PAIRS = 16
MAX_WINDOW = 60_000
MAX_DURATION = 3_600_000
LABEL = re.compile(r"[A-Za-z0-9._:-]{1,64}", re.ASCII)


def fail():
    raise PreflightError("invalid declared attempt timing or expected context")


def reject_float(_):
    fail()


def strict_json(raw):
    if type(raw) is not bytes or len(raw) > MAX_BYTES:
        fail()
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                          parse_float=reject_float, parse_constant=reject_float)
    except PreflightError:
        raise
    except (ValueError, RecursionError, UnicodeError):
        fail()


def integer(value, lo, hi):
    if type(value) is not int or not lo <= value <= hi:
        fail()
    return value


def match(value, pattern):
    if type(value) is not str or len(value) > 64 or pattern.fullmatch(value) is None:
        fail()


def pair(row):
    parts = tuple(row[k] for k in PAIR)
    if any(type(v) is not str or not 1 <= len(v) <= 256
           or any(0xD800 <= ord(c) <= 0xDFFF for c in v) for v in parts):
        fail()
    return parts


def bounded_list(value):
    if type(value) is not list or len(value) > MAX_RECORDS:
        fail()
    return value


def deadline_bucket(outcome, elapsed, deadline):
    """Classify declared integer duration and outcome, not a customer SLO."""
    if outcome == "failed" or (elapsed is not None and elapsed > deadline):
        return "known_not_timely_success"
    if outcome == "succeeded" and elapsed is not None:
        return "known_timely_success"
    return "unknown_timely_success"


def deadline_row(key, counts):
    timely = counts["known_timely_success"]
    not_timely = counts["known_not_timely_success"]
    unknown = counts["unknown_timely_success"]
    denominator = timely + not_timely + unknown
    return {
        "model_id": key[0], "backend_id": key[1], **counts,
        "declared_unique_attempt_count": denominator,
        "possible_timely_success_count_lower": timely,
        "possible_timely_success_count_upper": timely + unknown,
        # Exact rational fractions; a missing pair has no observed denominator.
        "possible_timely_success_fraction_lower": (
            {"numerator": timely, "denominator": denominator} if denominator else None),
        "possible_timely_success_fraction_upper": (
            {"numerator": timely + unknown, "denominator": denominator} if denominator else None),
    }


def reduce(expected_raw, timings_raw, now_ms, *, deadline_ms=None):
    if deadline_ms is not None:
        integer(deadline_ms, 0, MAX_DURATION)
    now = integer(now_ms, 0, MAX_MS)
    expected = exact_obj(strict_json(expected_raw), (
        "schema", *BINDINGS, *WINDOW, "measurement_boundary", "max_age_ms",
        "max_window_ms", "min_samples", "allowed_pairs",
    ))
    if expected["schema"] != EXPECTED or expected["measurement_boundary"] != BOUNDARY:
        fail()
    for name in BINDINGS:
        pattern = DIGEST if name in (
            "scope_ref", "frame_ref", "configuration_generation_sha256",
        ) else LABEL
        match(expected[name], pattern)
    start = integer(expected["window_start_ms"], 0, now)
    end = integer(expected["window_end_ms"], start + 1, now)
    max_age = integer(expected["max_age_ms"], 1, MAX_WINDOW)
    max_window = integer(expected["max_window_ms"], 1, MAX_WINDOW)
    min_samples = integer(expected["min_samples"], 1, 1_000_000)
    if end - start > max_window:
        fail()
    allowed = {}
    for raw in bounded_list(expected["allowed_pairs"]):
        key = pair(exact_obj(raw, PAIR))
        if key in allowed:
            fail()
        allowed[key] = []
    if not allowed:
        fail()

    timings = exact_obj(strict_json(timings_raw), (
        "schema", "evidence", "expected_sha256", *BINDINGS, *WINDOW,
        "measurement_boundary", "accepted_at_ms", "attempts",
    ))
    if (timings["schema"] != TIMINGS
            or timings["evidence"] not in ("synthetic", "operator_declared")
            or timings["expected_sha256"] != sha(expected_raw)
            or timings["measurement_boundary"] != BOUNDARY
            or any(type(timings[k]) is not type(expected[k]) or timings[k] != expected[k]
                   for k in (*BINDINGS, *WINDOW))):
        fail()
    accepted = integer(timings["accepted_at_ms"], end, now)
    seen = {}
    replay_count = 0
    counts = {key: {"failed": 0, "unknown_outcome": 0, "unknown_success_duration": 0}
              for key in allowed}
    deadline_counts = None if deadline_ms is None else {
        key: {"known_timely_success": 0, "known_not_timely_success": 0,
              "unknown_timely_success": 0} for key in allowed}
    for raw in bounded_list(timings["attempts"]):
        row = exact_obj(raw, (*PAIR, "attempt_ref", "completion_ms", "elapsed_ms", "outcome"))
        key = pair(row)
        match(row["attempt_ref"], LABEL)
        completion = integer(row["completion_ms"], start, end - 1)
        elapsed = row["elapsed_ms"]
        if elapsed is not None:
            integer(elapsed, 0, MAX_DURATION)
        outcome = row["outcome"]
        if key not in allowed or outcome not in ("succeeded", "failed", "unknown"):
            fail()
        # Opaque attempt ID is source/epoch local; only identical tuples replay.
        attempt = (key, completion, elapsed, outcome)
        ref = row["attempt_ref"]
        if ref in seen:
            if seen[ref] != attempt:
                fail()
            replay_count += 1
            continue
        seen[ref] = attempt
        if deadline_counts is not None:
            deadline_counts[key][deadline_bucket(outcome, elapsed, deadline_ms)] += 1
        if outcome == "failed":
            counts[key]["failed"] += 1
        elif outcome == "unknown":
            counts[key]["unknown_outcome"] += 1
        elif elapsed is None:
            counts[key]["unknown_success_duration"] += 1
        else:
            allowed[key].append(elapsed)

    rows, diagnostics = [], []
    for (model, backend), values in sorted(allowed.items()):
        values.sort()
        row = {"model_id": model, "backend_id": backend, "sample_count": len(values),
               # Match the existing actual LiteLLM timing witness: nearest-rank
               # p50, not the mean of the two middle observations.
               "p50_ms": values[(len(values) - 1) // 2] if values else None}
        rows.append(row)
        diagnostics.append({**row, **counts[model, backend]})
    age = now - end
    reasons = []
    if len(allowed) > MAX_PAIRS:
        reasons.append("over_pair_cap")
    if age >= max_age:
        reasons.append("expired")
    if any(row["sample_count"] < min_samples for row in rows):
        reasons.append("insufficient_known_successes")
    snapshot = None
    if not reasons:
        snapshot = {"version": 1, "metric": METRIC,
                    **{k: expected[k] for k in BINDINGS[:5]},
                    "window_start_ms": start, "window_end_ms": end,
                    "accepted_at_ms": accepted, "rows": rows}
    report = {
        "schema": REPORT, "scope": "offline_declared_timings_not_authentication_or_routing",
        "evidence": timings["evidence"], "expected_sha256": sha(expected_raw),
        "timings_sha256": sha(timings_raw), "checked_at_ms": now, "window_age_ms": age,
        "authorized_pair_count": len(allowed), "unique_attempt_count": len(seen),
        "identical_replay_count": replay_count, "pair_diagnostics": diagnostics,
        "status": "complete" if snapshot is not None else "baseline",
        "baseline_reasons": reasons, "snapshot": snapshot,
    }
    if deadline_counts is not None:
        report["deadline_diagnostics"] = {
            "scope": "declared_unique_physical_attempts_only_not_slo",
            "deadline_ms": deadline_ms,
            "pairs": [deadline_row(key, counts) for key, counts in sorted(deadline_counts.items())],
        }
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("expected", "timings"):
        parser.add_argument("--" + name, type=Path, required=True)
        parser.add_argument("--" + name + "-sha256", required=True)
    parser.add_argument("--now-ms", type=int, required=True)
    parser.add_argument("--deadline-ms", type=int,
                        help="optional historical declared-attempt timely-success bounds (0–3600000 ms)")
    args = parser.parse_args(argv)
    try:
        expected = read_pinned(args.expected, args.expected_sha256, "expected")
        timings = read_pinned(args.timings, args.timings_sha256, "timings")
        report = reduce(expected, timings, args.now_ms, deadline_ms=args.deadline_ms)
    except PreflightError as exc:
        print(f"attempt latency reduction: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, indent=2, allow_nan=False))
    return 0 if report["snapshot"] is not None else 3


if __name__ == "__main__":
    raise SystemExit(main())
