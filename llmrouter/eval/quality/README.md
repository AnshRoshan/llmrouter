# Audit the deployed quality score (offline)

LLM Router's learned quality heads are trained with a logistic loss, but the
existing deployed v1/v2 quality score is a prior plus a shrinkage-weighted raw
head, clamped to the unit interval. Consequently the trainer's thresholded
sigmoid accuracy does not demonstrate that the deployed score is a calibrated
probability. A head's stored sample count is not a count of independent groups
or a proof of how much held-out data exists.

This source-checkout diagnostic calls the **existing portable-v2**
`QualityModel.quality` implementation, with exactly the same supplied prior as
in the prior-only comparison. It measures how the heuristic scores behave
when interpreted *as candidate forecasts* against separately supplied absolute
binary outcomes. It does not fit weights, sigmoid-transform the deployed score,
calibrate a map, select a route, infer a quality floor, or promote a checkpoint.
No provider, model key, network, installation, prompt, or response is needed.

From the repository root, Python 3.10+:

```sh
python -B llmrouter/eval/quality/audit.py \
  llmrouter/eval/quality/example.manifest.synthetic.json \
  llmrouter/eval/quality/example.checkpoint.synthetic.json \
  llmrouter/eval/quality/example.matched-labels.synthetic.json
python -B llmrouter/eval/quality/audit.py \
  llmrouter/eval/quality/example.shifted-manifest.synthetic.json \
  llmrouter/eval/quality/example.checkpoint.synthetic.json \
  llmrouter/eval/quality/example.shifted-labels.synthetic.json
```

Both examples are invented, with separate held-out dataset and group IDs. The
same frozen head has bias `-0.5`, code one-hot weight `1`, and 20 samples with
shrinkage `k=20`. The explicit chat/code prior is `0.5`. The real deployed
scorer, therefore, gives `0.25` on chat and `0.75` on code, rather than the
trainer's sigmoid values near `0.378` and `0.622`. Each stratum has four
distinct fixture group IDs. In the matched dataset the positive frequencies
are 1/4 and 3/4; in the deliberately adverse shifted fixture these rates reverse.

| Invented held-out outcomes | Prior Brier | Deployed Brier | Prior log loss | Deployed log loss | Deployed bin gap |
| --- | ---: | ---: | ---: | ---: | ---: |
| Matched | .25 | .1875 | .693147 | .562335 | 0 |
| Adverse | .25 | .4375 | .693147 | 1.111641 | .5 |

The prior has no pooled bin gap in either example, but its predictions for each
workload are the same despite different success frequencies. Inspect per-model,
per-workload slices and proper scores, not just one pooled calibration number.
Neither fixture is actual answer-quality evidence or a proof of generalization.

To predeclare a *separate* calibration and frozen test cohort, see the
[offline synthetic challenger experiment](CHALLENGER.md). It leaves this audit
and the deployed scorer unchanged.

## Inputs and binding

All three inputs are strict JSON objects, at most 1 MiB each. Use opaque IDs
(ASCII letters, digits, `.`, `_`, `:`, `-`, maximum 128 characters); never
put user/tenant IDs, prompts, tool payloads, response text, keys, or credentials
in these inputs. Exact model IDs can additionally use slash-separated
nonempty alphanumeric-start segments with dot, underscore and hyphen, and an
optional final colon tag (e.g. `example/cloud-large`, `ollama/llama3:8b`);
URLs, userinfo/credential syntax, absolute paths, and traversal segments are
not model IDs. This syntax cannot establish that an ID does not encode a
secret. The tool does not authenticate data, disjointness, feature
extraction, evaluator provenance, or label independence. It detects structural
conflicts and reports the caller-attested evidence boundaries.

