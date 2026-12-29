"""Offline synthetic experiment: seal a shrinkage challenger, then test it once."""
from __future__ import annotations

import argparse
from collections import defaultdict
from fractions import Fraction
import json
from pathlib import Path
import sys

# Use the adjacent checkout's frozen manifest, deployed scorer and sensitivity logic,
# including when launched with Python's isolated (-I) flag. No installed package.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit

METHOD = "single-slice-prior-deployed-eighths-v1"
SEAL = "llmrouter-quality-challenger-seal-v1"
REPORT = "llmrouter-quality-challenger-report-v1"
DENOMINATOR = 8


def blended(row, index):
    # A convex combination of the actual binary64 scores, rounded once.
    prior, deployed = Fraction(row["prior_score"]), Fraction(row["deployed_score"])
    return float(((DENOMINATOR - index) * prior + index * deployed) / DENOMINATOR)


def fit(rows):
    groups = defaultdict(list)
    class_groups = {0: set(), 1: set()}
    for row in rows:
        groups[row["group_id"]].append(row)
        if row["outcome"] is not None:
            class_groups[row["outcome"]].add(row["group_id"])
    reasons = []
    if any(row["outcome"] is None for row in rows):
        reasons.append("incomplete_calibration_labels")
    if len(groups) < 8 or min(map(len, class_groups.values())) < 2:
        reasons.append("too_few_declared_groups_or_class_groups")
    if any(not row["head_samples"] for row in rows):
        reasons.append("absent_or_zero_support_head")
    if len({row["deployed_score"] for row in rows}) < 2:
        reasons.append("no_score_variation")
    choice = None
    if not reasons:
        def objective(index):
            # All calibration outcomes are known. Equal total weight per group;
            # use the very same rounded challenger forecasts evaluated downstream.
            loss = sum(sum((Fraction(blended(r, index)) - r["outcome"]) ** 2 for r in group)
                       / len(group) for group in groups.values()) / len(groups)
            return loss, -index  # Exact ties prefer the unchanged deployed score.
        choice = min(range(DENOMINATOR + 1), key=objective)
    return {"status": "insufficient_support" if reasons else "fitted", "reasons": reasons,
            "eighths": choice, "calibration_rows": len(rows), "calibration_groups": len(groups),
            "groups_with_zero": len(class_groups[0]), "groups_with_one": len(class_groups[1])}


def prepare(args):
    checkpoint, checkpoint_hash = audit.read_document(args.checkpoint)
    model = audit.load_checkpoint(checkpoint)
    cal, cal_hash = audit.read_document(args.cal_manifest)
    test, test_hash = audit.read_document(args.test_manifest)
    cal_cards, cal_cases = audit.validate_manifest(cal, checkpoint_hash)
    test_cards, test_cases = audit.validate_manifest(test, checkpoint_hash)
    audit.require(cal["evidence"] == test["evidence"] == "synthetic", "synthetic fixtures only")
    audit.require(cal["dataset_id"] != test["dataset_id"], "calibration and test need separate dataset IDs")
    audit.require(set(cal["training_group_ids"]) == set(test["training_group_ids"]),
                  "training attestations differ")
    audit.require(cal_cases.keys().isdisjoint(test_cases), "calibration/test case ID overlap")
    audit.require({r["group_id"] for r in cal_cases.values()}.isdisjoint(r["group_id"] for r in test_cases.values()),
                  "calibration/test group overlap")
    audit.require(len(cal["priors"]) == 1 and cal["priors"] == test["priors"]
                  and cal["priors_id"] == test["priors_id"], "one identical declared model/workload prior required")
    labels, labels_hash = audit.read_document(args.cal_labels)
    cal_outcomes = audit.validate_labels(labels, cal, cal_hash, cal_cases)
    rows = audit.predict(model, cal_cards, cal_cases, cal_outcomes)
    seal = {"schema": SEAL, "method": METHOD, "evidence": "synthetic",
            "checkpoint_sha256": checkpoint_hash, "cal_manifest_sha256": cal_hash,
            "test_manifest_sha256": test_hash, "cal_labels_sha256": labels_hash,
            "priors_id": cal["priors_id"], "prior": cal["priors"][0],
            "evaluator": labels["evaluator"], "rubric": labels["rubric"],
            "training_group_provenance": "caller_attested_not_authenticated", **fit(rows)}
    return seal, model, test, test_cards, test_cases


def evaluate(args, seal, model, test, cards, cases):
    # Re-derive the sealed result from calibration-only inputs before even
    # opening test labels. Canonical JSON also distinguishes false/0 and 1/1.0.
    supplied, seal_hash = audit.read_document(args.seal)
    audit.require(json.dumps(supplied, sort_keys=True) == json.dumps(seal, sort_keys=True),
                  "seal differs from calibration-only reconstruction")
    labels, labels_hash = audit.read_document(args.test_labels)
    outcomes = audit.validate_labels(labels, test, seal["test_manifest_sha256"], cases)
    audit.require(all(labels[k] == seal[k] for k in ("evaluator", "rubric")), "test evaluator/rubric mismatch")
    rows = audit.predict(model, cards, cases, outcomes)
    known = [r for r in rows if r["outcome"] is not None]
    output = {"schema": REPORT, "evidence": "synthetic", "seal_sha256": seal_hash,
              "test_labels_sha256": labels_hash, "seal": seal, "test_rows": len(rows),
              "test_groups": len({r["group_id"] for r in rows}), "known_labels": len(known),
              "absent_labels": sum(not r["label_present"] for r in rows),
              "explicit_unknown_labels": sum(r["label_present"] and r["outcome"] is None for r in rows),
              "target": "declared_synthetic_test_cohort_only",
              "metrics": {name: audit.metrics(known, name + "_score") for name in ("prior", "deployed")},
              "challenger_minus_baseline_brier_bounds": None}
    if seal["status"] == "fitted":
        for row in rows:
            row["challenger_score"] = blended(row, seal["eighths"])
        output["metrics"]["challenger"] = audit.metrics(known, "challenger_score")
        # Reuse the sharp finite-cohort paired bounds from #171 (not confidence
        # intervals). Adapt its prior/deployed field names locally, never mutate inputs.
        output["challenger_minus_baseline_brier_bounds"] = {
            name: audit.brier_delta_bounds([{**r, "prior_score": r[name + "_score"],
                                             "deployed_score": r["challenger_score"]} for r in rows])
            for name in ("prior", "deployed")}
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    for name in ("fit", "evaluate"):
        command = sub.add_parser(name)
        for arg in ("checkpoint", "cal_manifest", "cal_labels", "test_manifest"):
            command.add_argument(arg, type=Path)
        if name == "evaluate":
            command.add_argument("seal", type=Path)
            command.add_argument("test_labels", type=Path)
    args = parser.parse_args(argv)
    try:
        prepared = prepare(args)
        result = prepared[0] if args.mode == "fit" else evaluate(args, *prepared)
    except (OSError, KeyError, TypeError, ValueError, UnicodeError, RecursionError, OverflowError) as exc:
        # Keep invalid/oversized documents and filesystem paths out of diagnostics.
        print("quality challenger: invalid or unreadable input" if not isinstance(exc, ValueError)
              else "quality challenger: " + str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
