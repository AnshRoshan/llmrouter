# llmrouter eval suite v0 — the engine's contract with itself

Two suites, both deterministic, offline, free to run in CI, and parity-checked
across the Python and TypeScript engines:

| Suite | Cases | Engine | Baseline |
|---|---|---|---|
| `cases.jsonl` | 37 | bundled priors, default config | `baseline.json` |
| `cases-learned.jsonl` | 12 | priors + `quality-checkpoint.json` | `baseline-learned.json` |

```bash
cd llmrouter
python -m llmrouter eval --data eval/v0/cases.jsonl --ci \
    --baseline eval/v0/baseline.json
python -m llmrouter eval --data eval/v0/cases-learned.jsonl \
    --quality-model eval/v0/quality-checkpoint.json --ci \
    --baseline eval/v0/baseline-learned.json
```

## What this suite IS, and is honest about NOT being

**This is an engine-contract suite, not a quality benchmark.** Every label
asserts a behavior the engine's documentation and design promise: which
workload class a request resolves to, which quality tier a pick lands in, that
pinned sessions stay sticky, that surface perturbations do not flip picks, and
that hard constraints outrank learned preferences. It says **nothing** about
which model *actually produces better answers* — the bundled quality priors are
placeholders, and no model was called to produce any number here. Measuring
real answer quality needs labeled outcomes from live traffic (an LLM-as-judge
over your own prompts, or task-verifiable prompts); that is the documented next
step, and the feedback JSONL format it would produce already feeds `llmrouter
train` — traces written by `llmrouter serve --trace` are directly trainable.

What it does guarantee: if a change to the code alters routing behavior —
picks, tiers, inference, stickiness, robustness, or the learned-blend math —
the drift gate fails with a named diff instead of letting the change ship
silently. Intentional changes re-baseline with `--write-baseline`, and the diff
is visible in the PR that accepts them.

## Label provenance

Every label was set by running the case and cross-checking the pick against the
documented semantics (README: quality-first default, `calibrate` as the
operating-point tool; `signals.py`: the inference ladder; `learning.py`: the
shrinkage blend). Three behaviors worth stating plainly:

1. **The default operating point is quality-first.** Per-request cost is tiny
   next to the prior quality gap, so the strong tier wins everywhere unless a
   constraint, a trained checkpoint, or session stickiness says otherwise.
   Cases in section C pin that contract rather than pretend the default
   optimizes cost.
2. **Cheap tiers win through three mechanisms, all under test**: hard
   constraints (`allowed_models`), a trained checkpoint (learned suite), and
   session stickiness (`seq-pin`: a forced cheap pin *survives the constraint
   being lifted*, because affinity plus zero switch cost beat the quality gap).
3. **The learned checkpoint generalizes further than its data.** 12
   same-workload samples produce a bias-dominated head, so the learned delta
   shifts picks across ALL workload classes, not just the trained one (only
   vision survives — haiku lacks vision support, and the candidate filter
   outranks the learned head). This is documented v0 behavior, asserted as
   observed, with the honest caveat: feed workload-diverse feedback in
   production.

## Case-file fields

Per line (all optional, one JSON object; `#` lines are comments):

| Field | Asserts |
|---|---|
| `text` / `messages` | the request (`messages` content passes through uncoerced — image/tool_result blocks work) |
| `system` | a system message AND fingerprint isolation: the resolver memoizes per system-text+tools hash, so every inference-sensitive case carries a unique `system` |
| `workload` | declared class; omit it and the resolver infers (`--workload auto`, the default) |
| `session_id` | joins a multi-line session sequence |
| `expected_workload` | resolved workload class (tests the classifier ladder) |
| `expected_model` | exact pick |
| `expected_backend` | the backend of the pick |
| `expected_candidate_pairs` | the exact set of eligible pairs, `[{"model_id": ..., "backend_id": ...}]`, in any order |
| `expected_tier` | `strong` / `mid` / `weak` — the quality-PRIOR rank (stable against price-card edits; tiers group cards sharing the top prior for the workload) |
| `expect_reused_session` | session was already pinned (turn 2+) |
| `expect_switch` | the decision did (or did not, with `false`) switch models |
| `pair_id` + `perturbed` | a robustness pair: both members must pick identically |
| `constraints` | `allowed_models`, `allowed_pairs`, `require_tools` — hard constraints under test |

`allowed_pairs` has the shape of `expected_candidate_pairs`. An empty list allows
no route, so the case is `unroutable`; a pair that the fleet does not have is an
error. Wrong backends and candidate sets are listed in `pair_violations`, which is
in the report only when a case makes such an assertion. The bundled fleet is
still the default. Use `--fleet-config FILE` to evaluate a validated local
fleet (v1 or v2) instead, without invoking providers or a gateway.

## Evaluate an explicit fleet

From the repository root, with Python installed or the Node package built:

