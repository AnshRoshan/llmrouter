# Gateway-observation report (offline, v1)

llmrouter decides; the installed gateway executes and owns its retry chain,
credentials, policy, logging and billing. This tool aggregates already
collected, **normalized logical-request** observations (not task/session ground truth). It does not install a gateway plugin,
read raw OTLP/vendor exports, contact an evaluator, or invoke any model.
The separate [v0 engine contract](../v0/README.md) remains the deterministic
test of routing behavior. Neither its quality priors nor this sample's scores
are measurements of answer quality. For independently adjudicated outcomes
across a predeclared fixed multi-turn cohort, use the optional
[whole-task evidence report](task-evidence.md); request-level results remain
separate.

From the repository root, Python 3.10+ (standard library only):

```sh
python llmrouter/eval/gateway/report.py llmrouter/eval/gateway/example.synthetic.jsonl
python -m unittest discover -s llmrouter/eval/gateway -p 'test_*.py'
# Use "-" to stream a normalized export from a pipe.
```

## Observation format

One JSON object per completed **logical request** (including failed/cancelled
requests), not one per retry, span, SSE chunk, or fallback. Emit all arms even
when usage/quality is unavailable. Omit unavailable optional fields or use
`null`. Explicit zero denotes a known zero. Use opaque IDs; never include raw
prompts, outputs, account identifiers, service URLs with embedded credentials,
keys, or headers. This report does not store input or echo arbitrary fields.
Duplicate decoded JSON property names are invalid (including nested and
escaped duplicates); they cannot replace a missing cost with zero or
silently overwrite a charge. Duplicate-field and contradictory-counter
errors include the physical line number without echoing arbitrary property
names or values.

Required:

| Field | Meaning |
|---|---|
| `schema` | `llmrouter-gateway-observation-v1` |
| `experiment_id` | Stable experiment/run ID. Keep model versions, pricing dates, gateway release/config, sampling and evaluator versions in an external run manifest. |
| `gateway` | Same gateway/version in both arms (e.g. `bifrost-pinned-build`). |
| `evidence` | `actual_provider` for real provider traffic, even if cost is a gateway estimate; `synthetic` for simulated/mocked/replayed fixtures. |
| `arm` | `native_baseline` = native gateway policy; `sidecar` = same gateway plus llmrouter decision integration. |
| `case_id` | Same replay case/turn ID across arms. Include replicate/turn number so it is unique within an arm. |
| `request_id` | Unique logical request correlation ID within an arm, not an upstream attempt ID. |
| `status` | `success`, `failure`, or `cancelled`. Transport success is not answer quality. |

Optional:

| Field | Meaning |
|---|---|
| `session_id` | Opaque session correlation for source analysis; report pairs by case, not session. |
| `selected_route` | Predicted/primary route before dispatch, object `{"provider":"p","model":"m","backend":"deployment-id"}`; backend optional. |
| `served_route` | The actual route verified from execution after fallback, same shape. Do not fill from the prediction or client model alias. Omit when unknown or a response cache answered without upstream service. |
| `fallback` | Gateway observed fallback (boolean); absence is not false. |
| `response_cache_hit` | Gateway response/semantic cache hit (boolean), **not** provider prompt-cache reuse. |
| `latency_ms`, `ttft_ms`, `decision_latency_ms` | Nonnegative elapsed milliseconds: logical request wall latency, first generated output token/chunk, sidecar decision including its RPC. Keep timing boundaries identical across arms. TTFT is optional even on successful responses. |
| `usage` | Object with `source` = `provider_reported`, `gateway_estimate`, or `fixture`. Fields are nonnegative integer counters: disjoint ordinary `input_tokens`, `cache_read_tokens`, `cache_write_tokens`; optional inclusive `total_input_tokens`, `output_tokens`, non-additive `cache_miss_tokens` and subset `cache_write_1h_tokens`. Normalize counts for the actual served inference. Do not double-count attempts or stream totals; keep unknown counts absent. |
| `cost` | Object with `source` = `gateway_estimate`, `invoice`, or `fixture` and nonnegative `usd`: **total logical-request** cost, including incurred costs of failed attempts, fallbacks and any classifier/evaluator-on-hot-path decisions. If some charges are unknown, omit the whole request cost; put infrastructure overhead in the external manifest. Use invoice only for cost attributable to that request. |
| `quality` | Array of external judgments, each `{"metric":"task-correctness-rubric-v2","score":0.9}` (score 0–1, higher is better, identical rubric/calibration/version across arms). Join offline evaluation results to the observation using experiment/arm/request ID before import. Missing scores are never guessed or treated as zero; report failed-task labels when the rubric defines them. |

