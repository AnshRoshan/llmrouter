"""Audit a fixed matched task cohort from v1 gateway observations and external verdicts."""
from __future__ import annotations

import argparse
from collections import Counter
from decimal import Decimal, localcontext
import json
from pathlib import Path
import re
import sys
from typing import Any, BinaryIO

from report import ARMS, COST_SOURCES, EVIDENCE, GROUP_FIELDS, STATUSES, validate

MANIFEST = "llmrouter-gateway-task-manifest-v1"
LABELS = "llmrouter-gateway-task-labels-v1"
REPORT = "llmrouter-gateway-task-report-v1"
MAX_CASES = 1024  # per arm, total (not per task)
MAX_DOCUMENT_BYTES = 1_048_576
MAX_OBSERVATIONS_BYTES = 8 * MAX_DOCUMENT_BYTES
Record = dict[str, Any]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value))


def fields(value: Any, required: set[str], optional: set[str] | None = None) -> bool:
    return isinstance(value, dict) and required <= set(value) <= required | (optional or set())


def parse_json(data: bytes) -> Any:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate JSON field")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("non-finite JSON number")

    return json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject_constant)


def read_document(path: Path) -> Any:
    with path.open("rb") as stream:
        raw = stream.read(MAX_DOCUMENT_BYTES + 1)
    require(len(raw) <= MAX_DOCUMENT_BYTES, "manifest or labels exceed 1 MiB")
    return parse_json(raw)


def group(doc: Record) -> tuple[str, str, str]:
    require(all(identifier(doc.get(k)) for k in GROUP_FIELDS[:2]), "invalid experiment or gateway ID")
    require(doc.get("evidence") in EVIDENCE, "invalid evidence")
    return tuple(doc[k] for k in GROUP_FIELDS)


def task_manifest(doc: Any) -> dict[str, list[str]]:
    require(fields(doc, {"schema", "tasks", *GROUP_FIELDS}) and doc["schema"] == MANIFEST,
            "invalid task manifest fields or schema")
    group(doc)
    require(isinstance(doc["tasks"], list) and 1 <= len(doc["tasks"]) <= MAX_CASES,
            "expected 1..1024 tasks")
    tasks = {}
    seen = set()
    for task in doc["tasks"]:
        require(fields(task, {"task_id", "case_ids"}) and identifier(task["task_id"]), "invalid task")
        cases = task["case_ids"]
        require(isinstance(cases, list) and cases and all(map(identifier, cases)), "invalid task case IDs")
        require(task["task_id"] not in tasks, "duplicate task ID")
        require(len(set(cases)) == len(cases) and not seen.intersection(cases), "case belongs to multiple task turns")
        seen.update(cases)
        require(len(seen) <= MAX_CASES, "expected at most 1024 cases per arm")
        tasks[task["task_id"]] = cases
    return tasks


def read_observations(stream: BinaryIO, cohort: tuple[str, str, str], expected: set[str]) -> dict[str, dict[str, Record]]:
    """Reuse v1 validation; reject rather than silently filter a different experiment."""
    arms = {arm: {} for arm in ARMS}
    request_ids = {arm: set() for arm in ARMS}
    total = line = 0
    while raw := stream.readline(MAX_DOCUMENT_BYTES + 1):
        total += len(raw)
        line += 1
        require(total <= MAX_OBSERVATIONS_BYTES and len(raw) <= MAX_DOCUMENT_BYTES,
                "observation input exceeds 8 MiB total or 1 MiB per line")
        if not raw.strip() or raw.lstrip().startswith(b"#"):
            continue
        try:
            row = validate(parse_json(raw))
            require(group(row) == cohort, "observation outside declared cohort")
            require(identifier(row["case_id"]) and identifier(row["request_id"]), "invalid case or request ID")
            require(row["case_id"] in expected, "unexpected case")
            arm = row["arm"]
            require(row["case_id"] not in arms[arm] and row["request_id"] not in request_ids[arm],
                    "duplicate case or request; collapse retries first")
        except (ValueError, UnicodeError, RecursionError, OverflowError) as exc:
            # JSON decoder errors identify location, not raw input. Never copy the row.
            raise ValueError(f"observation line {line}: {exc}") from None
        arms[arm][row["case_id"]] = row
        request_ids[arm].add(row["request_id"])
    return arms


