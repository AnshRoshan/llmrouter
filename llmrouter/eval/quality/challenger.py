"""Offline synthetic experiment: seal a shrinkage challenger, then test it once."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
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
GROUP_DELETION_REPORT = "llmrouter-quality-challenger-group-deletion-v1"
GROUP_RELIABILITY_REPORT = "llmrouter-quality-challenger-group-reliability-v1"
JOINT_SENSITIVITY_REPORT = "llmrouter-quality-challenger-joint-sensitivity-v1"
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


def single_group_deletion(rows, baseline):
    """Paired finite-cohort Brier differences after each possible one-group deletion."""
    groups = defaultdict(list)
    for row in rows:
        audit.require(type(row["outcome"]) is int and row["outcome"] in (0, 1)
                      and audit.unit(row.get("challenger_score")) and audit.unit(row.get(baseline)),
                      "group deletion requires paired valid scores and known binary judgments")
        y = row["outcome"]
        challenger, reference = Fraction(row["challenger_score"]), Fraction(row[baseline])
        groups[row["group_id"]].append((challenger - y) ** 2 - (reference - y) ** 2)
    audit.require(len(groups) >= 2, "group deletion requires at least two declared groups")

    # Aggregate once, then subtract the deleted group's contribution. Every
    # remaining case has equal row weight; every remaining group has equal
    # group weight and its own fixed per-case mean. Never refit the challenger.
    totals = [(len(values), sum(values)) for values in groups.values()]
    group_means = [total / count for count, total in totals]
    total = sum(value for _, value in totals)
    total_group_mean = sum(group_means)
    row_delta = [(total - value) / (len(rows) - count) for count, value in totals]
    group_delta = [(total_group_mean - value) / (len(groups) - 1) for value in group_means]

    def export(full, omitted):
        # Sign counts use exact binary64 ratios, before rounding report numbers.
        return {"full_cohort_delta": float(full),
                "one_group_omitted_lower": float(min(omitted)),
                "one_group_omitted_upper": float(max(omitted)),
                "negative_delta_omissions": sum(value < 0 for value in omitted),
                "zero_delta_omissions": sum(value == 0 for value in omitted),
                "positive_delta_omissions": sum(value > 0 for value in omitted)}

    return {"row_weighted": export(total / len(rows), row_delta),
            "group_balanced": export(total_group_mean / len(groups), group_delta)}


def group_deletion_sensitivity(rows, fitted):
    """Opt-in stress diagnostic, only on the complete frozen synthetic test cohort."""
    group_count = len({row["group_id"] for row in rows})
    known = sum(row["outcome"] is not None for row in rows)
    reasons = []
    if not fitted:
        reasons.append("no_fitted_challenger")
    if known != len(rows):
        reasons.append("incomplete_test_labels")
    if group_count < 2:
        reasons.append("too_few_declared_test_groups")
    return {"target": "frozen_declared_synthetic_test_cohort_only",
            "perturbation": "omit_exactly_one_declared_task_group",
            "delta": "challenger_minus_baseline_brier",
            "status": "abstained" if reasons else "computed",
            "reasons": reasons, "expected_rows": len(rows), "known_labels": known,
            "expected_groups": group_count,
            "comparisons": None if reasons else {
                name: single_group_deletion(rows, name + "_score")
                for name in ("prior", "deployed")}}


def single_group_deletion_with_missing(rows, baseline):
    """Attainable paired bounds on a fixed cohort after each one-group omission."""
    groups = defaultdict(list)
    for row in rows:
        y = row["outcome"]
        audit.require((y is None or (type(y) is int and y in (0, 1)))
                      and audit.unit(row.get("challenger_score")) and audit.unit(row.get(baseline)),
                      "joint sensitivity requires paired valid scores and binary or unknown judgments")
        challenger, reference = Fraction(row["challenger_score"]), Fraction(row[baseline])
        # The same hypothetical binary judgment is used for both forecasts.
        losses = [(challenger - outcome) ** 2 - (reference - outcome) ** 2
                  for outcome in ((0, 1) if y is None else (y,))]
        groups[row["group_id"]].append((min(losses), max(losses)))
    audit.require(len(groups) >= 2, "joint sensitivity requires at least two declared groups")

    totals = [(len(values), sum(lo for lo, _ in values), sum(hi for _, hi in values))
              for values in groups.values()]
    row_lo = sum(lo for _, lo, _ in totals)
    row_hi = sum(hi for _, _, hi in totals)
    means = [(lo / count, hi / count) for count, lo, hi in totals]
    group_lo = sum(lo for lo, _ in means)
    group_hi = sum(hi for _, hi in means)
    # Subtract the same endpoint contribution of the omitted group; every
    # retained declared case/group has a positive fixed weight. A wholly
    # unlabeled group remains in the denominator of every omission retaining it.
    row_omitted = [((row_lo - lo) / (len(rows) - count),
                    (row_hi - hi) / (len(rows) - count)) for count, lo, hi in totals]
    group_omitted = [((group_lo - lo) / (len(groups) - 1),
                      (group_hi - hi) / (len(groups) - 1)) for lo, hi in means]

    def export(full_lo, full_hi, omitted):
        negative = sum(hi < 0 for _, hi in omitted)
        zero = sum(lo == hi == 0 for lo, hi in omitted)
        positive = sum(lo > 0 for lo, _ in omitted)
        return {
            "full_cohort_lower": float(full_lo), "full_cohort_upper": float(full_hi),
            "one_group_omitted_lower": float(min(lo for lo, _ in omitted)),
            "one_group_omitted_upper": float(max(hi for _, hi in omitted)),
            "guaranteed_negative_delta_omissions": negative,
            "guaranteed_zero_delta_omissions": zero,
            "guaranteed_positive_delta_omissions": positive,
            "sign_unresolved_omissions": len(omitted) - negative - zero - positive,
        }

    return {"row_weighted": export(row_lo / len(rows), row_hi / len(rows), row_omitted),
            "group_balanced": export(group_lo / len(groups), group_hi / len(groups), group_omitted)}


def joint_group_missing_sensitivity(rows, fitted):
    """Opt-in finite-cohort diagnostic; no refitting or observed-label imputation."""
    group_count = len({row["group_id"] for row in rows})
    known = sum(row["outcome"] is not None for row in rows)
    reasons = []
    if not fitted:
        reasons.append("no_fitted_challenger")
    if group_count < 2:
        reasons.append("too_few_declared_test_groups")
    return {"target": "frozen_declared_synthetic_test_cohort_only",
            "perturbation": "omit_exactly_one_declared_task_group",
            "missing_outcomes": "all_binary_completions_of_retained_declared_cases",
            "delta": "challenger_minus_baseline_brier",
            "status": "abstained" if reasons else "computed", "reasons": reasons,
            "expected_rows": len(rows), "known_labels": known,
            "missing_labels": len(rows) - known, "expected_groups": group_count,
            "comparisons": None if reasons else {
                name: single_group_deletion_with_missing(rows, name + "_score")
                for name in ("prior", "deployed")}}


def group_weighted_reliability(rows, fitted):
    """Descriptive fixed bins with equal total weight per group with known labels."""
    known = [row for row in rows if row["outcome"] is not None]
    audit.require(all(type(row["outcome"]) is int and row["outcome"] in (0, 1)
                      for row in known), "group reliability requires known binary judgments")
    counts = Counter(row["group_id"] for row in known)
    expected_groups = {row["group_id"] for row in rows}
    partial_groups = {row["group_id"] for row in rows if row["outcome"] is None}

    def forecast(key):
        audit.require(all(audit.unit(row.get(key)) for row in rows),
                      "group reliability requires paired valid forecasts")
        bins = [[] for _ in audit.EDGES[1:]]
        # Set weights globally BEFORE binning. Groups can straddle bins;
        # they must not acquire a full equal-group weight inside each bin.
        for row in known:
            weight = Fraction(1, len(counts) * counts[row["group_id"]])
            bins[bisect_right(audit.EDGES[1:-1], row[key])].append((row, weight))
        reliability, gap = [], Fraction(0)
        for i, bucket in enumerate(bins):
            mass = sum((w for _, w in bucket), Fraction(0))
            predicted = sum((w * Fraction(r[key]) for r, w in bucket), Fraction(0))
            observed = sum((w * r["outcome"] for r, w in bucket), Fraction(0))
            # mass * |weighted mean prediction - weighted event fraction|;
            # empty bins add zero to the known-label aggregate.
            gap += abs(predicted - observed)
            reliability.append({
                "lower": audit.EDGES[i], "upper": audit.EDGES[i + 1],
                "upper_inclusive": i == len(bins) - 1,
                "rows": len(bucket), "groups": len({r["group_id"] for r, _ in bucket}),
                "mass": float(mass) if known else None,
                "weighted_mean_score": float(predicted / mass) if mass else None,
                "weighted_observed_success_fraction": float(observed / mass) if mass else None,
            })
        return {"reliability_bins": reliability,
                "group_weighted_bin_gap": float(gap) if known else None}

    names = ("prior", "deployed", "challenger") if fitted else ("prior", "deployed")
    return {"target": "known_binary_labels_of_frozen_declared_synthetic_test_cohort_only",
            "weighting": "equal_labeled_group_mass_then_equal_known_row_mass_within_group",
            "missing_outcomes": "excluded_from_weights_and_bins_not_imputed",
            "expected_rows": len(rows), "known_labels": len(known),
            "missing_labels": len(rows) - len(known),
            "expected_groups": len(expected_groups), "labeled_groups": len(counts),
            "fully_labeled_groups": len(expected_groups - partial_groups),
            "forecasts": {name: forecast(name + "_score") for name in names}}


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
    if getattr(args, "group_deletion_sensitivity", False):
        output["schema"] = GROUP_DELETION_REPORT
        output["group_deletion_sensitivity"] = group_deletion_sensitivity(rows, seal["status"] == "fitted")
    if getattr(args, "group_weighted_reliability", False):
        output["schema"] = GROUP_RELIABILITY_REPORT
        output["group_weighted_reliability"] = group_weighted_reliability(rows, seal["status"] == "fitted")
    if getattr(args, "joint_group_missing_sensitivity", False):
        output["schema"] = JOINT_SENSITIVITY_REPORT
        output["joint_group_missing_sensitivity"] = joint_group_missing_sensitivity(rows, seal["status"] == "fitted")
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
            command.add_argument("--group-deletion-sensitivity", action="store_true",
                                 help="stress fixed paired Brier differences by omitting each one declared test group")
            command.add_argument("--group-weighted-reliability", action="store_true",
                                 help="also report fixed reliability bins weighted equally by labeled task group")
            command.add_argument("--joint-group-missing-sensitivity", action="store_true",
                                 help="also bound fixed paired Brier differences over one-group omissions and unknown binary judgments")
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