Token normalization follows llmrouter's disjoint `Usage` billing buckets:
`input_tokens` is **ordinary non-cache input** (not inclusive prompt tokens).
`total_input_tokens` is inclusive, exactly ordinary + read + write when all
three disjoint counts are known. The reporter derives a total only if all
three counts are available, or validates a supplied total against them.
For providers with inclusive prompt usage (e.g. 10,000 prompt tokens, 8,000
cache reads, zero billed writes), export ordinary input=2,000, read=8,000,
write=0, total=10,000. If any bucket is unknown, keep it absent/null;
do not subtract guessed zeros. A provider's cache miss count is an
affinity-only observation, normalized as at least writes and at most ordinary
input plus writes (the same inequalities as the [v2 outcome contract](../../../GATEWAY-OUTCOMES.md)).
It is not another billable bucket, and an implicit-cache miss is not a billed
write. `cache_write_1h_tokens` is a subset of the write count, not another
charge. Even for partial counters, the known fields must admit a nonnegative
integer completion consistent with these bounds and any supplied exact
`total_input_tokens`, within the report's existing input-total range. The
report refuses contradictions but never fills in an unobserved billing
bucket, even if other fields imply its value. Output includes billed
reasoning tokens when available. Response-cache
hits and upstream prefix-cache tokens are different mechanisms. Omit usage
values that a gateway cannot verify; never promote an estimate to
provider-reported. Synthetic rows may use only fixture cost/usage sources;
actual rows may not use fixture sources. Evidence and cost/usage source
labels are exporter declarations, not independently authenticated by the
offline tool.

A gateway outcome ledger may report request/decision/event/attempt IDs,
an actual model/backend, terminal attempt outcome and disjoint usage.
Collapse its attempts using the logical request ID; map the *actual* model
and backend into an approved provider identity from gateway configuration.
Supply evidence, arm, case ID and usage source from the export context;
only map the final outcome to logical-request status after fallback is
resolved. Ledger counters alone do not supply request-wide cost, provider
billing provenance, or an external quality judgment: if unverified, leave
them absent. The ledger-shaped unit fixture covers a 10k/8k implicit-cache
fallback observation without inventing cost.

## Optional accepted v2 trace exporter

A host using the authenticated [v2 outcome contract](../../../GATEWAY-OUTCOMES.md)
can convert its accepted `outcome_plan`, `outcome` and `outcome_final` trace
rows into this report's existing observation schema. The **host** supplies
the logical-request manifest and metadata; the exporter does not read raw
provider responses, prompts, or credentials, invoke a provider, apply billing
rates, or independently authenticate a trace or the manifest's source labels.
Only run against trusted host-produced manifests and protected sidecar trace
files from the same request-ID/ledger namespace. Rotation, sampled/disabled
logging, incomplete delivery and process-local ledger loss can leave gaps.

Run the standard-library exporter from the repository root:

```sh
python -B llmrouter/eval/gateway/export_v2.py host-manifest.json trace.jsonl \
  --coverage new-coverage.json > observations.jsonl
python -B llmrouter/eval/gateway/report.py observations.jsonl
```

Pass multiple trace JSONL paths (including overlapping rotations), or one
`-` in place of a path for stdin. Decompress retained gzip rotations
externally first. Exact duplicate semantic receipts are counted once;
contradictory event, attempt, decision, route or final IDs fail closed.
Unrelated request IDs and non-v2 events are ignored. The exporter never
copies arbitrary trace fields. It refuses to overwrite an existing coverage
file. If `--coverage` is omitted, it emits coverage JSON to stderr.

The manifest is one JSON object with schema `llmrouter-v2-host-manifest-v1`.
Supply one `experiment_id`, `gateway`, `evidence`, a `routes` array, and a
nonempty `requests` array:

- Each route mapping contains `model_id`, `backend_id`, `provider`. Map the
  configured router IDs to an independently verified provider identity.
  Include all referenced pairs, including unsuccessful attempts. Never
  supply an endpoint URL as a route ID.
- Each request includes `request_id` (opaque, globally unique within this
  manifest, same value sent to v2), `case_id` (opaque and unique per arm)
  and `arm` (the scorecard's `native_baseline` or `sidecar`). Optional opaque
  `session_id` correlates externally. Use only ASCII letters, digits,
  dot, underscore, colon or hyphen in these IDs (1–128 characters).
  Experiment/gateway/route/provider/metric IDs are bounded, whitespace-free
  identifiers. Unknown manifest fields are rejected.
- Optional `status` is the host's assertion of actual terminal delivery,
  not a substitute for a missing accepted final; disagreement is an error.
  Optional `latency_ms`, `ttft_ms`, and `decision_latency_ms` are **host**
  wall-clock values at the scorecard's logical-request timing boundaries,
  never substituted with an upstream attempt's latency. Optional `fallback`
  or `response_cache_hit` require host observation, not inference from a
  selected/served route mismatch.
- Optional `usage_source` declares independently known provenance of the
  accepted attempt's normalized counters (`provider_reported`,
  `gateway_estimate`, or `fixture` for synthetic evidence only). Without
  it, usage remains absent even when the trace has counters. An arbitrary
  OpenAI-compatible response shape alone does not prove provider-reported
  billing buckets or zero separately billed writes.
