"""Offline report over gateway observations; no provider calls or evaluation models."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import math
import statistics
import sys
from typing import Any, Iterable

SCHEMA = "llmrouter-gateway-observation-v1"
ARMS = ("native_baseline", "sidecar")
EVIDENCE = ("actual_provider", "synthetic")
STATUSES = ("success", "failure", "cancelled")
TOKEN_FIELDS = ("input_tokens", "total_input_tokens", "output_tokens", "cache_read_tokens",
                "cache_write_tokens", "cache_miss_tokens", "cache_write_1h_tokens")
_MAX_TOKEN_COUNT = 10**18
USAGE_SOURCES = ("provider_reported", "gateway_estimate", "fixture")
COST_SOURCES = ("gateway_estimate", "invoice", "fixture")
GROUP_FIELDS = ("experiment_id", "gateway", "evidence")
Record = dict[str, Any]


def _object(value: Any, field: str) -> Record:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _name(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{field} must be a non-empty string without outer whitespace")
    return value


def _choice(value: Any, field: str, options: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in options:
        raise ValueError(f"{field} must be one of {', '.join(options)}")
    return value


def _number(value: Any, field: str, *, unit_interval: bool = False) -> float:
    # JSON booleans are not timestamps, monetary amounts, or evaluation scores.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite nonnegative number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{field} is outside the numeric range") from None
    # Keep sum and percentile operations finite, even on malformed extreme data.
    if not math.isfinite(number) or not 0 <= number <= (1 if unit_interval else 1e18):
        raise ValueError(f"{field} is outside the numeric range")
    return number


def _route(value: Any, field: str) -> Record:
    obj = _object(value, field)
    route = {k: _name(obj.get(k), f"{field}.{k}") for k in ("provider", "model")}
    if obj.get("backend") is not None:
        route["backend"] = _name(obj["backend"], f"{field}.backend")
    return route


def _source(value: Any, field: str, evidence: str, options: tuple[str, ...]) -> str:
    result = _choice(value, field, options)
    if (result == "fixture") != (evidence == "synthetic"):
        raise ValueError(f"{field} conflicts with evidence")
    return result


def _validate_partial_input_usage(usage: Record) -> None:
    """Check that observed fields admit disjoint counters, without filling them.

    Match the accepted outcome contract's write <= miss <= ordinary + write
    and 1h write <= write. Each missing billing field ranges over nonnegative
    integers; the reporter's existing input-total range is deliberately not
    the narrower wire safe-integer or input-plus-output limit.
    """
    def bounds(field: str) -> tuple[int, int]:
        value = usage.get(field)
        return (0, _MAX_TOKEN_COUNT) if value is None else (value, value)

    inp_lo, inp_hi = bounds("input_tokens")
    read_lo, read_hi = bounds("cache_read_tokens")
    write_lo, write_hi = bounds("cache_write_tokens")
    write_lo = max(write_lo, usage.get("cache_write_1h_tokens", 0))
    misses = usage.get("cache_miss_tokens")
    if misses is not None:
        write_hi = min(write_hi, misses)
    if write_lo > write_hi:
        raise ValueError("cache metadata conflicts with cache_write_tokens")

    # The non-read input sum must cover explicit misses and is itself bounded
    # by the input-total range. Integer sums of contiguous intervals remain
    # contiguous, so an empty interval means no possible completion exists.
    nonread_lo = max(inp_lo + write_lo, misses or 0)
    nonread_hi = min(_MAX_TOKEN_COUNT, inp_hi + write_hi)
    if nonread_lo > nonread_hi:
        raise ValueError("cache metadata conflicts with ordinary input and cache writes")
    total_lo = read_lo + nonread_lo
    total_hi = min(_MAX_TOKEN_COUNT, read_hi + nonread_hi)
    if total_lo > total_hi:
        raise ValueError("disjoint input total is outside the numeric range")
    total = usage.get("total_input_tokens")
    if total is not None and not total_lo <= total <= total_hi:
        raise ValueError("cache metadata conflicts with total_input_tokens")


def validate(value: Any, *, first_dispatch: bool = False) -> Record:
    """Keep only normalized fields. Optional null means unavailable, not zero."""
    raw = _object(value, "row")
    if raw.get("schema") != SCHEMA:
        raise ValueError(f"schema must be {SCHEMA}")
    row = {k: _name(raw.get(k), k) for k in ("experiment_id", "gateway", "case_id", "request_id")}
    row["arm"] = _choice(raw.get("arm"), "arm", ARMS)
    row["evidence"] = _choice(raw.get("evidence"), "evidence", EVIDENCE)
    row["status"] = _choice(raw.get("status"), "status", STATUSES)
    if raw.get("session_id") is not None:
        row["session_id"] = _name(raw["session_id"], "session_id")
    for key in ("selected_route", "served_route"):
        if raw.get(key) is not None:
            row[key] = _route(raw[key], key)
    # Optional host observation, never derived from selected/served routes
    # or from the order of terminal attempt receipts. Old callers continue
    # to discard this field unless the diagnostic is explicitly requested.
    if first_dispatch and raw.get("first_attempt_route") is not None:
        row["first_attempt_route"] = _route(raw["first_attempt_route"], "first_attempt_route")
    for key in ("fallback", "response_cache_hit"):
        if raw.get(key) is not None:
            if not isinstance(raw[key], bool):
                raise ValueError(f"{key} must be boolean")
            row[key] = raw[key]
    for key in ("latency_ms", "ttft_ms", "decision_latency_ms"):
        if raw.get(key) is not None:
            row[key] = _number(raw[key], key)
    if "latency_ms" in row and row.get("ttft_ms", 0) > row["latency_ms"]:
        raise ValueError("ttft_ms cannot exceed latency_ms")
    if raw.get("usage") is not None:
        usage = _object(raw["usage"], "usage")
        result = {"source": _source(usage.get("source"), "usage.source", row["evidence"], USAGE_SOURCES)}
        for key in TOKEN_FIELDS:
            if usage.get(key) is not None:
                v = usage[key]
                if type(v) is not int or not 0 <= v <= _MAX_TOKEN_COUNT:
                    raise ValueError(f"usage.{key} must be a nonnegative integer")
                result[key] = v
        # Match Usage's disjoint billing buckets. A complete set allows an
        # exact total; omitted/null fields never become observed zeros.
        billing = ("input_tokens", "cache_read_tokens", "cache_write_tokens")
        known_billing = sum(result.get(k, 0) for k in billing)
        complete = all(k in result for k in billing)
        if known_billing > _MAX_TOKEN_COUNT:
            raise ValueError("disjoint input total is outside the numeric range")
        if "total_input_tokens" not in result and complete:
            result["total_input_tokens"] = known_billing
        total = result.get("total_input_tokens")
        if total is not None and (known_billing > total or (complete and known_billing != total)):
            raise ValueError("total_input_tokens conflicts with disjoint billing buckets")
        writes_1h = result.get("cache_write_1h_tokens")
        if writes_1h is not None:
            if "cache_write_tokens" in result and writes_1h > result["cache_write_tokens"]:
                raise ValueError("cache_write_1h_tokens is a subset of cache_write_tokens")
            if total is not None and (result.get("input_tokens", 0)
                                      + result.get("cache_read_tokens", 0) + writes_1h > total):
                raise ValueError("cache_write_1h_tokens conflicts with total_input_tokens")
        # Cache misses are affinity-only. They may overlap ordinary input
        # and writes; never add them to billing or substitute for writes.
        if total is not None and result.get("cache_miss_tokens", 0) + result.get("cache_read_tokens", 0) > total:
            raise ValueError("cache reads and misses cannot exceed total_input_tokens")
        _validate_partial_input_usage(result)
        row["usage"] = result
    if raw.get("cost") is not None:
        cost = _object(raw["cost"], "cost")
        row["cost"] = {
            "source": _source(cost.get("source"), "cost.source", row["evidence"], COST_SOURCES),
            "usd": _number(cost.get("usd"), "cost.usd"),
        }
    labels = raw.get("quality")
    row["quality"] = {}
    if labels is not None:
        if not isinstance(labels, list):
            raise ValueError("quality must be an array of external judgments")
        for value in labels:
            label = _object(value, "quality label")
            metric = _name(label.get("metric"), "quality.metric")
            if metric in row["quality"]:
                raise ValueError("duplicate quality metric in one observation")
            row["quality"][metric] = _number(label.get("score"), "quality.score", unit_interval=True)
    return row


def _reject_constant(value: str) -> None:
    raise ValueError("non-finite JSON number")


def _unique_object(pairs: list[tuple[str, Any]]) -> Record:
    result: Record = {}
    for key, value in pairs:
        if key in result:
            # Do not echo arbitrary decoded property names or values.
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def read_jsonl(lines: Iterable[str], *, first_dispatch: bool = False) -> Iterable[Record]:
    for line_number, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            raw = json.loads(line, object_pairs_hook=_unique_object,
                             parse_constant=_reject_constant)
            yield validate(raw, first_dispatch=True) if first_dispatch else validate(raw)
        except json.JSONDecodeError:
            # Do not print raw input: source logs may accidentally contain PII.
            raise ValueError(f"line {line_number}: invalid JSON") from None
        except ValueError as exc:
            raise ValueError(f"line {line_number}: {exc}") from None


def _ratio(numerator: float, denominator: float) -> float | None:
    if not denominator:
        return None
    value = numerator / denominator
    return value if math.isfinite(value) else None


def _distribution(numbers: list[float], total: int) -> Record:
    if not numbers:
        return {"observed": 0, "missing": total, "mean": None, "p50": None, "p95": None}
    ordered = sorted(numbers)
    return {
        "observed": len(numbers), "missing": total - len(numbers),
        "mean": statistics.mean(numbers),
        "p50": statistics.median(ordered),
        "p95": ordered[math.ceil(0.95 * len(ordered)) - 1],  # nearest rank
    }


def _boolean_summary(flags: list[bool], total: int) -> Record:
    return {
        "observed": len(flags), "missing": total - len(flags),
        "true": sum(flags), "rate": _ratio(sum(flags), len(flags)),
    }


def _usage_summary(rows: list[Record]) -> Record:
    result = {}
    for source in USAGE_SOURCES:
        records = [r["usage"] for r in rows if r.get("usage", {}).get("source") == source]
        if not records:
            continue
        metrics = {}
        for key in TOKEN_FIELDS:
            values = [r[key] for r in records if key in r]
            metrics[key] = {"observed": len(values), "missing": len(rows) - len(values),
                            "observed_total": sum(values) if values else None}
        paired = [r for r in records if "total_input_tokens" in r and "cache_read_tokens" in r]
        metrics["cache_read_token_share"] = {
            "observed": len(paired), "missing": len(rows) - len(paired),
            "share": _ratio(sum(r["cache_read_tokens"] for r in paired),
                            sum(r["total_input_tokens"] for r in paired)),
        }
        hit_miss = [r for r in records if "cache_read_tokens" in r and "cache_miss_tokens" in r]
        metrics["explicit_cache_hit_token_rate"] = {
            "observed": len(hit_miss), "missing": len(rows) - len(hit_miss),
            "share": _ratio(sum(r["cache_read_tokens"] for r in hit_miss),
                            sum(r["cache_read_tokens"] + r["cache_miss_tokens"] for r in hit_miss)),
        }
        metrics["prefix_cache_read_hit"] = _boolean_summary(
            [r["cache_read_tokens"] > 0 for r in records if "cache_read_tokens" in r], len(rows))
        result[source] = metrics
    return {"rows_with_usage": sum("usage" in r for r in rows),
            "rows_without_usage": sum("usage" not in r for r in rows), "by_source": result}


def _quality_summary(rows: list[Record]) -> Record:
    metrics = sorted({key for row in rows for key in row["quality"]})
    return {key: _distribution([r["quality"][key] for r in rows if key in r["quality"]],
                               len(rows)) for key in metrics}


def _cost_summary(rows: list[Record]) -> Record:
    result = {}
    for source in COST_SOURCES:
        priced = [r for r in rows if r.get("cost", {}).get("source") == source]
        if not priced:
            continue
        usd = math.fsum(r["cost"]["usd"] for r in priced)
        result[source] = {
            "observed": len(priced), "missing": len(rows) - len(priced),
            "observed_total_usd": usd,
            # Every failure's cost belongs in the numerator. Suppress this
            # metric rather than treating unpriced failures as zero.
            "usd_per_successful_request": (
                _ratio(usd, sum(r["status"] == "success" for r in rows))
                if len(priced) == len(rows) else None
            ),
        }
    return {"rows_with_cost": sum("cost" in r for r in rows),
            "rows_without_cost": sum("cost" not in r for r in rows), "by_source": result}


def _route_match(row: Record) -> bool | None:
    a, b = row.get("selected_route"), row.get("served_route")
    if a is None or b is None:
        return None
    if any(a[k] != b[k] for k in ("provider", "model")):
        return False
    if "backend" in a and "backend" in b:
        return a["backend"] == b["backend"]
    if "backend" in a or "backend" in b:
        return None  # no proof of matching backend
    return True  # provider/model only


def _exact_route_match(a: Record | None, b: Record | None) -> bool | None:
    """Definite mismatch or known exact pair match; partial identity stays unknown."""
    if a is None or b is None:
        return None
    if any(a[k] != b[k] for k in ("provider", "model")):
        return False
    if "backend" not in a or "backend" not in b:
        return None
    return a["backend"] == b["backend"]


def _first_dispatch_summary(rows: list[Record]) -> Record:
    """Separate first observed dispatch from the recommendation and served route.

    A provider/model/backend observation is a host declaration, not a receipt
    timestamp or routing explanation. Neither a mismatch nor chronological
    agreement identifies which policy chose the route.
    """
    classes = ("match", "different", "unknown")
    patterns = Counter()
    first_observed = cache_hits = 0
    selected_matches: list[bool] = []
    served_matches: list[bool] = []
    for row in rows:
        cache_hit = row.get("response_cache_hit") is True
        cache_hits += int(cache_hit)
        # Cache responses do not establish an upstream dispatch for the
        # response. Even a supplied route is outside this diagnostic's scope.
        first = None if cache_hit else row.get("first_attempt_route")
        first_observed += int(first is not None)
        selected = _exact_route_match(row.get("selected_route"), first)
        # A failure/cancellation has no established served winner here.
        served = _exact_route_match(first, row.get("served_route")
                                    if row["status"] == "success" else None)
        if selected is not None:
            selected_matches.append(selected)
        if served is not None:
            served_matches.append(served)
        patterns[("unknown" if selected is None else "match" if selected else "different",
                  "unknown" if served is None else "match" if served else "different")] += 1
    return {
        "first_attempt_routes_observed": first_observed,
        "response_cache_hit_requests": cache_hits,
        "selected_vs_first_attempt_match": _boolean_summary(selected_matches, len(rows)),
        "first_attempt_vs_served_match": _boolean_summary(served_matches, len(rows)),
        "agreement_patterns": {
            left: {right: patterns[left, right] for right in classes} for left in classes
        },
    }


def _summary(rows: list[Record]) -> Record:
    size = len(rows)
    statuses = Counter(r["status"] for r in rows)
    served = Counter((r["served_route"]["provider"], r["served_route"]["model"],
                      r["served_route"].get("backend"))
                     for r in rows if "served_route" in r)
    quality = _quality_summary(rows)
    matches = [_route_match(r) for r in rows]
    return {
        "requests": size,
        "status": {s: statuses[s] for s in STATUSES},
        "request_success_rate": _ratio(statuses["success"], size),
        "served_routes": [{"provider": key[0], "model": key[1], "backend": key[2], "requests": count}
                          for key, count in sorted(served.items(), key=lambda kv: (
                              kv[0][0], kv[0][1], kv[0][2] or ""))],
        "missing_served_route": size - sum(served.values()),
        "selected_vs_served_match": _boolean_summary([m for m in matches if m is not None], size),
        "fallback": _boolean_summary([r["fallback"] for r in rows if "fallback" in r], size),
        "response_cache_hit": _boolean_summary(
            [r["response_cache_hit"] for r in rows if "response_cache_hit" in r], size),
        "timing_ms": {key: _distribution([r[key] for r in rows if key in r], size)
                      for key in ("latency_ms", "ttft_ms", "decision_latency_ms")},
        "successful_timing_ms": {
            key: _distribution([r[key] for r in rows if key in r and r["status"] == "success"],
                               statuses["success"])
            for key in ("latency_ms", "ttft_ms", "decision_latency_ms")
        },
        "usage": _usage_summary(rows), "cost": _cost_summary(rows),
        "rows_without_quality": sum(not r["quality"] for r in rows),
        "quality_by_metric": quality,
    }


def _paired_outcomes(pairs: list[tuple[Record, Record]]) -> Record:
    """Diagnostic over matched observations, not task or population inference."""
    transitions = Counter((a["status"], b["status"]) for a, b in pairs)
    both_success = [(a, b) for a, b in pairs if a["status"] == b["status"] == "success"]
    return {
        "status_transitions": {
            native: {sidecar: transitions[native, sidecar] for sidecar in STATUSES}
            for native in STATUSES
        },
        "both_successful_cases": len(both_success),
        "matched_cases_not_both_successful": len(pairs) - len(both_success),
        "both_successful_timing_ms_delta": {
            key: _distribution([b[key] - a[key] for a, b in both_success
                                if key in a and key in b], len(both_success))
            for key in ("latency_ms", "ttft_ms", "decision_latency_ms")
        },
    }


def _compare(native: list[Record], sidecar: list[Record], *, paired_outcomes: bool = False) -> Record:
    baseline, candidate = ({r["case_id"]: r for r in arm} for arm in (native, sidecar))
    common = sorted(baseline.keys() & candidate.keys())
    pairs = [(baseline[k], candidate[k]) for k in common]
    n = len(pairs)
    by_source = {}
    for source in COST_SOURCES:
        priced = [(a, b) for a, b in pairs if
                  a.get("cost", {}).get("source") == b.get("cost", {}).get("source") == source]
        if not priced:
            continue
        base_cost = math.fsum(a["cost"]["usd"] for a, b in priced)
        side_cost = math.fsum(b["cost"]["usd"] for a, b in priced)
        by_source[source] = {
            "paired_costs": len(priced), "missing_or_different_source": n - len(priced),
            "native_observed_total_usd": base_cost, "sidecar_observed_total_usd": side_cost,
            "sidecar_minus_native_usd": side_cost - base_cost,
            "paired_subset_savings_pct": _ratio(100 * (base_cost - side_cost), base_cost),
            "full_cohort_comparable": len(priced) == n == len(baseline) == len(candidate),
            "native_successes": sum(a["status"] == "success" for a, b in priced),
            "sidecar_successes": sum(b["status"] == "success" for a, b in priced),
        }
    metrics = sorted({m for a, b in pairs for r in (a, b) for m in r["quality"]})
    quality = {}
    for metric in metrics:
        labeled = [(a["quality"][metric], b["quality"][metric]) for a, b in pairs
                   if metric in a["quality"] and metric in b["quality"]]
        quality[metric] = {
            "paired_judgments": len(labeled), "missing": n - len(labeled),
            "native_mean": statistics.mean(a for a, b in labeled) if labeled else None,
            "sidecar_mean": statistics.mean(b for a, b in labeled) if labeled else None,
            "mean_delta": statistics.mean(b - a for a, b in labeled) if labeled else None,
        }
    result = {
        "matched_cases": n,
        "native_only_cases": len(baseline) - n, "sidecar_only_cases": len(candidate) - n,
        "complete_pair_coverage": bool(n) and n == len(baseline) == len(candidate),
        "request_success_rate_delta": _ratio(sum((b["status"] == "success") - (a["status"] == "success")
                                                      for a, b in pairs), n),
        "cost_by_same_source": by_source,
        "quality_by_same_metric": quality,
        "timing_ms_delta": {key: _distribution([b[key] - a[key] for a, b in pairs
                                                if key in a and key in b], n)
                            for key in ("latency_ms", "ttft_ms", "decision_latency_ms")},
    }
    if paired_outcomes:
        result["paired_outcome_diagnostic"] = _paired_outcomes(pairs)
    return result


def report(records: Iterable[Record], *, paired_outcomes: bool = False,
           first_dispatch: bool = False) -> Record:
    groups = defaultdict(lambda: {arm: [] for arm in ARMS})
    seen = set()
    requests = set()
    for row in records:
        group = tuple(row[k] for k in GROUP_FIELDS)
        key = (group, row["arm"], row["case_id"])
        req_key = (group, row["arm"], row["request_id"])
        if key in seen or req_key in requests:
            raise ValueError("duplicate case or request in one experiment/gateway/evidence/arm; collapse retries first")
        seen.add(key)
        requests.add(req_key)
        groups[group][row["arm"]].append(row)
    if not groups:
        raise ValueError("no gateway observations")
    result = []
    for group, arms in sorted(groups.items()):
        native, sidecar = (arms[arm] for arm in ARMS)
        summaries = {arm: _summary(rows) for arm, rows in arms.items()}
        if first_dispatch:
            for arm, rows in arms.items():
                summaries[arm]["first_dispatch_diagnostic"] = _first_dispatch_summary(rows)
        result.append({
            **dict(zip(GROUP_FIELDS, group)),
            "arms": summaries,
            "paired_comparison": _compare(native, sidecar, paired_outcomes=paired_outcomes),
        })
    return {"schema": "llmrouter-gateway-report-v1", "groups": result}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", help="normalized JSONL file, or - for stdin")
    parser.add_argument("--paired-outcomes", action="store_true",
                        help="also report matched status transitions and timing deltas for pairs successful in both arms")
    parser.add_argument("--first-dispatch", action="store_true",
                        help="also diagnose agreement with an explicitly host-observed first attempt")
    args = parser.parse_args(argv)
    try:
        if args.observations == "-":
            output = report(read_jsonl(sys.stdin, first_dispatch=args.first_dispatch),
                            paired_outcomes=args.paired_outcomes, first_dispatch=args.first_dispatch)
        else:
            with open(args.observations, encoding="utf-8") as stream:
                output = report(read_jsonl(stream, first_dispatch=args.first_dispatch),
                                paired_outcomes=args.paired_outcomes, first_dispatch=args.first_dispatch)
    except (OSError, UnicodeError, ValueError) as exc:
        # OSError may include a local path, but never observation contents.
        print(f"invalid observations: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(output, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
