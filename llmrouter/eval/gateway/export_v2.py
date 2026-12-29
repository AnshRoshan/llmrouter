"""Join trusted host manifests and accepted v2 trace events, offline.

No gateway/provider calls, billing inference or task evaluation.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
import re
import sys
from typing import Any, Iterable

import report

MANIFEST_SCHEMA = "llmrouter-v2-host-manifest-v1"
COVERAGE_SCHEMA = "llmrouter-v2-export-coverage-v1"
TRACE_SCHEMA = "llmrouter-trace-v1"
_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
_URI_PREFIX = re.compile(
    r"^(?:https?|wss?|ftps?|file|data|mailto|ssh|s3|gs|urn|tel|ldaps?|redis|rediss|"
    r"postgres(?:ql)?|mysql|mongodb(?:\+srv)?|amqps?):", re.IGNORECASE
)
_OUTCOMES = {"succeeded": "success", "failed": "failure", "cancelled": "cancelled"}
_EVENTS = {"outcome_plan", "outcome", "outcome_final"}
_COUNTERS = {"input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"}
_OPTIONAL_COUNTERS = {"cache_miss_tokens", "cache_write_1h_tokens"}
_MAX_SAFE = (1 << 53) - 1
Pair = tuple[str, str]
Record = dict[str, Any]


def _object(value: Any, field: str) -> Record:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _shape(value: Any, required: set[str], optional: set[str], field: str) -> Record:
    obj = _object(value, field)
    if not required <= obj.keys() or obj.keys() - required - optional:
        raise ValueError(f"invalid {field} fields")
    return obj


def _opaque(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"invalid opaque {field}")
    return value


def _label(value: Any, field: str) -> str:
    # Metadata comes from the trusted host, not arbitrary log fields. Keep
    # identifiers bounded and reject URLs/control characters.
    if (not isinstance(value, str) or not value or value != value.strip()
            or "://" in value or _URI_PREFIX.match(value)
            or ("@" in value and ":" in value.split("@", 1)[0])
            or any(c.isspace() or ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise ValueError(f"invalid {field} identifier")
    try:
        if len(value.encode("utf-8")) > 256:
            raise ValueError(f"invalid {field} identifier")
    except UnicodeError:
        raise ValueError(f"invalid {field} identifier") from None
    return value


def _pair(value: Any, field: str) -> Pair:
    obj = _shape(value, {"model_id", "backend_id"}, set(), field)
    return _label(obj["model_id"], "model"), _label(obj["backend_id"], "backend")


def _unique_object(pairs: list[tuple[str, Any]]) -> Record:
    obj: Record = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _constant(_value: str) -> None:
    raise ValueError("nonfinite JSON number")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite JSON number")
    return number


def _loads(data: str) -> Any:
    try:
        return json.loads(data, object_pairs_hook=_unique_object, parse_constant=_constant,
                          parse_float=_finite_float)
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise ValueError("invalid or ambiguous JSON") from None


def _manifest(value: Any) -> tuple[Record, dict[Pair, Record], dict[str, Record]]:
    obj = _shape(value, {"schema", "experiment_id", "gateway", "evidence", "routes", "requests"},
                 set(), "host manifest")
    if obj["schema"] != MANIFEST_SCHEMA or obj["evidence"] not in report.EVIDENCE:
        raise ValueError("invalid manifest schema or evidence")
    group = {k: _label(obj[k], k) for k in ("experiment_id", "gateway", "evidence")}
    if not isinstance(obj["routes"], list) or not isinstance(obj["requests"], list) or not obj["requests"]:
        raise ValueError("manifest requires route mappings and nonempty requests")
    routes: dict[Pair, Record] = {}
    for raw in obj["routes"]:
        row = _shape(raw, {"model_id", "backend_id", "provider"}, set(), "route mapping")
        pair = _pair({k: row[k] for k in ("model_id", "backend_id")}, "route mapping")
        if pair in routes:
            raise ValueError("duplicate route mapping")
        routes[pair] = {"provider": _label(row["provider"], "provider"),
                        "model": pair[0], "backend": pair[1]}

    hosts: dict[str, Record] = {}
    cases: set[tuple[str, str]] = set()
    optional = {"status", "session_id", "latency_ms", "ttft_ms", "decision_latency_ms",
                "cost", "quality", "usage_source", "fallback", "response_cache_hit"}
    for raw in obj["requests"]:
        host = _shape(raw, {"request_id", "case_id", "arm"}, optional, "host request")
        rid = _opaque(host["request_id"], "request_id")
        case = _opaque(host["case_id"], "case_id")
        arm = host["arm"]
        if arm not in report.ARMS:
            raise ValueError("invalid manifest arm")
        if rid in hosts or (arm, case) in cases:
            raise ValueError("duplicate manifest request or case within arm")
        cases.add((arm, case))
        status = host.get("status")
        if status is not None and status not in report.STATUSES:
            raise ValueError("invalid host status assertion")
        source = host.get("usage_source")
        if source is not None and (source not in report.USAGE_SOURCES
                or (source == "fixture") != (group["evidence"] == "synthetic")):
            raise ValueError("invalid manifest usage provenance")
        if host.get("session_id") is not None:
            _opaque(host["session_id"], "session_id")
        if host.get("cost") is not None:
            _shape(host["cost"], {"source", "usd"}, set(), "host cost")
        if host.get("quality") is not None:
            if not isinstance(host["quality"], list):
                raise ValueError("invalid host quality labels")
            for label in host["quality"]:
                _label(_shape(label, {"metric", "score"}, set(), "quality label")["metric"],
                       "quality metric")
        # Reuse scorecard validation for metadata even when a final is missing.
        # A temporary status is solely a validation placeholder and discarded;
        # the only status emitted comes from a correlated accepted final.
        fields = {**group, "schema": report.SCHEMA, "request_id": rid, "case_id": case,
                  "arm": arm, "status": status or "success"}
        fields.update({k: host[k] for k in optional - {"status", "usage_source"} if k in host})
        normalized = report.validate(fields)
        normalized.pop("status")
        judgments = normalized.pop("quality")
        if judgments:
            normalized["quality"] = [{"metric": k, "score": v} for k, v in judgments.items()]
        hosts[rid] = {"observation": {"schema": report.SCHEMA, **normalized},
                      "expected_status": status, "usage_source": source}
    return group, routes, hosts


def _usage(value: Any) -> Record:
    row = _shape(value, _COUNTERS, _OPTIONAL_COUNTERS, "attempt usage")
    if any(type(v) is not int or not 0 <= v <= _MAX_SAFE for v in row.values()):
        raise ValueError("invalid attempt usage count")
    if sum(row[k] for k in _COUNTERS) > _MAX_SAFE:
        raise ValueError("invalid attempt usage total")
    misses = row.get("cache_miss_tokens")
    if misses is not None and not row["cache_write_tokens"] <= misses <= (
            row["input_tokens"] + row["cache_write_tokens"]):
        raise ValueError("invalid attempt cache misses")
    if row.get("cache_write_1h_tokens", 0) > row["cache_write_tokens"]:
        raise ValueError("invalid attempt 1h write subset")
    return dict(row)


def _insert(index: dict[Any, Record], key: Any, row: Record, field: str) -> int:
    if key in index:
        if index[key] != row:
            raise ValueError(f"conflicting {field}")
        return 1
    index[key] = row
    return 0


def _index_trace(lines: Iterable[str], hosts: dict[str, Record], routes: dict[Pair, Record]):
    plans: dict[tuple[str, str], Record] = {}
    attempts: dict[tuple[str, str, str], Record] = {}
    finals: dict[str, Record] = {}
    decisions: dict[str, Record] = {}
    events: dict[str, Record] = {}
    final_ids: dict[str, Record] = {}
    attempt_ids: dict[tuple[str, str, str], Record] = {}
    # Every trace statement about a decision's plan must agree, including
    # when rotation lost the original plan row.
    plan_pairs: dict[tuple[str, str], Record] = {}
    duplicates = 0
    for line_no, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            raw = _object(_loads(line), "trace row")
            event = raw.get("event")
            if not isinstance(event, str) or event not in _EVENTS:
                continue
            rid = _opaque(raw.get("request_id"), "request_id")
            if rid not in hosts:
                continue
            # The supported stateless writer omits mode. A retained tail can
            # lose the plan yet keep authoritative-affinity no-learning
            # attempt/final rows; false learning flags alone do not prove mode.
            if "mode" in raw:
                raise ValueError("unsupported receipt mode")
            if raw.get("schema") != TRACE_SCHEMA:
                raise ValueError("invalid v2 trace schema")
            did = _opaque(raw.get("decision_id"), "decision_id")
            planned = _pair(raw.get("planned"), "planned pair")
            if planned not in routes:
                raise ValueError("planned pair is outside manifest route mapping")
            key = rid, did
            _insert(decisions, did, {"request_id": rid}, "decision ownership")
            _insert(plan_pairs, key, {"planned": planned}, "decision planned pair")
            base = {"request_id": rid, "decision_id": did, "planned": planned}
            if event == "outcome_plan":
                count = raw.get("authorized_pair_count")
                if type(count) is not int or count <= 0 or raw.get("session_learning") is not False:
                    raise ValueError("invalid accepted plan row")
                duplicates += _insert(plans, key, {**base, "count": count}, "plan receipt")
                continue

            outcome = raw.get("outcome")
            if not isinstance(outcome, str) or outcome not in _OUTCOMES:
                raise ValueError("invalid accepted outcome")
            # This exporter targets the currently shipped session-stateless
            # v2 contract, not a future learning protocol with new semantics.
            if raw.get("learning_applied") is not False:
                raise ValueError("invalid accepted stateless outcome row")
            row = {**base, "outcome": outcome, "learning_applied": raw["learning_applied"]}
            if event == "outcome":
                eid = _opaque(raw.get("event_id"), "event_id")
                aid = _opaque(raw.get("attempt_id"), "attempt_id")
                actual = _pair(raw.get("actual"), "actual pair")
                if actual not in routes:
                    raise ValueError("actual pair is outside manifest route mapping")
                row.update(event_id=eid, attempt_id=aid, actual=actual)
                if "usage" in raw:
                    row["usage"] = _usage(raw["usage"])
                if "latency_ms" in raw:
                    latency = raw["latency_ms"]
                    if (type(latency) not in (int, float)
                            or not 0 <= latency <= _MAX_SAFE or not math.isfinite(latency)):
                        raise ValueError("invalid attempt latency")
                    row["attempt_latency_ms"] = latency
                _insert(events, eid, row, "attempt event ID")
                _insert(attempt_ids, (*key, aid), row, "attempt ID")
                duplicates += _insert(attempts, (*key, eid), row, "attempt receipt")
            else:
                fid = _opaque(raw.get("final_event_id"), "final_event_id")
                row["final_event_id"] = fid
                served_fields = {"served_attempt_id", "served_attempt_event_id", "actual"}
                if outcome == "succeeded":
                    row["served_attempt_id"] = _opaque(raw.get("served_attempt_id"), "served_attempt_id")
                    row["served_attempt_event_id"] = _opaque(raw.get("served_attempt_event_id"),
                                                            "served_attempt_event_id")
                    row["actual"] = _pair(raw.get("actual"), "final actual pair")
                    if row["actual"] not in routes:
                        raise ValueError("final pair is outside manifest route mapping")
                elif served_fields & raw.keys():
                    raise ValueError("failed/cancelled final cannot name a winner")
                _insert(final_ids, fid, row, "final event ID")
                duplicates += _insert(finals, rid, row, "logical request final")
        except ValueError as exc:
            # No request values or raw trace content in parser errors.
            raise ValueError(f"trace line {line_no}: {exc}") from None
    return plans, attempts, finals, plan_pairs, events, attempt_ids, duplicates


def export(manifest: Any, trace_lines: Iterable[str]) -> tuple[list[Record], Record]:
    """Return scorecard JSONL rows and a separate manifest coverage result.

    No missing final or serving attempt is converted to a fake failure/success.
    Legitimate multiple plans are allowed; the primary route is then unknown.
    """
    group, routes, hosts = _manifest(manifest)
    plans, attempts, finals, plan_pairs, events, attempt_ids, duplicates = _index_trace(
        trace_lines, hosts, routes
    )
    plan_count = Counter(rid for rid, _ in plan_pairs)
    rows: list[Record] = []
    unresolved: list[Record] = []
    counts = {a: {"manifest": 0, "exported": 0, "unresolved": 0,
                  "missing_selected_route": 0, "success_missing_usage": 0}
              for a in report.ARMS}
    for rid, host in hosts.items():
        obs = dict(host["observation"])
        arm = counts[obs["arm"]]
        arm["manifest"] += 1

        def missing(reason: str) -> None:
            arm["unresolved"] += 1
            unresolved.append({"request_id": rid, "case_id": obs["case_id"],
                               "arm": obs["arm"], "reason": reason})

        final = finals.get(rid)
        if final is None:
            missing("missing_final")
            continue
        status = _OUTCOMES[final["outcome"]]
        if host["expected_status"] is not None and status != host["expected_status"]:
            raise ValueError("host status contradicts accepted final")
        key = rid, final["decision_id"]
        if status == "success":
            winner_key = (*key, final["served_attempt_event_id"])
            winner = attempts.get(winner_key)
            if winner is None:
                # If an incompatible receipt is present this is corruption,
                # not ordinary rotation/log loss.
                if (winner_key[2] in events
                        or (*key, final["served_attempt_id"]) in attempt_ids):
                    raise ValueError("final references a different attempt")
                missing("missing_served_attempt")
                continue
            if (winner["outcome"] != "succeeded" or winner["actual"] != final["actual"]
                    or winner["attempt_id"] != final["served_attempt_id"]):
                raise ValueError("final does not match its successful served attempt")
            if obs.get("response_cache_hit") is True:
                raise ValueError("served attempt conflicts with host response-cache hit")
            obs["served_route"] = routes[winner["actual"]]
            source = host["usage_source"]
            if "usage" in winner and source is not None:
                obs["usage"] = {"source": source, **winner["usage"]}
            else:
                arm["success_missing_usage"] += 1
        # Final no-winner status is authoritative even if an earlier plan row
        # rotated out. Never attach an upstream hedge's usage to failed delivery.
        obs["status"] = status
        if key in plans and plan_count[rid] == 1:
            obs["selected_route"] = routes[final["planned"]]
        else:
            arm["missing_selected_route"] += 1
        report.validate(obs)
        rows.append(obs)
        arm["exported"] += 1
    coverage = {
        "schema": COVERAGE_SCHEMA, **group, "manifest_requests": len(hosts),
        "exported_requests": len(rows), "unresolved_requests": len(unresolved),
        "complete": not unresolved, "by_arm": counts,
        "duplicate_trace_rows_ignored": duplicates, "unresolved": unresolved,
    }
    return rows, coverage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", help="trusted host manifest JSON")
    parser.add_argument("traces", nargs="+", help="accepted trace JSONL files; one '-' reads stdin")
    parser.add_argument("--coverage", default="-", help="new coverage JSON file (default stderr)")
    args = parser.parse_args(argv)
    try:
        if args.traces.count("-") > 1:
            raise ValueError("stdin can only be used once")
        with open(args.manifest, encoding="utf-8") as handle:
            manifest = _loads(handle.read())

        def lines():
            for path in args.traces:
                if path == "-":
                    yield from sys.stdin
                else:
                    with open(path, encoding="utf-8") as handle:
                        yield from handle

        rows, coverage = export(manifest, lines())
        if args.coverage == "-":
            print(json.dumps(coverage, sort_keys=True), file=sys.stderr)
        else:
            # Never overwrite another run's coverage or a user input file.
            with open(args.coverage, "x", encoding="utf-8") as handle:
                json.dump(coverage, handle, sort_keys=True, indent=2)
                handle.write("\n")
        for row in rows:
            print(json.dumps(row, sort_keys=True))
        return 0 if coverage["complete"] else 2
    except (OSError, UnicodeError):
        print("export error: could not read/write UTF-8 input or coverage", file=sys.stderr)
        return 1
    except (ValueError, RecursionError) as exc:
        print(f"export error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