- Optional `cost` and `quality` use the same objects as the observation
  schema above: only complete logical-request charges (including unsuccessful
  attempts) and external judgments, supplied by the host. No estimate or
  task score is derived from an attempt or router priors.

A successful final is resolved only by the **exact** matching request ID,
decision ID and served attempt event ID, with the same attempt ID, successful
outcome and actual pair. Successful hedges or earlier/late attempts are not
served winners. Failed or cancelled delivery has no served route or serving
usage (even when an upstream attempt succeeded); known host total cost may
still be supplied. A lost plan row or multiple observed decisions can make
the original selected route unknown even when final delivery is established;
the exporter omits that field rather than treat the last plan as the primary.
A missing final or missing winner attempt remains unresolved, not a fake
success, failure, zero cost, or omitted denominator.

The separate `llmrouter-v2-export-coverage-v1` JSON records manifest/request
denominators, exported and unresolved counts by arm, missing selected-route
and successful-usage counts, deduplicated trace rows, and unresolved opaque
request/case IDs with reasons. **Exit 0** means all manifest requests resolved
(not that all optional metrics are known); **exit 2** emits partial rows
plus incomplete coverage for audit; **exit 1** means malformed, contradictory
or unreadable input/output. Do not present a report on partial rows as a
complete-cohort comparison; retain and examine coverage first. Use shell
`pipefail` if piping to the reporter.

The included [manifest](example.v2-host.synthetic.json) and [trace](example.v2-trace.synthetic.jsonl)
are invented fixtures matching the accepted event shape, including a hedge,
fallback, duplicate log rows and a one-shot delivery receipt in the style
of the [LiteLLM v2 seam](../../../integrations/litellm/README.md). They
resolve four of six manifest requests (exit 2); two remain unresolved due to
missing final/winner traces. None of their counts or costs is real provider
evidence. Run `python -B -m unittest discover -s llmrouter/eval/gateway -p 'test_*.py'`.

This exporter is for v2-attributed requests only. Obtain ordinary native
baseline observations independently from trusted gateway execution telemetry,
then combine the compatible normalized JSONL files before running the
scorecard. This exporter expects the current stateless v2 trace flags (`session_learning:false`,
`learning_applied:false`) and omitted `mode`. Any explicit mode on a relevant plan,
attempt or final receipt is refused, even if rotation lost the plan or the
receipt's learning flag is false. Authoritative-affinity and unknown modes
must not be mixed into this stateless report; the separate tier-calibration
and receipt-coverage tools inherit this boundary. Unrelated requests and
non-receipt events are still ignored. The absence of a marker is not proof of
authenticity, scope or complete evidence; use only the trusted host's
appropriate trace namespace. Stateless v2 is not proof of sticky v1 affinity
or learning; a native-vs-sticky comparison must capture actual served
gateway outcomes for the actual sticky execution path separately.

## Optional write-tier calibration

The migration model recommends a 1h or 5m tier for each prompt segment and
prices the estimated tokens. `emit_breakpoints` can emit fewer breakpoints
than that (for example with `max_breakpoints=2`), and neither establishes what
a provider wrote or billed. This helper sets the recommendation beside the
cache writes of the attempt that was served:

```sh
python -B llmrouter/eval/gateway/tier_calibration.py \
  host-manifest.json tier-decisions.json trace.jsonl > tier-calibration.json
```

The host manifest and the traces are those of the v2 exporter above, whose
join and usage provenance it reuses; the exporter's rows do not change. V2
traces hold neither the recommendation nor the emitted breakpoints, so the
host records them in a second trusted manifest, schema
`llmrouter-tier-decision-manifest-v1`, with the same `experiment_id`, `gateway`
and `evidence`, and a `decisions` array:

- Required: `request_id`, `decision_id`, the `recommended` pair, and `segments`,
  each a `segment` (`tools`, `system`, `retrieved`, `history`, `user`), its
  `estimated_tokens` and its recommended `ttl`.
- Optional `capabilities`: independently known `max_breakpoints` and
  `ttl_options`. No layout is inferred from them.
- Optional `layout`: the `breakpoints` that the gateway emitted, in their order,
  with the `attempt_id` and `event_id` of the attempt that carried them.
