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

## Do repeated task rows dominate the reliability curve?

The existing reliability bins pool labeled rows equally, while the
challenger's fit and group-balanced Brier give each declared task group
equal total weight. To also see reliability at the latter weighting, append
`--group-weighted-reliability` to the same frozen **evaluate** command:

```sh
python -IB challenger.py evaluate "$p-checkpoint.synthetic.json" \
  "$p-cal-manifest.synthetic.json" "$p-cal-labels.synthetic.json" \
  "$p-test-manifest.synthetic.json" "$seal" "$p-test-labels.synthetic.json" \
  --group-weighted-reliability
```

This adds a separately versioned
`llmrouter-quality-challenger-group-reliability-v1` report view. The default
and group-deletion-only reports stay unchanged. Both flags may be combined
(the group-reliability report then contains both diagnostic sections, with
all original metrics and the same seal).

For the **known-label subset only**, let `G` be the number of distinct
declared groups with at least one known label and `n_g` the number of known
labels in group `g`. Give each known row weight `1/(G*n_g)` *before*
partitioning the forecasts into the original fixed bins. Each labeled group
has the same total mass even if its rows straddle multiple bins. Do not
give each group a separate full weight inside every bin.

For each available prior, deployed and (if fitted) challenger forecast,
`group_weighted_reliability.forecasts` reports the fixed bin limits,
row and distinct-group counts, bin mass, weighted mean prediction and
weighted observed success fraction. The `group_weighted_bin_gap` is
the sum of the bin masses times their absolute prediction/observation
gaps. The weighting and aggregation use exact ratios of the binary64
scores, rounded to binary64 only for the JSON report. Empty bins have
zero mass when any labels are known, and null means/fractions. With no
known labels, all masses, means, fractions and the aggregate gap are null;
there is no invented reliability estimate. An unfitted challenger has
no curve. The report retains expected/labeled row and group support and
counts of fully labeled groups; missing labels are not imputed and a
wholly unlabeled group is outside this **labeled-only** weighting.
The existing full-cohort missing-outcome bounds remain the separate
diagnostic for missing judgments.

In the independent synthetic repeated-group regression, the original eight
test forecasts and invented binary judgments are unchanged, but four source
task groups are declared before fit: the three low-score failures belong to
one repeated task group, the three high-score successes to another, and
the two remaining judgments belong to separate singleton groups. The
same sealed 5/8 challenger has row-weighted Brier .1875 and row-weighted
bin gap 0. Under equal labeled-task weighting, Brier is .3125 (prior .25),
and both bins have mass .5 and observed success fraction .5, but predicted
means .25 and .75. The corresponding group-weighted bin gap is **.25**.
This illustrates why a favorable row-weighted reliability curve can be
misleading when repeated turns dominate it. It does not change any binary
judgments, forecasts, decisions, training or evaluation selections.
Reproduce the repeated-group and cross-bin controls from the repository root:

```sh
python -ISB -m unittest discover -s llmrouter/tests -p test_quality_challenger_group_reliability.py
```

Both reliability views are descriptive grouped-bin diagnostics, not a
statistical confidence interval, proof of calibration, generalization or
answer quality, a recommended quality floor, or grounds for automatic
promotion or exclusion of test rows. The task-group declarations remain
caller-attested and unauthenticated, and label coverage and dataset shift
remain limitations.

## Can missing judgments and a single task group jointly reverse the ordering?

The complete-label deletion diagnostic above deliberately abstains when any
test judgment is unknown. The full-cohort missing-outcome bounds, in turn,
retain every declared group. To explore both perturbations **together** on
the same frozen synthetic test cohort, optionally append
`--joint-group-missing-sensitivity` to the evaluate command above (no fit
or seal change).

The separately versioned
`llmrouter-quality-challenger-joint-sensitivity-v1` report includes
`joint_group_missing_sensitivity`. Defaults and existing optional report
schemas are unchanged when this flag is absent. It can be combined with
either existing diagnostic flag; the joint schema then carries all requested
diagnostic sections and the unchanged underlying report.

For each challenger-minus-prior and challenger-minus-deployed comparison,
every known judgment contributes its paired Brier difference. For an unknown
judgment, its attainable lower and upper differences are the min and max
over the same binary outcome supplied to both forecasts. Retain all declared
rows and groups except **exactly one whole group**; for every possible group
omission combine the retained lower endpoints and retained upper endpoints.
Use row weighting (each retained row equal) or group balancing (equal mass
per retained declared group, equal mass per declared row therein). A wholly
unlabeled group is included in every omission retaining it. No unknown
judgment is imputed or deemed observed.

Each weighting reports the full-cohort lower/upper bounds, union extrema
across the one-group omissions, and counts of omissions for which the
difference is guaranteed strictly negative, identically zero, guaranteed
strictly positive, or has unresolved sign. For example, a bound of
[-.1, 0] has unresolved sign under this strict classification. Counts use
exact binary64-ratio arithmetic before report rounding. The union endpoints
are attainable under the specified unconstrained binary completions; the
interval between them need not be filled by every possible difference.
No group IDs or selected omissions are reported.

For a small invented illustration (not a fitted result), suppose three
one-row groups all have prior .5 and challenger .25. Two known outcomes
are 0, each with delta -.1875; the third outcome is unknown, with possible
delta -.1875 or +.3125. The full-cohort bound is [-.1875, -.0208333333], but
after omitting either known group, the upper bound is +.0625; the union
of omission bounds spans [-.1875, +.0625]. Even favorable full-cohort bounds
need not survive omitting a group. The original row/group metrics and
full-cohort bounds are retained, and no case is removed from the primary
report.

With fully known labels, each retained-cohort interval collapses to the
existing complete-label deletion delta (same extrema and sign counts). No
fitted challenger or fewer than two declared groups yields explicit
abstention. Invalid or mismatched inputs retain existing validation and
give no report. All-labels-unknown is not support: the diagnostic only
describes possible differences on declared cases.

These finite-cohort stress bounds are not confidence intervals, causal or
population comparisons, evidence of calibration or quality, or an estimate
of performance on future traffic. Related outcomes may be constrained in
reality; unconstrained binary completions can be conservative. No fit,
forecast, runtime, checkpoint, test selection or promotion is changed;
external judgments remain refused by this synthetic experiment. Reproduce
the synthetic controls from the repository root:

```sh
python -ISB -m unittest discover -s llmrouter/tests -p test_quality_challenger_joint_sensitivity.py
```