1. **Manifest** (`llmrouter-quality-audit-manifest-v1`):
   - `dataset_id`, `evidence` (`synthetic` or `external`), `priors_id`
     (the versioned source of the supplied configuration), and
     `checkpoint_sha256` (lowercase SHA-256 of the exact portable checkpoint bytes,
     including whitespace and line endings).
   - `feature_names`: the ordered portable-v2 feature names as in the checkpoint
     and engine. Only portable-v2 is accepted because v1 feature encoding can
     differ across runtimes. Do not retag old checkpoints or feature vectors.
   - `training_group_ids`: a nonempty globally unique list (up to 4,096) that
     the checkpoint publisher attests were the groups involved in training,
     validation, calibration or selection of this checkpoint. **Before** inspecting
     held-out labels or results, freeze the checkpoint, the priors and the
     expected evaluation cases. No training group may occur in any evaluation
     case, even a case for another model. Use the same group ID for repeated
     examples, related turns or paired observations from one source task;
     never assign new groups merely to make a split look disjoint. A declared
     disjoint set is not an independently verified training record. The training
     CLI and group-disjoint trainer work ([#107](https://github.com/AnshRoshan/llmrouter/issues/107))
     remain unchanged.
   - `priors`: explicit unique records `{"model_id":"m","workload":"chat","score":0.5}`.
     Scores must be finite 0–1; unsupported models/workloads (negative sentinels)
     do not belong in the declared eligible cases. No implicit bundled prior or
     invented rating is substituted for a missing configuration. The tool builds
     price cards only to evaluate the exact prior and score function, not prices.
   - `cases`: up to 2,048 predeclared evaluation records, each with unique
     `case_id`, `group_id`, `model_id`, `workload` and `features` (the **17 real
     numeric features** from the already computed portable-v2 encoder,
     each bounded 0–1; the workload one-hot must agree). Features are structured
     values, not a privacy guarantee. Derive them locally from authorized data,
     never export raw messages, and do not assume that this diagnostic can verify
     their original request or the original router's eligibility.
2. **Checkpoint**: the frozen `llmrouter-quality-v2` JSON checkpoint, with exact
   `format`, `feature_names`, `shrinkage_k`, and `heads` as emitted by the
   existing trainer (at most 256 heads here). The manifest hash must match its
   content and the portable loader validates weights and samples. The example
   checkpoint and manifest line endings are pinned so its hash also matches on Windows.
3. **Independent labels** (`llmrouter-quality-audit-labels-v1`): same `dataset_id`
   and `evidence`, `manifest_sha256` (SHA-256 of its exact manifest bytes,
   including whitespace and line endings), versioned `evaluator` and `rubric`
   opaque identifiers,
   `label_kind: "absolute_binary"`, and `labels`, at most one per case. Each
   row contains the same `case_id`, `group_id`, `model_id`, `workload`, and an
   `outcome`: integer 0 or 1 for the independently assessed event, or `null`
   when unknown. A missing row is unknown as well. Duplicate or contradictory
   IDs, wrong bindings, fractional outcomes, pairwise preferences/ties and
   non-binary judgments are rejected. Never infer a label from an HTTP success,
   router pick, prior, raw training feedback, or a whole-task verdict copied
   indiscriminately to the individual model calls. The binary rubric must judge
   the same event for every case being compared. Keep external adjudication
   independent of the quality scores; do not tune on this held-out dataset.
   The independent labels producer must bind the exact frozen manifest it judged;
   changing features, priors, case IDs, or even manifest serialization invalidates
   the binding. Do not merely rewrite the digest to reuse unverified labels.
   The hash detects mismatching bytes, not whether the adjudication is genuine.

`evidence: synthetic` means all observations are invented; `external` means
values were collected elsewhere (the tool does not authenticate them). The
report preserves dataset/provenance identifiers and exact input hashes but never
returns the input feature vectors or arbitrary fields.

## Reading the diagnostics

Each pooled and model/workload summary shows all expected rows/groups, known
label rows/groups, absent and explicit unknown labels, fully labeled groups,
the largest labeled group, head presence and no-head/zero-sample prior fallback. Both prior and deployed scores
are evaluated against the **same** known-label subset. Missing labels are not
failures or free successes; metrics are null if the subset is empty, and partial
coverage does not become complete by discarding missing rows. Group counts and
the maximum group size make concentration visible; they are not a sample-size
certificate or an independence guarantee.

For each score, the row-weighted metrics are mean squared error (`brier`),
mean binary negative log likelihood (`log_loss`), and descriptive reliability
bins with five fixed intervals (`[0,.2)`, `[.2,.4)`, `[.4,.6)`, `[.6,.8)`,
`[.8,1]`). The `row_weighted_bin_gap` is the labeled-row weighted absolute
bin gap, and empty bins are null. Exact certainty that disagrees with a binary
outcome has mathematically infinite log loss: we count `wrong_certainty_rows`
and emit null aggregate log loss, rather than silently clipping probabilities.
The other diagnostics remain available. To expose repeated-group imbalance,
`group_balanced_brier` and `group_balanced_log_loss` first average losses
within each labeled group, then weight those groups equally. A partial group
contributes only its observed rows; check fully labeled group coverage first. A
group can occur in multiple model/workload slices, so do not add slice group
counts to estimate pooled support.

Brier and log loss are proper scoring rules for **probability forecasts**;
applying them to the existing bounded heuristic score here explicitly tests its
compatibility with that interpretation. No score returned by this audit is a
new calibrated probability, confidence interval, statistical guarantee or
recommended quality floor. Sparse groups, correlated rows, selected-route
bias, missing judgments or dataset shift make any conclusion especially
limited. There is no automatic winner, significance test, or model promotion.
Exit 0 means the inputs were valid, even if evidence is partial or a score is
undefined; exit 2 means invalid input and no report. Model selection,
checkpoint formats, training and all existing routing contracts are unchanged.

## Can missing judgments reverse the measured difference?

The default audit describes the two forecasts on the same labeled subset.
Even high apparent coverage is not proof that the missing outcomes resemble
the observed ones. To additionally bound the effect of the missing judgments
*on the exact frozen declared cases*, opt in:

```sh
python -ISB llmrouter/eval/quality/audit.py \
  llmrouter/eval/quality/example.manifest.synthetic.json \
  llmrouter/eval/quality/example.checkpoint.synthetic.json \
  llmrouter/eval/quality/example.partial-labels.synthetic.json \
  --missing-outcome-sensitivity
```

This uses the same invented eight-case manifest and checkpoint as the first
example, but the synthetic adjudicator supplies only four known binary
judgments, one explicit unknown and three absent judgments. The known
judgments are all favorable to the deployed heuristic. The distinct opt-in
report schema `llmrouter-quality-audit-sensitivity-v1` retains the audit's
existing coverage, metrics, provenance and predicted scores and adds
`brier_delta_sensitivity` to the overall and model/workload summaries. The
default report schema and output remain unchanged.

| Invented outcome coverage | Labeled-only Brier delta | Expected-cohort delta interval |
| --- | ---: | ---: |
| Complete matched fixture | −.0625 | [−.0625, −.0625] |
| Partial fixture (4/8) | −.1875 | [−.1875, +.0625] |
| Complete adverse fixture | +.1875 | [+.1875, +.1875] |

Delta is **deployed minus prior**, so negative values indicate lower Brier
loss on those declared cases. In the partial example the deployed score
looks better on the observed rows, but it could be worse on the full cohort.
No missing outcome is imputed or reported as an observation.

For each observed binary outcome `y`, the paired loss difference is
`(deployed − y)² − (prior − y)²`. Both forecasts must face the *same*
judgment. For an unknown outcome, the minimum and maximum of that expression
for `y = 0` and `y = 1` are its attainable paired bounds. Averaging all lower
and all upper endpoints gives the sharp interval over every binary
completion. The arithmetic uses exact ratios of the supplied binary64 scores;
reported JSON endpoints are rounded to binary64.

- `row_weighted`: the interval uses equal weight for every declared case,
  including unknowns.
- `group_balanced`: every declared group has equal weight, then every
  declared row within it has equal weight. A wholly unlabeled group is still
  part of the full-cohort bound. The descriptive `labeled_only_delta` for
  each weighting uses the labeled subset's own denominators instead; it is
  null with no known judgments.
- `paired_score_rows` and `paired_score_groups`: all these cases must have
  a valid prior and deployed score under the existing strict manifest and
  checkpoint validation. Missing priors, unsupported or invalid predictions
  fail with no report, rather than receiving an artificial bound. A valid
  prior fallback (no head or zero support) is a scored pair with equal
  forecasts. With equal scores throughout, bounds are zero even with no
  known judgments: that says nothing about actual quality.
- Complete labeling collapses the interval to the labeled-only delta. With
  partial coverage it gives the extrema over all assignments of binary
  judgments to the unknown rows, without a missing-at-random assumption.
  Constraints between unknown judgments are not modeled; if assignments
  are dependent, the interval may be conservative.

Only Brier differences are bounded. Log loss may be infinite at incorrect
exact certainty, and the difference of two infinite losses is undefined.
The existing observed log-loss diagnostics remain unchanged; no log-loss
sensitivity bound is inferred or epsilon-clipped.

These are **finite-cohort sensitivity bounds**, not confidence intervals,
generalization bounds, a causal comparison of route policies, or evidence
of calibrated probabilities. They cannot correct selected-route bias, missing
cases or model/workload strata outside the manifest, forged evaluator
provenance, or unrepresentative held-out groups. No checkpoint fitting,
recommendation, promotion, or runtime change occurs. The existing strict
manifest hash and training/evaluation group separation checks still apply.

Methodological background: [Gneiting and Raftery on proper scoring rules](https://stat.uw.edu/research/tech-reports/strictly-proper-scoring-rules-prediction-and-estimation),
[Guo et al. on calibration](https://proceedings.mlr.press/v70/guo17a.html),
[Dimitriadis et al. on the instability of reliability binning](https://pmc.ncbi.nlm.nih.gov/articles/PMC7923594/),
[Ovadia et al. on uncertainty under distribution shift](https://proceedings.neurips.cc/paper/2019/hash/8558cb408c1d76621371888657d2eb1d-Abstract.html),
and [group-disjoint validation](https://scikit-learn.org/stable/modules/cross_validation.html#cross-validation-iterators-for-grouped-data).
This is a first read-only diagnostic within the larger
[calibration/uncertainty workstream #124](https://github.com/AnshRoshan/llmrouter/issues/124),
not its completion. A versioned calibration fit and evaluation need separate
training/calibration/test group partitions with appropriate support before
making any runtime changes.

```sh
python -B -m unittest discover -s llmrouter/tests -p 'test_quality_audit.py' -v
```