- Optional `full_cold_prefix`: the `attempt_id` and `event_id` of the attempt
  whose write counters, as the host attests, cover the same full cold prefix as
  the segments.

An optional top-level `write_tariffs` array gives known effective rates of a
pair: `model_id`, `backend_id`, `usd_per_mtok_5m`, `usd_per_mtok_1h`. Leave out a
pair when either rate is unknown. Unknown fields, a layout beyond the stated
capabilities or with a 1h breakpoint after a 5m one, accepted writes in a tier
outside `ttl_options` when their 1h subset is known, and records that contradict
each other are errors.

A request matches only when its accepted successful final names this decision
and its recommended pair is both the planned and the served one. Every other
host request is listed in `unmatched` with a reason, such as
`served_by_another_pair`, `missing_final` or `missing_recommendation`. For each
match the report (`llmrouter-tier-calibration-v1`) gives:

| Field | Meaning |
|---|---|
| `estimated` | Tokens of all segments and of those recommended at 1h, and their share. Router estimates. |
| `emitted_layout` | The breakpoints of the served attempt, and the segments recommended at 1h that have no 1h breakpoint of their own. An earlier segment can lie in the prefix of a later breakpoint, so this is no token allocation. `null` when the layout is unknown or of another attempt. |
| `observed_usage` | Cache counters of the served attempt with their source. An absent 1h subset stays absent. |
| `write_share_1h` | The observed 1h share of the writes, and that share minus the estimated one. Needs positive writes, a known 1h subset, zero reads, the attestation, and usage that is no gateway estimate. |
| `modeled_write_only_charge` | The written tokens at the given rates. Needs a known 1h subset, both rates, and usage that is no gateway estimate. It is a model of the writes alone, not an invoice, the cost of the request or a saving. |

A figure that lacks one of these is `null`, and `withheld` lists what is missing.
**Exit 0** means that every host request matched, **exit 2** that some did not,
**exit 1** malformed, contradictory or unreadable input.

The included [host manifest](example.tier-host.synthetic.json),
[decisions](example.tier-decisions.synthetic.json) and
[trace](example.tier-trace.synthetic.jsonl) are invented. Each request has 8,000
estimated tokens, 6,000 of them recommended at 1h. `t1` has two 1h breakpoints
for three such segments, and zero writes without a 1h subset: no share and no
charge. `t2` wrote 8,000 tokens, 4,000 at 1h: 0.5 observed against 0.75
estimated (−0.25), and $0.013 at the fixture's $1.25 and $2 per million. `t3` was
served by another pair after a hedge and `t4` has no final (exit 2).

## Reading the report

Groups are separated by experiment, gateway and evidence; native and sidecar
arms remain distinct. Duplicate case/request IDs in an arm are errors (collapse
retries beforehand). Matched-case comparisons only join equal case IDs in the
same group. Report shows unmatched cases, metric coverage, nulls for unavailable
metrics, and separate observed cost/usage by source. It does not manufacture
a full-cohort result from missing prices: `usd_per_successful_request` appears
only when every request has cost from one source, and paired cost deltas/savings
refer to the subset with prices of the same source in both arms. A paired
savings percentage can be null even with complete priced coverage if the
baseline is zero or the percentage is too large to represent as a finite
number. The observed totals, dollar delta and coverage remain available. Consider
`full_cohort_comparable`, success counts, label coverage, and missing prices
before drawing conclusions. Quality comparisons only pair scores with the same
metric ID; the exporter must guarantee equal rubrics. There is no automatic
winner or CI quality gate; every success rate and cost-per-success metric is
request-level, never per-task or per-session. Only an external evaluator with
complete task/session outcomes can establish task success.

Prefix-cache read rate is the share of rows with known read counts that are
nonzero; cache-read token share is weighted by **inclusive** total input on
rows with both counts. The separate explicit-cache-hit-token rate uses reads
and affinity-only misses when both are known; it never substitutes billed
writes for unknown misses. Source-specific missing counts use all requests as the denominator.
Selected/served matching compares provider/model and backend when both supply
it; a backend provided on just one side is indeterminate. A route mismatch
doesn't itself prove a fallback. Percentiles use median for p50 and
nearest-rank for p95. All-request and successful-only timings are separate;
paired timing deltas are sidecar minus native. Throughput requires a measured
wall-clock load window and concurrency, not the sum of individual latencies.
Do that measurement in the external load generator.

The included example is **invented**, not captured from Bifrost, LiteLLM, or
any real model. It includes a cross-provider fallback, equal external fixture
scores for the first two turns, and deliberately missing usage/cost/quality
on the third. It exists to make incomplete-data behavior reproducible; none
of its apparent savings, latency deltas or quality scores is market evidence.

## Optional matched-outcome diagnostic

