# Matched whole-task evidence (offline)

A successful HTTP request is not a completed task. A failed intermediate request
can be recovered by a later turn, and a conversation with only successful
responses can still produce the wrong answer. The optional task report joins
an existing [gateway observation v1 JSONL](README.md) with a **predeclared fixed
cohort** of expected cases and independently adjudicated task verdicts. The
request-level scorecard, its schema, and the engine's v0 gates are unchanged.

Run from a source checkout with Python 3.10+; no install, keys, network or
provider calls:

```sh
python -B llmrouter/eval/gateway/task_report.py \
  llmrouter/eval/gateway/example.tasks.synthetic.json \
  llmrouter/eval/gateway/example.task-observations.synthetic.jsonl \
  --labels llmrouter/eval/gateway/example.task-labels.synthetic.json
```

The three files are entirely invented, including adjudications and USD-valued
fixture prices. Both arms cover the same three tasks (5 logical requests each).
The native recovery task succeeds despite a failed first request; its
correctness task fails despite both requests succeeding. Both arms have one
successful, one failed, and one cancelled task. The known cost of even failed
requests belongs in the numerator:

| Synthetic evidence only | Native baseline | Sidecar |
| --- | ---: | ---: |
| Independently successful tasks | 1/3 | 1/3 |
| Mean independent task score (all three labeled) | 0.4 | 0.3 |
| Total fixture-priced logical requests (USD) | 0.07 | 0.06 |
| Fixture-priced USD per successful task | 0.07 | 0.06 |

These are two descriptive observations, including the apparent tradeoff, **not**
a learned-quality result, optimized Pareto frontier, recommendation, or evidence
of model savings. The arbitrary numerical units from the separate [quota
simulator](../trials/README.md) must never be imported as USD here.