def independent_labels(doc: Any, cohort: tuple[str, str, str], tasks: dict[str, list[str]]) -> tuple[Record, dict]:
    require(fields(doc, {"schema", "labels", "source", "evaluator", "rubric", *GROUP_FIELDS})
            and doc["schema"] == LABELS, "invalid task label fields or schema")
    require(group(doc) == cohort, "labels outside declared cohort")
    source = "fixture" if cohort[2] == "synthetic" else "external"
    require(doc["source"] == source and identifier(doc["evaluator"]) and identifier(doc["rubric"]),
            "invalid label provenance")
    require(isinstance(doc["labels"], list) and len(doc["labels"]) <= len(tasks) * len(ARMS), "too many labels")
    labels = {}
    labeled_requests = {arm: set() for arm in ARMS}
    for label in doc["labels"]:
        require(fields(label, {"arm", "task_id", "request_ids", "verdict"}, {"score"}), "invalid label fields")
        arm, task = label["arm"], label["task_id"]
        require(arm in ARMS and identifier(task) and task in tasks, "unknown label task or arm")
        require((arm, task) not in labels, "duplicate task verdict")
        require(label["verdict"] in STATUSES, "invalid independent task verdict")
        ids = label["request_ids"]
        require(isinstance(ids, list) and len(ids) == len(tasks[task]) and all(map(identifier, ids))
                and len(set(ids)) == len(ids), "label must bind ordered request IDs to all task cases")
        require(not labeled_requests[arm].intersection(ids), "label request belongs to multiple tasks")
        labeled_requests[arm].update(ids)
        score = label.get("score")
        require(score is None or (type(score) in (int, float) and 0 <= score <= 1), "invalid independent task score")
        labels[arm, task] = label
    return {k: doc[k] for k in ("source", "evaluator", "rubric")}, labels


def decimal_total(values: list[int | float]) -> Decimal:
    # Match v1-normalized numbers, not a re-interpretation of original invoice
    # precision. 400 digits suffice for the bounded sums of finite IEEE doubles.
    with localcontext() as ctx:
        ctx.prec = 400
        return sum((Decimal(str(v)) for v in values), Decimal(0))


def decimal_average(total: Decimal, count: int) -> float:
    with localcontext() as ctx:
        ctx.prec = 400
        return float(total / count)


def costs(rows: list[Record], expected: int, successful_tasks: int | None) -> Record:
    by_source = {}
    totals = {}
    for source in COST_SOURCES:
        values = [r["cost"]["usd"] for r in rows if r.get("cost", {}).get("source") == source]
        if values:
            totals[source] = decimal_total(values)
            by_source[source] = {"priced_cases": len(values), "observed_total_usd": float(totals[source])}
    priced = sum(v["priced_cases"] for v in by_source.values())
    complete_source = next(iter(by_source)) if len(by_source) == 1 and priced == expected else None
    total = totals.get(complete_source)
    return {"priced_cases": priced, "unpriced_or_missing_cases": expected - priced, "by_source": by_source,
            "complete_source": complete_source, "total_usd": float(total) if total is not None else None,
            "usd_per_successful_task": decimal_average(total, successful_tasks) if total is not None and successful_tasks else None}