On the same normalized input, opt in to a diagnostic beside the existing
paired comparison:

```sh
python -B llmrouter/eval/gateway/report.py --paired-outcomes \
  llmrouter/eval/gateway/example.synthetic.jsonl
```

The existing v1 report and its default output remain unchanged. The flag
adds `paired_comparison.paired_outcome_diagnostic` within each group:

- `status_transitions` is a 3×3 table of matched logical-request counts.
  The outer key is the native status; the inner key is the sidecar status.
  All nine success/failure/cancelled combinations are present, including
  known zero counts. Equal net success rates can hide offsetting gains
  and losses.
- `both_successful_cases` and `matched_cases_not_both_successful` partition
  the existing `matched_cases` count. Arm-only cases remain in the existing
  coverage fields and never enter these counts. Grouping and pairing use
  the same experiment/gateway/evidence/case identity as before.
- `both_successful_timing_ms_delta` summarizes **sidecar minus native**
  per-case elapsed milliseconds for the subset where both recorded statuses
  are success. Each metric's `observed` and `missing` sum to
  `both_successful_cases`, not all matched cases; it requires the metric to
  be known on both observations. The mean, median (p50) and nearest-rank p95
  are over paired deltas, not differences of each arm's summary percentiles.
  An observed zero delta is distinct from no observed pair (`null` for
  mean/p50/p95).

For the invented fixture below, the table shows two success→success cases
and one cancelled→failure case. Only the two joint successes enter the
timing diagnostic: logical-request latency deltas are −120 and +350 ms,
with mean/p50 +115 ms and p95 +350 ms. The decision latency has no observed
pairs in this subset. This is synthetic arithmetic, not a performance result.

A faster failure can improve the ordinary all-matched timing mean without
improving successful service. Conversely, conditioning on joint recorded
success does not estimate the effect on all requests. Read both timing
summaries, statuses and coverage together. Neither matching observed IDs
nor conditioning on success proves a complete experiment cohort, causal
policy effects, equivalent answers, task correctness or a metric guarantee.
The diagnostic does not change routing, fetch provider data or infer
missing cases.

## Optional first-dispatch diagnostic

A recommendation can differ from the first actual upstream attempt, even when
the gateway never falls back on that logical request. A later successful
attempt may also differ from the first one. The existing selected-versus-served
metric alone cannot distinguish these observations.

On a normalized logical-request export, an operator may supply
`first_attempt_route` with the same provider/model/optional backend shape as
`selected_route` and `served_route`. Supply it **only** from independently
observed, host-attested physical dispatch order; do not infer it from the
recommendation, a planned gateway route, a final result, a fallback flag,
terminal receipt arrival/order, or trace file order. Omit it or use null
when ordering is missing or ambiguous (for example, concurrent hedges).
The standard accepted v2 exporter above does not establish first dispatch
and does not emit this field. These declarations are not authenticated by the
offline report.

Opt in explicitly; default v1 parsing, report fields and output are unchanged:

```sh
python -B llmrouter/eval/gateway/report.py --first-dispatch \
  llmrouter/eval/gateway/example.first-dispatch.synthetic.jsonl
```

For library callers opt in on both `validate(..., first_dispatch=True)` (or
`read_jsonl(..., first_dispatch=True)`) and
`report(..., first_dispatch=True)`. The CLI flag can be combined with
`--paired-outcomes`. Each existing experiment/gateway/evidence group's arm
gets a `first_dispatch_diagnostic` containing:

- `first_attempt_routes_observed`: explicit first-route declarations within
  scope, including partial identity; `response_cache_hit_requests`: rows with
  an explicit true response-cache flag. Cache-hit rows are out of scope for
  both comparisons, even when a first route was supplied. This does not assert
  that a cache response caused zero physical attempts.
- `selected_vs_first_attempt_match` and `first_attempt_vs_served_match`:
  each summarizes observed exact matches/mismatches and missing comparisons;
  known different providers or models are definite mismatches, but matching
  provider/model with either backend ID missing is **unknown**, not an exact
  match. The first-to-served comparison uses only successful logical rows;
  failure/cancelled delivery does not establish a served winner here. The
  original selected-versus-served metric keeps its pre-existing semantics.
- `agreement_patterns`: a 3×3 table with outer key selected→first and inner
  key first→served, each `match`, `different` or `unknown`. All nine
  counts sum to the arm's request count. No route values or extra fields are
  copied into this diagnostic. Individual match rates use known comparisons
  as the denominator, with missing counts separately reported; no observed
  comparison means a null rate.