For the existing pinned LiteLLM synthetic loopback replay, `--task-evidence`
now writes group-specific predeclared task manifests, exact normalized rows and
unlabeled reports automatically. See the [replay artifact workflow](../../../integrations/litellm/experiment/README.md#optional-matched-whole-task-artifacts).
The two groups reuse one sidecar run and remain separate; task verdicts and
quality still require an independently supplied labels document.

## Input contract

The first file is one strict JSON object:

- `schema`: `llmrouter-gateway-task-manifest-v1`.
- `experiment_id`, `gateway`, `evidence`: the exact single group of existing v1
  observations (`synthetic` or `actual_provider`). Set experiment ID and matched
  cases before the run. A task manifest is a fixed expected denominator, not a
  list inferred from whatever logs happen to survive. The existing loopback SDK
  experiment emits two comparison groups that share one physical sidecar run;
  separate these by declared group before import; do not pool them as independent
  replications. The task report rejects unexpected groups instead of filtering.
- `tasks`: nonempty array of `{"task_id":"opaque-task", "case_ids":["turn-01","turn-02"]}`.
  Each task ID is unique; case IDs are ordered and unique across all tasks. One
  logical-request observation per expected case per arm is necessary. Do not
  provide one row per retry, attempt, response chunk, or span. There are at most
  1,024 total cases per arm.

The second file is the existing normalized v1 JSONL, or `-` for stdin. All
observations are validated through the existing scorecard validator, including
cost/usage source and counter checks. Every observation must belong to exactly
one declared case and the exact declared group; duplicate request IDs or cases
within an arm are errors. The tool does not depend on log arrival order or
interpret per-request quality as task quality. Missing observations, including
a case absent in **both** arms, remain missing. The empty file is a valid
zero-coverage audit rather than a zero-cost success.

Optionally provide a separate `--labels` JSON document produced by an independent
external evaluator (for example, a deterministic task oracle or human reviewer).
Its schema is `llmrouter-gateway-task-labels-v1`, with the same group fields and:

- `source`: `fixture` for synthetic observations, `external` for real-provider
  observations. This is a declaration, not authentication of the evaluator or
  provider. Supply independently verified data; never label an invented fixture
  as actual provider evidence.
- `evaluator` and `rubric`: nonempty **versioned** opaque IDs defining the
  same adjudication procedure and scoring rubric for both arms. Use one labels
  document for that procedure; differing rubrics must not be merged.
- `labels`: array of at most one row per declared task and arm, each containing
  `arm` (`native_baseline` or `sidecar`), `task_id`, `request_ids` (the exact
  request IDs in declared case order, including failures and cancellations),
  and `verdict` (`success`, `failure`, or `cancelled`). Optional `score` is a
  finite number from 0 to 1 inclusive, higher is better; omit or use `null`
  if unknown. The rubric must independently adjudicate outcomes, including
  failed and cancelled tasks, rather than silently substituting zero scores.
  The tool does not infer verdicts from scores or the reverse.

Label request IDs must agree with observed case IDs; contradictory, duplicate,
unknown task/arm, or cross-group entries are rejected. A label with missing
request observations is present but unbound; its verdict and score remain
unknown to this audit until all declared request IDs match. This preserves the
external label as distinct from transport success while refusing to call
incomplete cost or trace coverage complete. Without `--labels`, verdicts and
scores remain unknown even if all requests are successful and individually
scored. Input and output cover opaque IDs only (ASCII letters, numbers, dot,
colon, underscore, hyphen; at most 128 characters for manifest/label and
correlation IDs). Use trusted, sanitized exports: do not put prompts, output,
credentials, account or tenant identifiers into IDs or any other fields. The
manifest and labels cannot include arbitrary additional fields. As in v1,
non-normalized observation fields are discarded, not stored or echoed. Documents
are bounded to 1 MiB each, observations to 8 MiB with 1 MiB maximum line length.

## Read coverage first

The JSON reports expected and observed cases, per-task missing case IDs, observed request IDs in declared case order (null
for missing cases), request status counts, label presence and binding, independent verdict/score coverage,
and cost counts and totals separated by existing v1 source. `task_success_rate`
is null until every declared task has a bound verdict; `mean_task_score` is null
unless each declared task also has a bound score. An independently failed or
cancelled task may have a complete known price or an explicit known zero.
Unknown charges are never free. `total_usd` is only emitted as a number if
all expected logical requests in that task/arm are priced from one source;
otherwise look at the separate partial source totals and unpriced-or-missing
count. `usd_per_successful_task` divides **all** expected priced spend (including
failed/cancelled work) by independently successful task count only when all
verdicts and all same-source costs are complete. Zero successes or incomplete
evidence yield null, not zero or infinity. Numeric sums and means use decimal
arithmetic over the normalized v1 numeric values, then serialize as ordinary
JSON numbers. This avoids false differences such as `0.1 + 0.2` versus `0.3`,
without claiming greater precision than the input or reconstructing invoices.

The `comparison` object explicitly checks complete request, verdict and score
cohorts and a common complete USD cost source. It emits `cost_quality_points`
(two observed points, also showing successful-task counts) only when all four
conditions are satisfied. It never ranks policies, interpolates a frontier,
selects a winner or automatically promotes a configuration. Exit 0 means the
input was valid, including partial/undefined comparisons; inspect coverage
before using results. Exit 2 means invalid input or usage, and no report is
emitted.

**Limits:** this v1 task audit matches fixed replay cases, not variable-length
live agent trajectories. If one policy exits early, expected missing turns
remain unresolved; inventing zero-cost skipped requests is forbidden. Comparing
alternative policies on unobserved histories requires separately valid
execution evidence. One predeclared cohort does not establish out-of-domain
generalization, statistical significance, quality calibration, or superiority.
No new evaluator service, gateway, production runtime changes, or price inference.

### Related research

[RouteLLM (ICLR 2025)](https://proceedings.iclr.cc/paper_files/paper/2025/hash/5503a7c69d48a2f86fc00b3dc09de686-Abstract-Conference.html) evaluates learned routing against cost and independently assessed response quality. [LLMRouterBench (ACL Findings 2026)](https://aclanthology.org/2026.findings-acl.1881/) highlights the importance of simple baseline comparisons. [MTRouter (ACL 2026)](https://aclanthology.org/2026.acl-long.2045/) considers cumulative cost and model choices across multi-turn trajectories. This tool is an evidence-audit complement: it does not implement those methods, their datasets, or their reported results. Whole-task verdicts and complete coverage must precede any claimed cost-quality improvement.
See [#123](https://github.com/AnshRoshan/llmrouter/issues/123) for the larger lab.

```sh
python -B -m unittest discover -s llmrouter/eval/gateway -p 'test_*.py' -v
```