```sh
python -m llmrouter eval --fleet-config docs/fleet-config.v2.example.json --data llmrouter/eval/v0/cases-fleet-v2.jsonl --ci --json --fail-on-misroute
node npm/llmrouter/dist/cli.js eval --fleet-config docs/fleet-config.v2.example.json --data llmrouter/eval/v0/cases-fleet-v2.jsonl --ci --json --fail-on-misroute
```

The [fictional fleet](../../../docs/fleet-config.v2.example.json) and test cases
assert exact candidate sets and selected deployments, including a deployment
without a tariff override:

| Case | Estimated ordinary input tokens | Selected backend | Modeled USD |
|---|---:|---|---:|
| Short independent prompt | 100 | cloud-region-a | 0.002 |
| Long independent prompt | 1,000 | cloud-region-b | 0.006 |
| Explicit local pair | 100 | local-region-a | 0.00011 |
| Longer same-session follow-up | 1,000 | cloud-region-a | 0.011 |

These systemless prompts have no reusable prefix. Each estimate includes 500
projected output tokens. The total is $0.01911; the frontier comparator is
$0.01411 because the same-model sticky follow-up stays with a more expensive
deployment. The negative savings (-35.44%) is deliberately reported, not
hidden. These are synthetic modeled quotes, not provider bills.

To generate a scoped baseline for later regression checks:

```sh
python -m llmrouter eval --fleet-config docs/fleet-config.v2.example.json --data llmrouter/eval/v0/cases-fleet-v2.jsonl --write-baseline fleet-baseline.json
node npm/llmrouter/dist/cli.js eval --fleet-config docs/fleet-config.v2.example.json --data llmrouter/eval/v0/cases-fleet-v2.jsonl --ci --baseline fleet-baseline.json
```

Only custom reports and baselines include `fleet_config_sha256`, the lower-case
SHA-256 of the exact bytes consumed by the bounded, strict fleet loader.
Identical file copies share scope; whitespace, line-ending and rate changes
alter it. Comparing a baseline requires its matching scope: a custom run
rejects a missing or different digest, and a bundled run rejects a scoped
baseline. Invalid/mismatched comparison inputs exit 2 before report or
baseline replacement, even when `--baseline` and `--write-baseline` name the
same file. Use a separate baseline file for each reviewed fleet; explicitly
write a new baseline for an intentionally changed config. The digest binds
fleet configuration only, not cases, quality checkpoints or actual execution.
Use the complete flag name `--fleet-config`; do not abbreviate it.

## Metrics in the report

`avg_quality`, `best_selection_rate` (share of picks matching the best-quality
candidate available for that case), `est_cost_usd` vs
`est_cost_frontier_baseline_usd` → `savings_vs_frontier_pct` (the explicit
trade), `per_workload` breakdown, `stickiness` and `robustness` aggregates,
`decision_p50_ms`/`p95_ms`, and the violation lists (`misroutes`,
`workload_mismatches`, `tier_violations`, stickiness violations). Under a
learned checkpoint the frontier baseline degenerates (oracle quality is the
same blended quality the pick uses), so cost-savings numbers are meaningful on
the prior-only suite; the learned suite's value is the pick-flip verification.

## Changing the suite deliberately

1. Edit/add cases; run the suite; verify every label against documented
   semantics (a mismatch is a finding to investigate, not a label to flip).
2. Re-baseline: `--write-baseline eval/v0/baseline.json` (and `-learned`).
3. Commit cases + baselines together; the PR diff shows exactly what changed.

`quality-checkpoint.json` is reproducible: `python eval/v0/make_checkpoint.py`
(fixed seed, fixed data, stdlib SGD) regenerates it byte-for-byte.


## Cost-estimator correction (issue #31)

The prior report cost modeled the reusable prefix plus estimated output, but
omitted newly supplied ordinary input (even the entire user prompt on a
systemless first turn). It also applied cache-read discounts below a model's
declared cache minimum. The corrected estimator charges all estimated text
input, discounts only the eligible prior prefix, and does not treat raw image
or other non-text block representations as ordinary text. Actual modality
usage and cache-write charges still require provider counters; these figures
are **modeled, not invoices**.

The following recalculation is from the same cases, checkpoint and weights.
All 49 per-case selected model/backend/workload triples were compared and
are identical; routing mix, expected tiers, quality, stickiness and robustness
are unchanged. No labels or gate thresholds are changed.

| Metric | Previous flawed estimate | Corrected estimate |
|---|---:|---:|
| Base chosen cost | $0.328873 | $0.332657 |
| Base frontier reference cost | $0.345924 | $0.349780 |
| Base estimated savings vs reference | 4.93% | 4.90% |
| Learned chosen and reference cost (each) | $0.036563 | $0.036645 |
| First six declared-workload anchor cost (chosen/reference) | $0.060310 | $0.060510 |

The lower base savings ratio is an arithmetic correction of *both* numerator
and reference denominator, not a change in selected routes or measured quality.
The gate retains the same comparison logic against the corrected cost-based
reference. The Node reporter rounds from the original binary number (with
even ties), so a one-micro-dollar near-half does not become a spurious extra
half during scaling. These synthetic contract metrics are not provider savings
or model-quality outcomes.
