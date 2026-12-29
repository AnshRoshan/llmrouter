"""Offline reliability diagnostics of existing portable-v2 heuristic quality scores."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import defaultdict
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

# Run the source checkout's actual score function, not an installed older engine.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from llmrouter.learning import FEATURE_NAMES, N_FEATURES, PORTABLE_CHECKPOINT_FORMAT, QualityModel
from llmrouter.pricing import PriceCard
from llmrouter.types import WorkloadClass

MANIFEST = "llmrouter-quality-audit-manifest-v1"
LABELS = "llmrouter-quality-audit-labels-v1"
REPORT = "llmrouter-quality-audit-report-v1"
SENSITIVITY_REPORT = "llmrouter-quality-audit-sensitivity-v1"
MAX_BYTES = 1_048_576
MAX_CASES = 2048
MAX_GROUPS = 4096
EDGES = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0)
Record = dict[str, Any]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value))


def model_identifier(value: Any) -> bool:
    # Exact configured model IDs may use provider/model and a final :tag.
    # Nonempty segments and this narrow alphabet exclude URLs with schemes,
    # userinfo, queries, traversal, percent escapes and absolute paths.
    segment = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
    return (isinstance(value, str) and 1 <= len(value) <= 128
            and bool(re.fullmatch(rf"(?:{segment}/)*{segment}(?::{segment})?", value)))


def fields(value: Any, keys: set[str]) -> bool:
    return isinstance(value, dict) and set(value) == keys


def unit(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1


def read_document(path: Path) -> tuple[Any, str]:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate JSON field")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("non-finite JSON number")

    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES, "input document exceeds 1 MiB")
    return (json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject_constant),
            hashlib.sha256(raw).hexdigest())


def load_checkpoint(doc: Any) -> QualityModel:
    require(fields(doc, {"format", "feature_names", "shrinkage_k", "heads"})
            and doc["format"] == PORTABLE_CHECKPOINT_FORMAT, "expected a frozen portable-v2 checkpoint")
    require(doc["feature_names"] == list(FEATURE_NAMES), "checkpoint feature order must match portable-v2")
    require(isinstance(doc["heads"], dict) and len(doc["heads"]) <= 256, "invalid checkpoint head count")
    for model, head in doc["heads"].items():
        require(model_identifier(model) and fields(head, {"bias", "weights", "samples"}), "invalid checkpoint head")
    try:
        return QualityModel.from_dict(doc)
    except (ValueError, KeyError, TypeError, OverflowError):
        raise ValueError("invalid portable-v2 checkpoint") from None


def validate_manifest(doc: Any, checkpoint_hash: str) -> tuple[dict, dict[str, Record]]:
    require(fields(doc, {"schema", "dataset_id", "evidence", "checkpoint_sha256", "feature_names",
                         "priors_id", "training_group_ids", "priors", "cases"}) and doc["schema"] == MANIFEST,
            "invalid audit manifest")
    require(identifier(doc["dataset_id"]) and identifier(doc["priors_id"])
            and doc["evidence"] in ("synthetic", "external"), "invalid manifest provenance")
    require(doc["checkpoint_sha256"] == checkpoint_hash, "checkpoint content hash mismatch")
    require(doc["feature_names"] == list(FEATURE_NAMES), "feature order must match portable-v2")
    training = doc["training_group_ids"]
    require(isinstance(training, list) and 1 <= len(training) <= MAX_GROUPS and all(map(identifier, training))
            and len(set(training)) == len(training), "expected unique attested training group IDs")
    train_groups = set(training)
    workloads = {w.value for w in WorkloadClass}
    require(isinstance(doc["priors"], list) and 1 <= len(doc["priors"]) <= MAX_CASES, "invalid priors")
    cards = {}
    for row in doc["priors"]:
        require(fields(row, {"model_id", "workload", "score"}) and model_identifier(row["model_id"])
                and isinstance(row["workload"], str) and row["workload"] in workloads and unit(row["score"]),
                "invalid explicit eligible prior")
        pair = row["model_id"], row["workload"]
        require(pair not in cards, "duplicate model/workload prior")
        # Pricing is not part of this diagnostic. Only the declared prior is used.
        cards[pair] = PriceCard(row["model_id"], 0.0, 0.0, quality_prior={row["workload"]: float(row["score"])})
    require(isinstance(doc["cases"], list) and 1 <= len(doc["cases"]) <= MAX_CASES, "invalid case count")
    cases = {}
    for row in doc["cases"]:
        require(fields(row, {"case_id", "group_id", "model_id", "workload", "features"})
                and all(identifier(row[k]) for k in ("case_id", "group_id", "workload"))
                and model_identifier(row["model_id"]),
                "invalid held-out case")
        require(row["case_id"] not in cases, "duplicate held-out case ID")
        require(row["group_id"] not in train_groups, "evaluation group overlaps attested training groups")
        require((row["model_id"], row["workload"]) in cards, "missing explicit model/workload prior")
        x = row["features"]
        require(isinstance(x, list) and len(x) == N_FEATURES and all(map(unit, x)), "invalid portable-v2 feature vector")
        workload_onehot = [int(name == "wl_" + row["workload"]) for name in FEATURE_NAMES[:6]]
        require(x[:6] == workload_onehot, "features disagree with declared workload")
        cases[row["case_id"]] = row
    return cards, cases


def validate_labels(doc: Any, manifest: Record, manifest_hash: str, cases: dict[str, Record]) -> dict[str, int | None]:
    require(fields(doc, {"schema", "dataset_id", "evidence", "manifest_sha256", "evaluator", "rubric", "label_kind", "labels"})
            and doc["schema"] == LABELS and doc["label_kind"] == "absolute_binary", "expected independent absolute binary labels")
    require(doc["manifest_sha256"] == manifest_hash, "label manifest content hash mismatch")
    require(doc["dataset_id"] == manifest["dataset_id"] and doc["evidence"] == manifest["evidence"]
            and identifier(doc["evaluator"]) and identifier(doc["rubric"]), "label dataset or provenance mismatch")
    require(isinstance(doc["labels"], list) and len(doc["labels"]) <= len(cases), "invalid label count")
    labels = {}
    for row in doc["labels"]:
        require(fields(row, {"case_id", "group_id", "model_id", "workload", "outcome"})
                and identifier(row["case_id"]) and row["case_id"] in cases, "invalid label case")
        case_id = row["case_id"]
        require(case_id not in labels, "duplicate held-out label")
        require(all(row[k] == cases[case_id][k] for k in ("group_id", "model_id", "workload")), "label binding mismatch")
        outcome = row["outcome"]
        require(outcome is None or (type(outcome) is int and outcome in (0, 1)), "outcome must be binary 0/1 or null")
        labels[case_id] = outcome
    return labels


def predict(model: QualityModel, cards: dict, cases: dict[str, Record], labels: dict[str, int | None]) -> list[Record]:
    observations = []
    for case_id, case in sorted(cases.items()):
        workload = WorkloadClass(case["workload"])
        card = cards[case["model_id"], workload.value]
        prior_score = card.quality(workload.value)
        # Use the same deployed scorer as policy.py. No sigmoid approximation,
        # retraining, recalibration, provider request, or fleet selection here.
        deployed_score = model.quality(card, workload, tuple(float(v) for v in case["features"]))
        require(unit(deployed_score), "deployed score outside audit range")
        head = model.heads.get(case["model_id"])
        observations.append({**{k: case[k] for k in ("case_id", "group_id", "model_id", "workload")},
                             "prior_score": prior_score, "deployed_score": deployed_score,
                             "head_present": head is not None, "head_samples": head.samples if head else None,
                             "label_present": case_id in labels, "outcome": labels.get(case_id)})
    return observations


def mean(values: list[float]) -> float | None:
    return math.fsum(values) / len(values) if values else None


def log_loss(score: float, outcome: int) -> float | None:
    # Incorrect exact certainty has infinite mathematical loss. JSON cannot
    # express it; count explicitly and suppress the aggregate, never epsilon-clip.
    if (score == 0 and outcome == 1) or (score == 1 and outcome == 0):
        return None
    return -math.log(score) if outcome else -math.log1p(-score)


def metrics(rows: list[Record], key: str) -> Record:
    # All rows passed here have an independent binary outcome, same for both scores.
    losses, groups = [], defaultdict(list)
    bins = [[] for _ in EDGES[1:]]
    for row in rows:
        score, outcome = row[key], row["outcome"]
        pair = ((score - outcome) ** 2, log_loss(score, outcome))
        losses.append(pair)
        groups[row["group_id"]].append(pair)
        bins[bisect_right(EDGES[1:-1], score)].append(row)
    bad = sum(log is None for _, log in losses)
    brier = mean([loss for loss, _ in losses])
    log = mean([v for _, v in losses]) if not bad else None
    group_brier = mean([mean([v for v, _ in group]) for group in groups.values()])
    group_log = mean([mean([v for _, v in group]) for group in groups.values()]) if not bad else None
    reliability = []
    for i, bucket in enumerate(bins):
        reliability.append({"lower": EDGES[i], "upper": EDGES[i + 1], "upper_inclusive": i == len(bins) - 1,
                            "rows": len(bucket), "groups": len({r["group_id"] for r in bucket}),
                            "mean_score": mean([r[key] for r in bucket]),
                            "observed_success_fraction": mean([r["outcome"] for r in bucket])})
    gap = (math.fsum(b["rows"] * abs(b["mean_score"] - b["observed_success_fraction"])
                     for b in reliability if b["rows"]) / len(rows)) if rows else None
    return {"brier": brier, "log_loss": log, "wrong_certainty_rows": bad,
            "group_balanced_brier": group_brier, "group_balanced_log_loss": group_log,
            "reliability_bins": reliability, "row_weighted_bin_gap": gap}


def summarize(rows: list[Record]) -> Record:
    labeled = [row for row in rows if row["outcome"] is not None]
    expected_groups = {r["group_id"] for r in rows}
    missing_groups = {r["group_id"] for r in rows if r["outcome"] is None}
    group_counts = defaultdict(int)
    for row in labeled:
        group_counts[row["group_id"]] += 1
    return {"expected_rows": len(rows), "labeled_rows": len(labeled), "missing_labels": len(rows) - len(labeled),
            "absent_label_rows": sum(not r["label_present"] for r in rows),
            "explicit_unknown_labels": sum(r["label_present"] and r["outcome"] is None for r in rows),
            "expected_groups": len(expected_groups), "labeled_groups": len(group_counts),
            "fully_labeled_groups": len(expected_groups - missing_groups),
            "largest_labeled_group_rows": max(group_counts.values(), default=0),
            "complete_label_coverage": bool(rows) and len(labeled) == len(rows),
            "head_present_rows": sum(r["head_present"] for r in rows),
            "labeled_head_rows": sum(r["head_present"] for r in labeled),
            "no_head_rows": sum(not r["head_present"] for r in rows),
            "zero_sample_head_rows": sum(r["head_samples"] == 0 for r in rows),
            "prior_fallback_rows": sum(not r["head_samples"] for r in rows),
            "prior": metrics(labeled, "prior_score"), "deployed": metrics(labeled, "deployed_score")}


def build_report(manifest: Record, labels_doc: Record, checkpoint_hash: str, manifest_hash: str,
                 label_hash: str, predictions: list[Record]) -> Record:
    slices = defaultdict(list)
    for row in predictions:
        slices[row["model_id"], row["workload"]].append(row)
    return {"schema": REPORT, "interpretation": "heuristic_scores_as_candidate_forecasts_only",
            "dataset_id": manifest["dataset_id"], "evidence": manifest["evidence"],
            "checkpoint_sha256": checkpoint_hash, "manifest_sha256": manifest_hash, "labels_sha256": label_hash,
            "checkpoint_format": PORTABLE_CHECKPOINT_FORMAT, "priors_id": manifest["priors_id"],
            "label_provenance": {k: labels_doc[k] for k in ("evaluator", "rubric", "label_kind")},
            "split": {"provenance": "caller_attested_not_authenticated", "training_groups": len(manifest["training_group_ids"]),
                      "evaluation_groups": len({row["group_id"] for row in predictions}), "declared_overlap": 0},
            "overall": summarize(predictions), "by_model_workload": [
                {"model_id": model_id, "workload": workload, **summarize(rows)}
                for (model_id, workload), rows in sorted(slices.items())], "cases": predictions}


def brier_delta_bounds(rows: list[Record]) -> Record:
    """Sharp paired Brier-delta bounds for a frozen cohort's missing outcomes.

    Both forecasts face the *same* unknown binary judgment. We use exact
    ratios of the existing binary64 scores through aggregation, then round
    the reported endpoints to JSON numbers. This avoids cancellation when
    two nearly equal scores yield almost identical losses.
    """
    require(bool(rows), "sensitivity requires at least one expected case")
    intervals = []
    groups = defaultdict(list)
    for row in rows:
        require(unit(row.get("prior_score")) and unit(row.get("deployed_score")),
                "sensitivity requires paired valid scores for every expected case")
        prior, deployed = Fraction(row["prior_score"]), Fraction(row["deployed_score"])
        d0 = (deployed - prior) * (deployed + prior)
        d1 = (deployed - prior) * (deployed + prior - 2)
        observed = None if row["outcome"] is None else (d0 if row["outcome"] == 0 else d1)
        interval = (min(d0, d1), max(d0, d1), None) if observed is None else (observed, observed, observed)
        intervals.append(interval)
        groups[row["group_id"]].append(interval)

    def average(parts):
        return tuple(
            sum(values) / len(values) if values else None
            for values in ([x for x in column if x is not None] for column in zip(*parts))
        )

    def export(bounds):
        return {key: float(value) if value is not None else None
                for key, value in zip(("expected_delta_lower", "expected_delta_upper", "labeled_only_delta"), bounds)}

    # All expected rows/groups, including entirely unlabeled groups, have
    # fixed weights for the interval endpoints. The descriptive labeled-only
    # delta, by contrast, has the audit's original observed denominators.
    return {"paired_score_rows": len(rows), "paired_score_groups": len(groups),
            "row_weighted": export(average(intervals)),
            "group_balanced": export(average([average(group) for group in groups.values()]))}


def add_missing_outcome_sensitivity(report: Record) -> Record:
    """Produce a separately versioned, opt-in augmentation of the audit."""
    report["schema"] = SENSITIVITY_REPORT
    report["brier_sensitivity_definition"] = {
        "delta": "deployed_minus_prior",
        "target": "frozen_declared_cases_only",
        "missing_outcomes": "all_binary_completions",
        "log_loss_bounds": "not_computed",
    }
    report["overall"]["brier_delta_sensitivity"] = brier_delta_bounds(report["cases"])
    slices = defaultdict(list)
    for row in report["cases"]:
        slices[row["model_id"], row["workload"]].append(row)
    for summary in report["by_model_workload"]:
        summary["brier_delta_sensitivity"] = brier_delta_bounds(slices[summary["model_id"], summary["workload"]])
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("labels", type=Path)
    parser.add_argument("--missing-outcome-sensitivity", action="store_true",
                        help="also report sharp paired Brier-delta bounds over missing binary outcomes")
    args = parser.parse_args(argv)
    try:
        checkpoint, checkpoint_hash = read_document(args.checkpoint)
        manifest, manifest_hash = read_document(args.manifest)
        label_doc, label_hash = read_document(args.labels)
        cards, cases = validate_manifest(manifest, checkpoint_hash)
        model = load_checkpoint(checkpoint)
        labels = validate_labels(label_doc, manifest, manifest_hash, cases)
        predictions = predict(model, cards, cases, labels)
        output = build_report(manifest, label_doc, checkpoint_hash, manifest_hash, label_hash, predictions)
        if args.missing_outcome_sensitivity:
            output = add_missing_outcome_sensitivity(output)
    except OSError:
        print("quality audit: could not read input", file=sys.stderr)
        return 2
    except (ValueError, UnicodeError, RecursionError, OverflowError) as exc:
        print(f"quality audit: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(output, sort_keys=True, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
