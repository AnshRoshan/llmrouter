"""Set recommended 1h/5m write tiers beside the cache writes a gateway accepted, offline.

Descriptive only: no provider calls, invoice, savings or inferred prefix layout.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import sys
from typing import Any, Iterable

import export_v2
from export_v2 import Pair, Record, _MAX_SAFE, _label, _loads, _opaque, _pair, _shape
import report

MANIFEST_SCHEMA = "llmrouter-tier-decision-manifest-v1"
REPORT_SCHEMA = "llmrouter-tier-calibration-v1"
SEGMENTS = ("tools", "system", "retrieved", "history", "user")
TTLS = ("5m", "1h")


def _choice(value: Any, field: str, options: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in options:
        raise ValueError(f"invalid {field}")
    return value


def _count(value: Any, field: str) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_SAFE:
        raise ValueError(f"invalid {field}")
    return value


def _segments(value: Any, field: str, extra: set[str]) -> list[Record]:
    """A nonempty list of objects with a distinct `segment` and a `ttl` each."""
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} must be a nonempty array")
    rows = [_shape(raw, {"segment", "ttl"} | extra, set(), field) for raw in value]
    names = [_choice(row["segment"], f"{field} segment", SEGMENTS) for row in rows]
    if len(set(names)) != len(names):
        raise ValueError(f"duplicate segment in {field}")
    for row in rows:
        _choice(row["ttl"], f"{field} TTL", TTLS)
    return rows


def _attempt(value: Record) -> tuple[str, str]:
    return _opaque(value["attempt_id"], "attempt_id"), _opaque(value["event_id"], "event_id")


def _decision(raw: Any) -> Record:
    row = _shape(raw, {"request_id", "decision_id", "recommended", "segments"},
                 {"capabilities", "layout", "full_cold_prefix"}, "decision")
    segments = _segments(row["segments"], "recommended segments", {"estimated_tokens"})
    for segment in segments:
        if not _count(segment["estimated_tokens"], "estimated segment tokens"):
            raise ValueError("a recommended segment needs a positive token estimate")
    result = {"pair": _pair(row["recommended"], "recommended pair"), "segments": segments,
              "capabilities": {}}
    if "capabilities" in row:
        known = _shape(row["capabilities"], set(), {"max_breakpoints", "ttl_options"}, "capabilities")
        if "max_breakpoints" in known:
            _count(known["max_breakpoints"], "max_breakpoints")
        if "ttl_options" in known:
            options = known["ttl_options"]
            if not isinstance(options, list) or not options:
                raise ValueError("ttl_options must be a nonempty array")
            for ttl in options:
                _choice(ttl, "TTL option", TTLS)
        result["capabilities"] = known
    if "layout" in row:
        layout = _shape(row["layout"], {"attempt_id", "event_id", "breakpoints"}, set(), "layout")
        points = [] if layout["breakpoints"] == [] else _segments(
            layout["breakpoints"], "layout breakpoints", set())
        _supported(points, segments, result["capabilities"])
        result["layout"] = {"attempt": _attempt(layout), "breakpoints": points}
    if "full_cold_prefix" in row:
        result["attested"] = _attempt(
            _shape(row["full_cold_prefix"], {"attempt_id", "event_id"}, set(), "full_cold_prefix"))
    return result


def _supported(points: list[Record], segments: list[Record], known: Record) -> None:
    """Refuse a reported layout that contradicts the recommendation or the stated capabilities."""
    if {p["segment"] for p in points} - {s["segment"] for s in segments}:
        raise ValueError("layout names a segment that the recommendation lacks")
    if len(points) > known.get("max_breakpoints", len(points)):
        raise ValueError("layout exceeds the stated max_breakpoints")
    if {p["ttl"] for p in points} - set(known.get("ttl_options", TTLS)):
        raise ValueError("layout uses a TTL outside the stated ttl_options")
    ttls = [p["ttl"] for p in points]
    if ttls != sorted(ttls):  # "1h" sorts before "5m"
        raise ValueError("layout has a 1h breakpoint after a 5m one")


def _manifest(value: Any, group: Record, requests: Iterable[str]):
    obj = _shape(value, {"schema", "experiment_id", "gateway", "evidence", "decisions"},
                 {"write_tariffs"}, "decision manifest")
    if obj["schema"] != MANIFEST_SCHEMA:
        raise ValueError("invalid decision manifest schema")
    if {k: _label(obj[k], k) for k in group} != group:
        raise ValueError("decision manifest and host manifest describe different experiments")
    if not isinstance(obj["decisions"], list) or not isinstance(obj.get("write_tariffs", []), list):
        raise ValueError("decisions and write_tariffs must be arrays")
    decisions: dict[str, tuple[str, Record]] = {}
    for raw in obj["decisions"]:
        row = _decision(raw)
        rid, did = _opaque(raw["request_id"], "request_id"), _opaque(raw["decision_id"], "decision_id")
        if rid not in requests:
            raise ValueError("decision names a request outside the host manifest")
        if did in decisions:
            raise ValueError("duplicate decision")
        decisions[did] = rid, row
    tariffs: dict[Pair, tuple[float, float]] = {}
    for raw in obj.get("write_tariffs", []):
        row = _shape(raw, {"model_id", "backend_id", "usd_per_mtok_5m", "usd_per_mtok_1h"}, set(),
                     "write tariff")
        pair = _pair({k: row[k] for k in ("model_id", "backend_id")}, "write tariff")
        if pair in tariffs:
            raise ValueError("duplicate write tariff")
        tariffs[pair] = tuple(report._number(row[f"usd_per_mtok_{ttl}"], "write tariff") for ttl in TTLS)
    return decisions, tariffs


def _calibrate(decision: Record, final: Record, usage: Record | None,
               tariff: tuple[float, float] | None) -> Record:
    """One matched request. Each figure that cannot be known is null, with the reasons."""
    winner = final["served_attempt_id"], final["served_attempt_event_id"]
    total = sum(s["estimated_tokens"] for s in decision["segments"])
    long = [s for s in decision["segments"] if s["ttl"] == "1h"]
    estimated = {"prefix_tokens": total, "tokens_1h": sum(s["estimated_tokens"] for s in long)}
    estimated["share_1h"] = estimated["tokens_1h"] / total

    layout = None
    if "layout" in decision and decision["layout"]["attempt"] == winner:
        points = decision["layout"]["breakpoints"]
        marked = {p["segment"] for p in points if p["ttl"] == "1h"}
        layout = {"breakpoints": points, "breakpoints_1h": len(marked),
                  "recommended_1h_segments": len(long),
                  "recommended_1h_without_own_breakpoint":
                      [s["segment"] for s in long if s["segment"] not in marked]}

    # Both derived figures need the split that the provider reported (or a synthetic fixture).
    usage = usage or {}
    writes, writes_1h = usage.get("cache_write_tokens"), usage.get("cache_write_1h_tokens")
    if writes_1h is not None:  # an unknown split contradicts nothing
        options = decision["capabilities"].get("ttl_options", TTLS)
        for ttl, tokens in (("5m", writes - writes_1h), ("1h", writes_1h)):
            if tokens and ttl not in options:
                raise ValueError(f"accepted {ttl} writes contradict the stated ttl_options")
    split_unknown = []
    if not usage:
        split_unknown.append("usage_unknown")
    else:
        if usage["source"] == "gateway_estimate":
            split_unknown.append("usage_is_gateway_estimate")
        if writes_1h is None:
            split_unknown.append("write_1h_unknown")

    no_delta = list(split_unknown)
    if usage and not writes:
        no_delta.append("no_cache_writes")
    if usage and usage["cache_read_tokens"]:
        no_delta.append("cache_reads_present")
    if decision.get("attested") != winner:
        no_delta.append("full_cold_prefix_not_attested")
    share = None if no_delta else writes_1h / writes

    no_charge = split_unknown + ([] if tariff else ["write_tariff_unknown"])
    charge = None
    if not no_charge:
        charge = ((writes - writes_1h) * tariff[0] + writes_1h * tariff[1]) / 1_000_000
    return {
        "estimated": estimated, "capabilities": decision["capabilities"], "emitted_layout": layout,
        "observed_usage": {k: usage[k] for k in ("source", "cache_read_tokens", "cache_write_tokens",
                                                 "cache_write_1h_tokens") if k in usage} or None,
        "write_share_1h": {"observed": share, "withheld": no_delta,
                           "observed_minus_estimated":
                               None if share is None else share - estimated["share_1h"]},
        "modeled_write_only_charge": {"usd": charge, "withheld": no_charge},
    }


def calibrate(host_manifest: Any, decision_manifest: Any, trace_lines: Iterable[str]) -> Record:
    """Report every host request once: matched to the recommendation it was served by, or why not."""
    lines = list(trace_lines)
    observations, coverage = export_v2.export(host_manifest, lines)
    group, routes, hosts = export_v2._manifest(host_manifest)
    finals = export_v2._index_trace(lines, hosts, routes)[2]
    decisions, tariffs = _manifest(decision_manifest, group, hosts)
    exported = {row["request_id"]: row for row in observations}
    unresolved = {row["request_id"]: row["reason"] for row in coverage["unresolved"]}
    recommended = {rid for rid, _ in decisions.values()}

    matched, unmatched = [], []
    for rid in hosts:
        final = finals.get(rid)
        owner, decision = decisions.get(final["decision_id"], (None, None)) if final else (None, None)
        if owner not in (None, rid):
            raise ValueError("accepted final contradicts the request of a decision")
        if rid not in recommended:
            reason = "missing_recommendation"
        elif rid in unresolved:
            reason = unresolved[rid]
        elif exported[rid]["status"] != "success":
            reason = f"delivery_{exported[rid]['status']}"
        elif decision is None:
            reason = "recommendation_is_for_another_decision"
        elif decision["pair"] != final["planned"]:
            reason = "recommendation_is_for_another_pair"
        elif decision["pair"] != final["actual"]:
            reason = "served_by_another_pair"
        else:
            matched.append({"request_id": rid, "decision_id": final["decision_id"],
                            **_calibrate(decision, final, exported[rid].get("usage"),
                                         tariffs.get(decision["pair"]))})
            continue
        unmatched.append({"request_id": rid, "reason": reason})
    return {
        "schema": REPORT_SCHEMA, **group, "host_requests": len(hosts), "recommendations": len(decisions),
        "matched_requests": len(matched), "unmatched_requests": len(unmatched),
        "unmatched_by_reason": dict(Counter(row["reason"] for row in unmatched)),
        "requests_with_share_delta": sum(not row["write_share_1h"]["withheld"] for row in matched),
        "requests_with_modeled_charge":
            sum(not row["modeled_write_only_charge"]["withheld"] for row in matched),
        "matched": matched, "unmatched": unmatched,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host_manifest", help="trusted host manifest JSON, as for export_v2.py")
    parser.add_argument("decision_manifest", help="trusted tier decision manifest JSON")
    parser.add_argument("traces", nargs="+", help="accepted trace JSONL files; one '-' reads stdin")
    args = parser.parse_args(argv)
    try:
        if args.traces.count("-") > 1:
            raise ValueError("stdin can only be used once")
        documents = []
        for path in (args.host_manifest, args.decision_manifest):
            with open(path, encoding="utf-8") as handle:
                documents.append(_loads(handle.read()))
        lines: list[str] = []
        for path in args.traces:
            if path == "-":
                lines.extend(sys.stdin)
            else:
                with open(path, encoding="utf-8") as handle:
                    lines.extend(handle)
        result = calibrate(*documents, lines)
    except (OSError, UnicodeError):
        print("calibration error: could not read UTF-8 input", file=sys.stderr)
        return 1
    except (ValueError, RecursionError) as exc:
        print(f"calibration error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 2 if result["unmatched_requests"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
