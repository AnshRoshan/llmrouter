"""Summarize retained, accepted stateless v2 receipt evidence, offline.

Counts are observations within a trusted manifest, never full upstream
attempt/retry/delivery coverage, latency, cost, or independently verified facts.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import nullcontext
import json
import sys
from typing import Any, BinaryIO, Iterable, Sequence

import export_v2
from report import ARMS

SCHEMA = "llmrouter-v2-receipt-coverage-v1"
MAX_MANIFEST_BYTES = 1_048_576
MAX_TRACE_BYTES = 8 * MAX_MANIFEST_BYTES
MAX_LINE_BYTES = MAX_MANIFEST_BYTES
MAX_LINES = 50_000
MAX_FILES = 64


def read_manifest(handle: BinaryIO) -> Any:
    raw = handle.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("manifest byte limit exceeded")
    return export_v2._loads(raw.decode("utf-8"))


def read_traces(handles: Iterable[BinaryIO]) -> list[str]:
    lines = []
    total = count = 0
    for handle in handles:
        while raw := handle.readline(MAX_LINE_BYTES + 1):
            total += len(raw)
            count += 1
            if len(raw) > MAX_LINE_BYTES or total > MAX_TRACE_BYTES or count > MAX_LINES:
                raise ValueError("trace input limit exceeded")
            lines.append(raw.decode("utf-8"))
    return lines


def _counts():
    return {
        "manifest_requests": 0,
        "delivery": dict.fromkeys(("resolved_success", "resolved_failure",
                                   "resolved_cancelled", "missing_final",
                                   "missing_served_attempt"), 0),
        "requests_by_observed_attempt_receipts": dict.fromkeys(
            ("none_observed", "one_observed", "multiple_observed"), 0),
        "observed_attempt_receipts": {
            "total": 0,
            "by_outcome": dict.fromkeys(("succeeded", "failed", "cancelled"), 0),
            "by_plan_pair_relation": dict.fromkeys(
                ("same_pair", "same_model_different_backend", "different_model"), 0),
            "with_usage_counters": 0, "with_latency_ms": 0,
        },
        "successful_receipt_delivery_role": dict.fromkeys(
            ("resolved_served_winner", "nonwinner_of_resolved_success",
             "resolved_failed_or_cancelled_delivery", "delivery_unresolved"), 0),
    }


def summarize(manifest: Any, lines: Sequence[str]) -> dict:
    """Consume pre-bounded lines; reuse the accepted exporter and its indexes."""
    # The exporter validates exact final/winner correlation and host status
    # assertions; never classify a contradictory or malformed trace.
    group, routes, hosts = export_v2._manifest(manifest)

    def stateless_lines():
        for line in lines:
            if line.strip():
                raw = export_v2._loads(line)
                # Current stateless v2 omits mode; authoritative affinity
                # includes it even on non-learning attempts/finals. Reject
                # marked modes even if rotation lost the original plan.
                if (isinstance(raw, dict) and isinstance(raw.get("event"), str)
                        and raw["event"] in export_v2._EVENTS
                        and isinstance(raw.get("request_id"), str)
                        and raw["request_id"] in hosts and "mode" in raw):
                    raise ValueError("unsupported receipt mode")
            yield line

    observations, coverage = export_v2.export(manifest, stateless_lines())
    # Reuse its deduplicated, normalized receipts (as tier_calibration does).
    # Parsing twice is bounded by the CLI input limits and avoids changing
    # the existing v2 exporter, default schemas or observation output.
    _, attempts, finals, *_ = export_v2._index_trace(lines, hosts, routes)
    resolved = {r["request_id"]: r["status"] for r in observations}
    unresolved = {r["request_id"]: r["reason"] for r in coverage["unresolved"]}
    attempt_counts = Counter(r["request_id"] for r in attempts.values())
    by_arm = {arm: _counts() for arm in ARMS}

    def bucket(rid):
        return by_arm[hosts[rid]["observation"]["arm"]]

    for rid in hosts:
        count = bucket(rid)
        count["manifest_requests"] += 1
        delivery = f"resolved_{resolved[rid]}" if rid in resolved else unresolved[rid]
        count["delivery"][delivery] += 1
        n = attempt_counts[rid]
        observed = "none_observed" if n == 0 else "one_observed" if n == 1 else "multiple_observed"
        count["requests_by_observed_attempt_receipts"][observed] += 1

    for attempt in attempts.values():
        rid = attempt["request_id"]
        count = bucket(rid)
        observed = count["observed_attempt_receipts"]
        observed["total"] += 1
        observed["by_outcome"][attempt["outcome"]] += 1
        planned, actual = attempt["planned"], attempt["actual"]
        relation = ("same_pair" if planned == actual else
                    "same_model_different_backend" if planned[0] == actual[0]
                    else "different_model")
        observed["by_plan_pair_relation"][relation] += 1
        observed["with_usage_counters"] += int("usage" in attempt)
        observed["with_latency_ms"] += int("attempt_latency_ms" in attempt)

        if attempt["outcome"] == "succeeded":
            if rid not in resolved:
                role = "delivery_unresolved"
            elif resolved[rid] != "success":
                role = "resolved_failed_or_cancelled_delivery"
            else:
                final = finals[rid]
                # export() has already verified this exact final's winner.
                winner = (attempt["decision_id"] == final["decision_id"]
                          and attempt["event_id"] == final["served_attempt_event_id"]
                          and attempt["attempt_id"] == final["served_attempt_id"])
                role = ("resolved_served_winner" if winner
                        else "nonwinner_of_resolved_success")
            count["successful_receipt_delivery_role"][role] += 1

    return {
        "schema": SCHEMA, "scope": "retained_stateless_v2_receipts_for_declared_manifest",
        "evidence": group["evidence"],
        "manifest_requests": len(hosts),
        "all_manifest_requests_resolved": coverage["complete"],
        # There is no independent expected attempt count in this manifest.
        "complete_attempt_receipt_coverage": None,
        "duplicate_trace_rows_ignored": coverage["duplicate_trace_rows_ignored"],
        "by_arm": by_arm,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", help="trusted host manifest JSON")
    parser.add_argument("traces", nargs="+", help="retained accepted trace JSONL files ('-' once for stdin)")
    args = parser.parse_args(argv)
    try:
        if len(args.traces) > MAX_FILES or args.traces.count("-") > 1:
            raise ValueError("trace file limit exceeded or repeated stdin")
        with open(args.manifest, "rb") as handle:
            manifest = read_manifest(handle)

        def handles():
            for path in args.traces:
                with nullcontext(sys.stdin.buffer) if path == "-" else open(path, "rb") as handle:
                    yield handle

        # Ensure files are closed even when bounded reading aborts early.
        streams = handles()
        try:
            lines = read_traces(streams)
        finally:
            streams.close()
        result = summarize(manifest, lines)
        print(json.dumps(result, sort_keys=True))
        return 0 if result["all_manifest_requests_resolved"] else 2
    except (OSError, ValueError, UnicodeError, TypeError, OverflowError, RecursionError):
        # Never copy trace fields, IDs, file paths or malformed JSON to errors.
        print("receipt coverage error: invalid, conflicting, unreadable or oversized evidence",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