def arm_summary(tasks: dict[str, list[str]], rows: dict[str, Record], labels: dict, arm: str) -> Record:
    task_results = []
    ordered_rows = []
    observed_cases = {row["request_id"]: case for case, row in rows.items()}
    for task, cases in tasks.items():
        present = [rows[case] for case in cases if case in rows]
        missing = [case for case in cases if case not in rows]
        ordered_rows.extend(present)
        label = labels.get((arm, task))
        if label is not None:
            for case, request_id in zip(cases, label["request_ids"]):
                require((case not in rows or rows[case]["request_id"] == request_id)
                        and (request_id not in observed_cases or observed_cases[request_id] == case),
                        "label request ID does not match observed case")
        bound = label is not None and not missing
        verdict = label["verdict"] if bound else None
        score = label.get("score") if bound else None
        counts = Counter(r["status"] for r in present)
        task_results.append({"task_id": task, "case_ids": cases, "missing_case_ids": missing,
                             "observed_request_ids": [rows[c]["request_id"] if c in rows else None for c in cases],
                             "request_status": {s: counts[s] for s in STATUSES},
                             "label_present": label is not None, "label_bound": bound,
                             "verdict": verdict, "score": score,
                             "cost": costs(present, len(cases), None if verdict is None else int(verdict == "success"))})
    total = len(tasks)
    expected_cases = sum(map(len, tasks.values()))
    verdicts = Counter(t["verdict"] for t in task_results)
    known = total - verdicts[None]
    scores = [t["score"] for t in task_results if t["score"] is not None]
    successful = verdicts["success"] if known == total else None
    return {"expected_tasks": total, "expected_cases": expected_cases, "observed_cases": len(rows),
            "complete_request_tasks": sum(not t["missing_case_ids"] for t in task_results),
            "label_rows": sum(t["label_present"] for t in task_results), "bound_task_verdicts": known,
            "task_verdicts": {**{s: verdicts[s] for s in STATUSES}, "unknown": verdicts[None]},
            "task_success_rate": successful / total if successful is not None else None,
            "scored_tasks": len(scores), "mean_task_score": decimal_average(decimal_total(scores), total) if len(scores) == total else None,
            "cost": costs(ordered_rows, expected_cases, successful), "tasks": task_results}


def build_report(manifest: Record, tasks: dict[str, list[str]], arms: dict, provenance: Record | None, labels: dict) -> Record:
    summaries = {arm: arm_summary(tasks, arms[arm], labels, arm) for arm in ARMS}
    summaries_in_order = [summaries[arm] for arm in ARMS]
    complete_requests = all(s["observed_cases"] == s["expected_cases"] for s in summaries_in_order)
    complete_verdicts = all(s["bound_task_verdicts"] == s["expected_tasks"] for s in summaries_in_order)
    complete_scores = all(s["scored_tasks"] == s["expected_tasks"] for s in summaries_in_order)
    a, b = (s["cost"]["complete_source"] for s in summaries_in_order)
    comparable = a if a is not None and a == b else None
    # These are two observed points, never an interpolated frontier or promotion gate.
    points = None
    if complete_requests and complete_verdicts and complete_scores and comparable is not None:
        points = [{"arm": arm, "successful_tasks": summaries[arm]["task_verdicts"]["success"],
                   "mean_task_score": summaries[arm]["mean_task_score"],
                   "total_usd": summaries[arm]["cost"]["total_usd"], "cost_source": comparable} for arm in ARMS]
    return {"schema": REPORT, **dict(zip(GROUP_FIELDS, group(manifest))), "label_provenance": provenance,
            "arms": summaries, "comparison": {"complete_request_cohort": complete_requests,
            "complete_verdict_cohort": complete_verdicts, "complete_score_cohort": complete_scores,
            "comparable_cost_source": comparable, "cost_quality_points": points}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="predeclared task/turn cohort")
    parser.add_argument("observations", help="normalized v1 JSONL, or - for stdin")
    parser.add_argument("--labels", type=Path, help="independently generated task verdicts and optional scores")
    args = parser.parse_args(argv)
    try:
        manifest = read_document(args.manifest)
        tasks = task_manifest(manifest)
        cohort = group(manifest)
        expected = {case for cases in tasks.values() for case in cases}
        provenance, labels = independent_labels(read_document(args.labels), cohort, tasks) if args.labels else (None, {})
        if args.observations == "-":
            observations = read_observations(sys.stdin.buffer, cohort, expected)
        else:
            with Path(args.observations).open("rb") as stream:
                observations = read_observations(stream, cohort, expected)
        output = build_report(manifest, tasks, observations, provenance, labels)
    except OSError:
        print("task audit: could not read input file", file=sys.stderr)
        return 2
    except (ValueError, UnicodeError, RecursionError, OverflowError) as exc:
        print(f"task audit: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(output, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