The new example is a projection of **actual synthetic loopback observations**
from the #123 experiment using router main
`bf190391c5537164ec612aec0e5e5ca1f6fd43d5` and [pinned Bifrost
transports v2.9.2 / core v1.21.0](https://github.com/maximhq/bifrost/tree/8dd4e5ce78e8571546a0020561ae66b141cc4ceb)
with Go 1.27.4, not live providers or a predicted execution trace. The three
separate five-request experiment groups all use the decision adapter (two
scripted recommendation policies, one unchanged actual CLI). They are
intentionally sidecar-only groups, not labeled as native-baseline vs sidecar
pairs. The shared mock A rejection was an actual local HTTP 429 followed
by a successful B request on turn 3 under the unchanged full host grant.
In the switch arm, the adapter recommended A on turns 4 and 5 but native
session affinity served B as the first and only actual attempt, with no
true fallback flag. The stay arm recommended and served B on those turns.
The unchanged CLI recommended/served B throughout and did not reproduce the
matched rejection lead-in.

| Synthetic observation group | match → match | match → different | different → match |
| --- | ---: | ---: | ---: |
| Scripted stay | 4 | 1 | 0 |
| Scripted switch | 2 | 1 | 2 |
| Unchanged router | 5 | 0 | 0 |

The reported native first-dispatch differences distinguish these **observed
route relationships**, not their cause. A different first dispatch does not
by itself prove native affinity, a particular override or a policy violation;
a different later served route does not itself prove fallback or distinguish
hedging. Read the independent fallback field, and an authorized host routing
trail, for attribution. In this pinned witness the native source separately
established that [session affinity resolves the route chain after
recommendation hooks](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/bifrost.go#L6181-L6193)
and [binds the actually served route](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/sessionaffinity.go#L158-L213). The synthetic 12/14-unit counterfactual accounting was not USD and
is deliberately absent from this observation export. No learning, repinning,
billing, final receipt or routing behavior changes. No production performance,
quality, delivery-acknowledgement or savings claim follows from this report.

## Worked example: an offline evaluation walkthrough

The committed `example.synthetic.jsonl` is an invented fixture for the
reporting contract, not an export from a live gateway. Every row declares
`evidence: synthetic`; its costs and usage declare `source: fixture`. Use
Python 3.10+ from the repository root, with no packages or provider keys:

```sh
python -B llmrouter/eval/gateway/report.py llmrouter/eval/gateway/example.synthetic.jsonl
python -B -m unittest discover -s llmrouter/eval/gateway -p 'test_*.py' -v
```

Find the one group with `experiment_id: fixture-only`,
`gateway: example-gateway`. Each arm has three cases (`turn-01` through
`turn-03`). `paired_comparison.matched_cases` is 3, with zero arm-only
cases. A matched case means both arms observed the same case ID; it does
not mean both arms recorded every metric.

Start with outcomes and coverage, before inspecting apparent savings:

| Report value (synthetic fixture) | Native baseline | Sidecar |
|---|---:|---:|
| Successful logical requests | 2 of 3 | 2 of 3 |
| Judgments for `fixture-task-pass-v1` | 2 of 3 | 2 of 3 |
| Mean known fixture quality | 1.0 | 1.0 |
| Requests with observed cost | 3 of 3 | 2 of 3 |
| Successful-request latency p50 / p95 (ms) | 575 / 600 | 690 / 900 |
| Successful-request TTFT p50 / p95 (ms) | 115 / 120 | 159 / 220 |
| Response cache hits | 0 of 3 | 0 of 3 |
| Prefix cache read hits (known rows) | 1 of 2 | 0 of 2 |

The third case is cancelled in the native arm and fails in the sidecar arm.
Its absent quality label is not an automatic zero or a success. The two
paired quality judgments agree, but the fixture cannot establish
end-to-end task success or a quality floor over the full cohort. For a real
comparison, define a task-level success rubric and minimum acceptable quality
before scoring (for example a predeclared pass-rate floor), use the same
external evaluator/version for both arms and report missing outcomes.
Do not treat an observed response or HTTP success as task correctness.

Next, inspect `paired_comparison.cost_by_same_source.fixture`:

- `paired_costs: 2`: turn 1 is $0.010 native vs $0.004 sidecar; turn 2 is
  $0.005 native vs $0.009 sidecar.
- `sidecar_minus_native_usd: -0.002` and
  `paired_subset_savings_pct` about 13.33% describe those two priced pairs
  only. `full_cohort_comparable: false` because turn 3 has no sidecar cost.
- In each arm's `cost.by_source.fixture`, the native total is $0.015
  (including an explicit zero for the cancellation) and
  `usd_per_successful_request` is $0.0075. The sidecar observed subtotal is
  $0.013, but `usd_per_successful_request` is `null`, not $0.0065: the
  cost of the failed request is unknown.

For cost per successful **task** (different from the request metric above),
join complete task outcomes and logical-request costs externally. Sum all
attributable costs across the evaluated cohort, including failed attempts,
retries, fallbacks and billed classifier work, and divide by the number of
externally verified successful tasks. Report coverage and withhold that ratio
when costs or task outcomes are incomplete; omitting failed spend biases the
cost comparison. The report does not implement task/session aggregation.

Interpret latency and caching with the same care. Turn 1 is faster with the
sidecar (480 vs 600 ms total), but turn 2 is slower after a fallback;
the successful-request p95 is worse in the sidecar fixture. The paired
latency delta includes all three matched cases; its p95 is +350 ms. The
sidecar's p50 successful decision latency is 7.5 ms and is already within
the logical-request time boundary. Native decision latency is not recorded,
so its paired delta is unknown. Don't add decision time a second time.
Timing does not imply throughput without a measured concurrency/load window.
Prefix cache reads are distinct from response cache hits: native known
read-token share is 8,000 / 12,000 (66.67%), while the sidecar share is zero
on its known rows. Both have one missing usage row, and the sidecar
explicit-cache hit token rate is unknown because no miss counts are
recorded. A cache write is not a recorded cache miss.

These synthetic rows demonstrate report mechanics and incomplete-data
handling, not actual latency, quality or economic savings. For an actual
comparison, pair the same replay cases against both the native default
policy and the strongest applicable tuned native policy in separate
experiments (same fleet, pricing snapshot, timing boundary and quality
rubric as the corresponding sidecar arm). Record provenance, isolate cache
namespaces between arms and measure real observed costs. See the checklist
below for the full comparison design.

To rerun the separate engine-contract regression gates against their
existing committed baselines without installing an editable package, use
a POSIX shell from the repository root:

```sh
(cd llmrouter && PYTHONPATH=src python -B -m llmrouter eval --data eval/v0/cases.jsonl --ci --json --baseline eval/v0/baseline.json)
(cd llmrouter && PYTHONPATH=src python -B -m llmrouter eval --data eval/v0/cases-learned.jsonl --quality-model eval/v0/quality-checkpoint.json --ci --json --baseline eval/v0/baseline-learned.json)
```

Those commands check deterministic routing behavior; they do not call
providers or measure generated-answer quality. Neither rewrites a baseline.

## Gateway integration seams and source mapping

These are candidates for future adapters, **not** supported/shipped code.
Keep integration endpoints inside the gateway trust boundary, preserve its
model and tenant allowlists and explicit model requests, use bounded timeouts,
and let it handle fallback. Never give an untrusted sidecar or client arbitrary
upstream targets, credentials, or authority to bypass authz.

| Gateway | Native capability / possible decision seam | Outcome and effort |
|---|---|---|
| Bifrost | [Native gateway](https://docs.getbifrost.ai/overview), [model router](https://www.getmaxim.ai/resources/llm-router), [Go plugin hooks](https://docs.getbifrost.ai/plugins/writing-go-plugin). A once-per-request routing hook can map an approved decision to configured provider/model and fallbacks. | Best initial pilot: a small version-pinned Go (or supported plugin runtime) bridge and routing precedence tests. Use its [causal trace](https://docs.getbifrost.ai/api-reference/logging/get-the-causal-trace-of-a-request) to collapse attempts and identify the actual provider. Keep its per-attempt governance, retry, and accounting authoritative. |
| LiteLLM | [Native routing and affinity](https://docs.litellm.ai/docs/routing), [custom strategies and groups](https://docs.litellm.ai/docs/router/learn/strategies). A custom strategy can select an installed deployment, subject to authorization and route filters. | Python integration is plausible; validate the version-specific strategy contract, model aliases, streams and retries. [Callbacks](https://docs.litellm.ai/docs/observability/custom_callback) and [routing cost telemetry](https://docs.litellm.ai/docs/routing) can supply attempt, response, cost and usage. Some streamed log model fields can identify the requested name rather than the served name; resolve actual deployment or omit. |
| Envoy / agentgateway | [Envoy external processing](https://www.envoyproxy.io/docs/envoy/latest/api-v3/extensions/filters/http/ext_proc/v3/ext_proc.proto) exposes a gRPC request/response processor; [agentgateway ExtProc](https://agentgateway.dev/docs/standalone/latest/documentation/configuration/traffic-management/extproc/) documents a compatible seam plus target expressions. Plain Envoy is a general-purpose proxy; agentgateway has AI-specific backends. | Requires an ext_proc bridge instead of pointing the filter directly at HTTP `/decide`. Verify route resolution order, trust boundaries, bounded body buffering and streamed response handling. Preserve approved route identifiers (not arbitrary destinations); reconcile final execution via spans/logs. |
| Kong | [AI Proxy Advanced](https://developer.konghq.com/plugins/ai-proxy-advanced/) provides provider/model proxying, native load balancing and fallback. [AI custom policies](https://developer.konghq.com/ai-gateway/entities/ai-custom-policy/) share Kong plugin mechanisms; [request PDK](https://developer.konghq.com/gateway/pdk/reference/kong.service.request/) supports request mutation. | A version/edition-specific Lua policy and precedence/target-selection validation are needed. Do not assume a body rewrite overrides installed AI model/target configuration. Use [AI metrics](https://developer.konghq.com/ai-gateway/monitor-ai-llm-metrics/) and request-correlated logs; aggregate Prometheus counters alone cannot identify each paired case. |
| Apache APISIX | [ai-proxy-multi](https://apisix.apache.org/docs/apisix/plugins/ai-proxy-multi/) supplies configured provider/model balancing, health/fallback, semantic routing and summary logging. [External plugin runner](https://apisix.apache.org/docs/apisix/external-plugin/) exposes custom request processing. | Prototype an early plugin using a bounded sidecar lookup and approved instance selection; test when native AI balancing executes, and prove policy and streaming remain intact. Normalize actual instance and token summaries, not embedding-router predictions or raw headers. |

### OpenTelemetry and external quality

Use [GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/client-inference.md)
and [evaluation events](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/gen-ai-events.md)
as an export reference. Request model and response model differ. The response
model and actual provider selected by the gateway should feed `served_route`.
GenAI usage attributes carry provider token counts when reported, including
cached-input subsets. Its inclusive input count belongs in `total_input_tokens`,
not the reporter's disjoint ordinary `input_tokens`; normalize ordinary input
only when the remaining billed categories are known. Durations measured in
seconds need conversion to ms.
Join by trace/span and response correlation, collapse nested logical/attempt
spans, and do not sum duplicated parent/child counters. Per-request currency,
gateway arm, fallback and response-cache status may require gateway attributes;
there is no assumption OTLP alone supplies them. Use the semantic-convention
version emitted by the gateway.

For quality, use application/task assertions, human labels, or an already
approved evaluation system such as [Maxim offline evaluation](https://www.getmaxim.ai/blog/what-are-offline-evaluations-and-how-to-set-them-up-for-your-ai-system-using-maxim-ai/).
Export comparable external scores with a versioned metric identifier;
normalize scales in the exporter and keep the raw evaluator audit with the
external experiment. Never use router quality priors as outcome labels. Avoid
exporting prompts/completions or private user data without consent.

## What a credible later comparison looks like

1. Freeze the gateway build, eligible model/backend fleet, provider
   credentials/regions, available routes, tools and pricing snapshot. Run
   separate matched experiments (distinct `experiment_id`) for **native
   default vs sidecar** and **strongest relevant tuned native policy vs
   sidecar**, with identical eligible deployments, traffic and measurements.
   The two-arm schema intentionally does not combine baselines; a fixed-model
   control belongs in another experiment if useful. Tune native policies on
   calibration traffic, not the evaluation set. For LiteLLM, a meaningful
   tuned control uses its documented [native deployment session affinity](https://docs.litellm.ai/docs/routing)
   on a supported proxy/async strategy (`optional_pre_call_checks: [session_affinity]`
   and, where appropriate, `session_affinity_repin_on_failover: true`);
   distinguish it from [Auto Router model affinity](https://docs.litellm.ai/docs/proxy/auto_routing).
   For Bifrost, consider native session-aware complexity routing where relevant.
   Confirm native features are actually enabled and record configuration.
   Disable or equally control semantic response caching. Preserve provider
   prefix-cache behavior.
2. Replay consented/redacted or synthetic multi-turn tasks, with identical
   cases and replicated cold, warm, expired caches and provider outage
   scenarios. Isolate session/cache namespaces by arm so one cannot warm
   the other. Randomize order when possible; record cache-hit evidence and
   fallback outcomes. Use a mock provider only to test mechanics, and mark
   resulting rows synthetic.
3. Collect end-to-end wall-clock throughput at the same concurrency; record
   logical-request and actual-served inference timing, cache read/write usage,
   full costs including unsuccessful attempts and any classifier calls,
   fallback and request success. Include actual sidecar RPC overhead.
4. Score final task outcomes with the same external evaluator/version, ideally
   blind to routing arm. Keep unscored cases visible. Aggregate session/task
   outcomes separately, using complete sessions and their full cost across
   turns, not just successful HTTP requests. Establish a quality floor and
   uncertainty intervals before judging savings.
5. Compare paired requests in this tool, then assess cost per externally
   successful task, quality, p95 TTFT/latency, throughput and resilience in
   the broader external analysis. Publish coverage, raw reproducible manifests
   and caveats, not superiority claims from fixtures.
