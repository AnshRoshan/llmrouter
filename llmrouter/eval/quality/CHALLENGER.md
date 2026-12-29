# Can a little less trust in the learned score help?

This **synthetic-only**, offline experiment tests a single question: for one
model/workload, would shrinking its deployed score partway back to the prior
reduce squared error on a separate, frozen set of invented judgments? It
compares three forecasts of the *same* binary event: the declared prior, the
unchanged deployed score, and the sealed challenger. It does not change the
router or its decisions, publish a checkpoint, or establish answer quality.

## Reproduce the invented example

From the repository root with Python 3.10+ (POSIX shell), run the first command
**before opening any test labels**. Fit takes a test *manifest* to predeclare
the cases, but takes no test labels. Both commands read local files only:

```sh
cd llmrouter/eval/quality
p=example.challenger
seal=$(mktemp)
python -IB challenger.py fit "$p-checkpoint.synthetic.json" \
  "$p-cal-manifest.synthetic.json" "$p-cal-labels.synthetic.json" \
  "$p-test-manifest.synthetic.json" > "$seal"

python -IB challenger.py evaluate "$p-checkpoint.synthetic.json" \
  "$p-cal-manifest.synthetic.json" "$p-cal-labels.synthetic.json" \
  "$p-test-manifest.synthetic.json" "$seal" "$p-test-labels.synthetic.json"
```

Calibration and test each contain eight separate invented groups. The prior
is .5. The existing portable-v2 scorer predicts about .1 and .9; in both sets
the example success rates are 1/4 and 3/4 respectively. Fit selects 5/8 of the
distance from prior to deployed score. On the frozen test set the challenger
predicts .25 and .75. Brier (lower is better) is **.25 prior, .21 deployed,
.1875 challenger**. This only shows that the mechanics work. If the invented
test rates reverse, Brier is **.25, .61, .4375**; the prior wins. If the test
outcomes are perfectly separated, the unchanged deployed score wins **.01
vs .0625**. These two counterexamples and incomplete judgments are exercised
through the real CLI in `llmrouter/tests/test_quality_challenger.py`.

## What is fixed before testing

* Use the [existing audit contracts](README.md#inputs-and-binding) for one
  frozen portable-v2 checkpoint, matching priors, two distinct dataset IDs and
  evaluator/rubric versions. Both manifests must declare the same training
  group set; no training group can appear in calibration or test, and the
  latter two cannot share case or group IDs. Give related invented examples the same
  opaque source-task group ID, including turns of a single conversation.
* Grid, objective, tie break and support checks are fixed by the method
  version. For each of nine values `a=0,1/8,...,1`, use the convex combination
  `(1-a)*prior + a*deployed`, rounded once to binary64. Evaluate mean Brier
  within each calibration group and then average groups equally; compare these
  losses without rounding. On a tie keep the largest `a` (closest to unchanged
  deployment). The comparison uses the actual deployed score, not a sigmoid
  reconstructed from the trainer's weights.
* Require a nonzero-support head, two distinct deployed scores, known binary
  outcomes for every calibration case, at least eight calibration groups, and
  at least two distinct groups supporting each class (a group may support both).
  These are engineering abstention rules, not statistical power guarantees.
  Insufficient support yields a seal without a candidate; evaluating that seal
  still reports the prior/deployed baselines. Invalid inputs are refused.
* Fit emits an experiment record, **not a runtime artifact**. It binds exact
  checkpoint, calibration labels, and both manifest bytes. Evaluation reconstructs
  that record using only those inputs and checks it before reading the test
  labels. The report binds the seal and test-label bytes. Digests detect changed
  inputs; they do not authenticate groups/judges or prevent people from peeking
  or re-running against known test labels. Decide the rubric and retain the
  record before adjudicating; use fresh groups for future tuning.
* On test, missing and explicit null judgments stay unknown. Brier, log loss,
  fixed reliability bins and group-balanced metrics use the known-label subset.
  Paired challenger-minus-prior and challenger-minus-deployed Brier bounds also
  cover **all declared test cases** using the [existing sensitivity method](README.md#can-missing-judgments-reverse-the-measured-difference).
  A bound spanning zero leaves the ordering unresolved on that cohort. These
  are not population confidence intervals. A smaller Brier need not mean better
  calibration, routing, or quality; a calibration curve is a separate diagnostic.
* No prompts, costs, live grading, provider calls, tuning on test labels,
  confidence estimates for new traffic, automatic promotion, or public package
  changes. External evidence is refused in this version. A real quality claim
  would require independently collected, representative, authorized judgments
  with a stable rubric and a genuinely untouched external cohort.

## Can a favorable result depend on just one task group?

Even the fully labeled, eight-group invented test example above is fragile.
After the same fit and seal, optionally append a flag to the **evaluate**
command (same checkpoint, manifests, seal and labels):

```sh
python -IB challenger.py evaluate "$p-checkpoint.synthetic.json" \
  "$p-cal-manifest.synthetic.json" "$p-cal-labels.synthetic.json" \
  "$p-test-manifest.synthetic.json" "$seal" "$p-test-labels.synthetic.json" \
  --group-deletion-sensitivity
```

The separately versioned `llmrouter-quality-challenger-group-deletion-v1`
report retains every original metric and missing-outcome bound, and adds
`group_deletion_sensitivity`. For each of the two comparisons
(challenger minus prior and challenger minus deployed Brier), it reports:

* `full_cohort_delta` on all declared test cases.
* `one_group_omitted_lower` and `one_group_omitted_upper`, the minimum and
  maximum deltas after omitting **exactly one** declared task group at a time.
  The row-weighted variant averages all remaining rows equally. The
  group-balanced variant first averages rows separately inside each remaining
  group, then weights those groups equally.
* Counts of group omissions yielding negative, zero and positive deltas.
  Lower Brier is better on those retained invented cases. The arithmetic
  and sign counts use exact ratios of the existing binary64 forecasts; the
  JSON numerical deltas are rounded to binary64. No group IDs are output.

Here the full challenger-minus-deployed delta is **−.0225**. Omitting either
of two distinct single-case task groups reverses its sign; the retained
seven-group delta is **+.0096428571**. The other six omissions give
**−.0332142857**. All eight original judgments remain in the primary report.
This is a deterministic stress diagnostic, even though missing-judgment
bounds collapse to a point when all judgments are known.

The additional report explicitly abstains if there is no fitted challenger,
if any declared test label is absent or unknown, or if fewer than two task
groups were declared. Incomplete judgments remain subject to the original
missing-outcome sensitivity analysis. Neither the original fit nor its
seal changes; the test predictions are never refitted, tuned, or selectively
discarded. The omission range is not a confidence interval, an estimate of
generalization, a license to exclude inconvenient outcomes, or evidence that
task groups are independent. It describes sensitivity to this one specific
perturbation of the fixed synthetic cohort. It cannot authorize promotion,
calibrated probability, or an automatic routing quality floor.
