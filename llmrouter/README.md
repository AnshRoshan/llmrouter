# llmrouter

Cache-aware LLM routing for Python. Picks the **(model, backend) pair**, keeps
conversational sessions sticky so the prompt cache survives, and chooses
prompt-cache TTL **per breakpoint**.

```bash
pip install llmprism          # decision engine, zero dependencies
pip install "llmprism[http]"  # + httpx, to actually call providers
```

## Why another router

Most routers answer one question — *which model?* — by scoring difficulty. This
one answers three, because the cost of a request is not decided by the model
alone:

| Question | What it depends on |
|---|---|
| Which **model**? | workload class, quality bar, budget |
| Which **backend**? | self-hosted vs API vs serverless, live health, residency |
| Which **cache TTL**? | expected idle gap, generation time, prompt segment |

The third one is where the money is. Prompt caches are **model-scoped and
non-transferable**, so a router that switches models mid-conversation throws away
a cache it already paid for — and can easily cost *more* than not routing at all.

## Decision-only quick start

Repository links below follow current source, not a version-pinned release.

From the repository root, activate a virtual environment, then run:

```bash
python -m pip install -e llmrouter
python llmrouter/examples/decision_only.py
```

The [source example](https://github.com/AnshRoshan/llmrouter/blob/main/llmrouter/examples/decision_only.py) uses `Router.pure()` to recommend an
eligible model and backend for two turns in one session. `note_decision()`
records the first recommendation in local session state. When
`reused_session` is true, the next decision reused that state. A session pin
records planning intent. Cache hits and final delivery require observations
from the system that executes the request.

## Execute a request with provider credentials

```python
import asyncio
from llmrouter import Message, Router

router = Router.with_defaults(anthropic_key="sk-...", openai_key="sk-...")

async def main():
    out = await router.acomplete(
        [Message("system", "You are a support bot."), Message("user", "hi")],
        session_id="user-42",
        workload="chat",
    )
    print(out.text)
    print(router.explain())

asyncio.run(main())
```

`explain()` is not optional. Every decision reports the model, backend, workload
class, how it was inferred, the TTL chosen per segment, and the full scored
candidate list:

```
model=claude-sonnet-class backend=anthropic workload=chat(src=explicit_tag, conf=1.00) sticky=True switched=False stranded=False
  ttl: system=1h, history=5m
  claude-sonnet-class@anthropic score=+0.7164 q=0.850 cost=$0.00431 lat=900ms aff=0.80 switch=$0.00000
  gpt-mini-class@openai score=+0.7007 q=0.600 cost=$0.00121 lat=450ms aff=0.00 switch=$0.00250
  · workload=chat via explicit_tag: caller declared workload
  · mixed TTL: system=1h, history=5m
```

## The two entry paths

**Path A — declared intent.** You pass `workload="agent"`, or select a named
agent profile. Costs nothing and skips classification entirely.

```python
router = Router.with_defaults(
    anthropic_key="sk-...",
    profiles={"triage": AgentProfile("triage", WorkloadClass.AGENT)},
)
await router.acomplete(msgs, agent_profile="triage")
```

**Path B — inferred intent.** Declare nothing and the router works it out:

1. **structural rules** (~0 ms) — `tools` + a prior `tool_result` ⇒ agent;
   retrieved chunks ⇒ RAG; image block ⇒ vision; code fences ⇒ code
2. **prompt fingerprint** (~0 ms) — hashes your system prompt + tool schemas.
   Production traffic comes from a handful of distinct application prompts, so
   this turns "classify every request" into "classify every *application*". The
   second request through a given prompt is an exact, free hit.
3. **classifier hook** — only when 1 and 2 abstain, and **only on turn 1**. The
   cost is paid once and amortized over the session; per-*step* classification is
   deliberately not supported. A ready implementation ships for
   [Laya](https://github.com/NandhaKishorM/laya) — see below.
4. **default** — never fails to route; logged as `default` so it stays auditable.

### B3, implemented: a classifier family you can order

The hook ships with adapters for the whole "System 1" classifier family —
small encoder models that answer a `choice` question in one forward pass
(no generation, nothing to hallucinate, calibration trained against proper
scoring rules):

| Adapter | Backed by | Where it runs | Notes |
|---|---|---|---|
| `LayaWorkloadClassifier` | [Laya](https://github.com/NandhaKishorM/laya) (421M) **or any server on the typed-decision `/predict` contract — including Codiv-hosted Verdict** | HTTP, stdlib-only | ~33 ms; `question_key` configurable |
| `GLiClassWorkloadClassifier` | [GLiClass](https://github.com/Knowledgator/GLiClass) (ModernBERT zero-shot, the backbone family) | in-process, **optional** `pip install gliclass` | abstains cleanly if the extra is missing |
| `CallableWorkloadClassifier` | anything: SetFit, fastText, your sklearn head, a hash map | in-process | fn returns `label` or `(label, confidence)` |
| `ChainWorkloadClassifier([...])` | all of the above | in order | first non-abstention wins; a crashed link never kills the chain |

The model race, for the record: openJev-verdict-2.0 (151M, RLCD-calibrated,
~20–25 ms) reports 77.10% top-1 on `LocalLLaMA/typed-decisions` vs Laya's
76.60% at 2.8× fewer parameters — but they answer the same schema, which is
exactly why the chain is the right abstraction: **model choice becomes an
ordering decision, never a code change.**

```python
from llmrouter import (Router, ChainWorkloadClassifier,
                       GLiClassWorkloadClassifier, LayaWorkloadClassifier)

router = Router.with_ollama(classifier=ChainWorkloadClassifier([
    GLiClassWorkloadClassifier(),                                 # ~5 ms in-proc
    LayaWorkloadClassifier("http://127.0.0.1:8000/predict"),      # ~33 ms server
]))
```

Design rules every adapter honors: stdlib-only core (torch stays in the
user's process or the classifier's), a timeout, a confidence floor, and
**any** failure returns `None` — B3 abstains and the fingerprint/default
paths carry on. An upgrade, never a dependency.

## What makes it different

### 1. It scores (model, backend) pairs

Workload class and deployment class compose instead of being decided
sequentially:

```
score(model, backend) = w_q · quality
                      − w_c · cost
                      − w_l · latency
                      − w_s · switch_cost      ← cache rewrite if you leave
                      + w_a · affinity_bonus   ← reward for staying warm
```

### 2. The cache is a first-class signal — and it is *measured*

The cache lives on the provider's side, so the router parses the usage counters
out of every response (`cache_read_input_tokens` / `cached_tokens`) and folds
them into a per-session EWMA. The affinity bonus is learned, not assumed.

### 3. Session stickiness with an amortization test

Never oscillate: four legs of A→B→A→B on a 50k prefix costs **more than never
routing at all**. A one-way migration is evaluated against

```
R* = (c'·w' − c·r) / (c·r − c'·r')     # additional reads after migration
```

Each pair uses its own effective input price (including that backend's
`cost_factor`) and cache-read multiplier (r/r'). The cold-write multiplier w'
weights the candidate's recommended 1h segment tokens and 5m remainder.
The same TTL recommendation is returned if that candidate is selected. A
warm eligible prefix compares the target's cold write with the current read;
if the viable stay pair is cold, compare both first writes. Evaluate the
**inclusive** remaining request count minus the migration request against R*.
With illustrative model rates, unit backend factors and 5m writes,
Sonnet-class to Haiku-class needs **4.75 following reads** (six total requests),
while the same switch onto `gpt-mini-class` needs **2.00 following reads**
(three total). On a synthetic 50k prefix with $3/M and $1/M input, .1 read
multipliers and six total requests, staying warm costs $0.09; switching with
5m writes costs $0.0875, while all-1h writes cost $0.125 and do not amortize.
A cheaper list price or no write premium does not make migration free: a
target's warmed rate can still exceed the current model. Below a model's
cache minimum, ordinary input rates replace cached rates. With a time stamp,
the calculation freezes effective rates at that instant.

If a migration cannot pay back the modeled prefix cost within the estimated
horizon, the router stays pinned and increments a **`stranded`** counter.
This is a deterministic prefix estimate, not a whole-task or invoice claim:
following turns assume warm reads, the selected TTL is a recommendation (not
observed provider cache layout), and future expiry, rates, fresh input,
output, task-efficiency/rework, quality and actual billing can differ.
The expected turn count is a forecast, not a guarantee; loaded legacy
snapshots preserve their approximate historical turn count (see [turn
accounting in the source docs](https://github.com/AnshRoshan/llmrouter/blob/main/docs/session-turn-accounting.md)). Forced eligible-route
failover remains independent of the cost amortization lock.

### 4. TTL chosen per prompt segment

```
tools + system + retrieved  →  1h    (stable, reused every turn, survives a pause)
conversation history        →  5m    (append-only; paying 2× on it is waste)
```

The decision uses `expected_gap_s + expected_generation_s`, because Anthropic
measures the cache lifetime **from the start of the request** — a 4-minute stream
leaves only ~1 minute for the follow-up.

## Delegation: better than switching models

Mid-session model switching destroys the prompt cache. **Delegation does not.**

Following Cognition's Fusion architecture, the lead and a cheaper sidekick run as
two agents with two separate contexts and two separate warm caches. Only a
*brief* crosses the boundary, so neither prefix ever changes for the other's sake
— both stay hot for the whole session.

```python
router = Router.with_defaults(anthropic_key="sk-...", sidekick_model="gpt-mini-class")

decision = router.should_delegate(request, task="apply the patch")
if decision.should_delegate:
    result = await router.adelegate(decision.brief, lead_session_id="user-42")
```

### Route on task phase, not difficulty

Difficulty is not a property of the prompt — it's a property of the
investigation. "Fix xyz bug" may be a one-liner or a rearchitecture, and you
cannot know until you've read the code. **Phase is observable** from the
tool-call history:

| Phase | Delegable? | Turn share (FrontierCode) |
|---|---|---|
| Plan | **no** — lead only | 32% |
| Setup | yes | 34% |
| Implement | yes | 5% |
| Debug | configurable | 17% |
| Validate | yes | 9% |

The non-obvious rule, from Cognition: **exploration that shapes the plan must
stay with the lead.** A weaker model may not judge what information matters, and
delegating it starves the lead's context — which the lead needs in its own cache
to plan well. So `PLAN` is never delegable, and `infer_phase` falls back to
`PLAN`, making the default the conservative one.

A stronger sidekick earns more latitude — terser briefs and permission to push
back, which catches mistakes in the lead's plan. A weaker one gets prescriptive
briefs and no opinion.

### Cost belongs to the pair, not the model

Cognition measured that a sidekick costing **275% more per token** made the
system **2% cheaper**, because stronger sidekicks need fewer attempts and
generate fewer review rounds. A price registry keyed by model cannot express
this, so `PairRegistry` sits on top of it:

```python
router.pairs.record_outcome("claude-sonnet-class", "gpt-mini-class",
                            cost=1.20, score=60.0)
router.pairs.best_by_price_per_task()   # → the cheapest pair, by measurement
```

**Evaluate on price per task, not price per token.** This is not just reporting —
measured pair rework feeds back into the scorer, so a model that needs three
attempts stops getting picked.

Two things make that loop actually close:

- **`adelegate` runs on the model you configured.** A delegated task is pinned to
  `sidekick_model` (via a restricted internal agent profile, so it still passes
  through hard constraints, health checks, and failover). It does *not* silently
  route to whatever scores highest — that would defeat the entire point of
  delegation. The pin is a property, so it holds whether you pass `sidekick_model`
  to `Router(...)` or set `router.sidekick_model = ...` afterwards; setting it to
  `None` removes it, and an unknown model raises `ConfigurationError`.
- **`adelegate` auto-records the outcome.** After each delegated run it folds the
  provider's real usage counters and the attempt count back into the pair
  profile. A sidekick that needed a failover (2 attempts) raises its
  `effective_sidekick_multiplier`, and the *next* decision sees it. No manual
  `record_outcome` call required — though you can still call it to inject your own
  measurements (`cost`, `score`, `attempts`, `rework_factor`).

You can also set the factors directly on a price card when you have your own
measurements:

```python
from dataclasses import replace
from llmrouter import PriceCard

router.prices.register(replace(
    router.prices.require("gpt-mini-class"),
    token_efficiency=1.4,   # needs 40% more tokens per unit of work
    rework_factor=1.8,      # output usually needs a correction pass
))
# effective cost per task = sticker × token_efficiency × rework_factor  → 2.52×
```

`token_efficiency` and `rework_factor` default to `1.0`, so nothing changes until
you calibrate them on your own traffic. Pass `lead_model=` to `Router` to have
pair profiles scale the sidekick's cost during scoring.

## Pure decision mode

The decision layer has **zero dependencies** and does no I/O, so you can use it
to drive your own HTTP client, or in a cold-start-sensitive path:

```python
from llmrouter import Message, RoutingRequest

decision = router.decide(RoutingRequest(
    messages=(Message("user", "hi"),), session_id="user-42",
))
decision.model_id, decision.backend_id, decision.ttl_by_segment
```

## The CLI: `explain` / `calibrate` / `eval` / `train` / `serve` / `trace`

A router you cannot interrogate is a router you cannot trust. The CLI runs the
default pure decision layer — no keys or upstream calls for these examples:

```bash
python -m llmrouter explain --system "You are a support bot" --prompt "hi"
python -m llmrouter eval --data cases.jsonl --ci --quality-floor 0.75
python -m llmrouter calibrate --data cases.jsonl --target-strong-pct 0.5
python -m llmrouter train --data feedback.jsonl --out quality.json
python -m llmrouter serve --port 8787   # HTTP decide-sidecar for your gateway
```

- **`explain`** routes one prompt and prints the full auditable decision —
  candidates, scores, TTL choices, and the reason the workload class was chosen.
- **`eval`** runs a JSONL case file (`{"text": ..., "workload": ...}` per line,
  optionally `expected_model` for a misroute audit) and reports routing mix,
  estimated cost vs the frontier-only baseline, best-selection rate,
  per-workload quality, robustness on perturbation pairs, and decision
  latency. Cases can assert `expected_tier` (`strong`/`mid`/`weak` — the
  quality-prior rank), `expected_workload` (tests the classifier ladder),
  `expected_backend` / `expected_candidate_pairs` (exact model/backend pairs),
  `expect_reused_session` / `expect_switch` (affinity on session sequences),
  and `pair_id`+`perturbed` (surface perturbations must not flip the pick).
  With `--ci` it **exits non-zero** when estimated quality drops below the floor, cases
  become unroutable, any assertion fails, or the decision p50 exceeds 10 ms —
  the CI fixture gate for routing changes. `--baseline report.json` adds the
  **drift gate**: quality, selection rate, savings, and violation counts must
  not regress against a committed report (`--write-baseline` accepts an
  intentional change). The source repository includes a versioned engine-contract suite in
  [`eval/v0/`](https://github.com/AnshRoshan/llmrouter/blob/main/llmrouter/eval/v0/README.md) — 37 default-config cases + 12
  learned-checkpoint cases, both parity-checked and gated in CI.
- **`calibrate`** sweeps the quality floor (`Weights.min_quality`, the router's
  operating point) and reports the value that achieves your target strong-model
  share — the RouteLLM `calibrate_threshold` pattern, generalized past two
  models.

## Hard constraints and budget pacing

The decision layer enforces what the caller declares, before any call is made:

```python
from llmrouter import Constraints, Message, RoutingRequest

req = RoutingRequest(
    messages=[Message("user", "hi")],
    constraints=Constraints(
        max_cost_usd=0.01,            # per-turn cap: cheapest violator wins if nothing fits
        budget_remaining_usd=5.00,    # pacing: projected session spend over budget is penalized
        residency_tags=frozenset({"eu"}),   # fail closed — no compliant model, no call
    ),
)
```

Prompts are also validated against each candidate's **context window before
calling** (with headroom reserved for the response), so a too-big request routes
to a model that can actually serve it instead of failing at the provider.

## Rule F: cache-invalidating drift

A provider's cache key covers more than the prefix text — tool schemas, image
usage, thinking/effort settings. If those change **within a live session**, the
cache is gone and raising `thinking.effort` on the same model invalidates it as
thoroughly as switching models. The router fingerprints those fields per
session; when they drift, every candidate is scored cold for that turn (no
affinity bonus, no switch-cost asymmetry), and a reason says so. Escalating by
changing an invalidating field is therefore priced honestly.

## Circuit breaker: recovery through a canary

After `allowed` consecutive failures the circuit opens with exponential
backoff. When the backoff elapses the backend is **half-open**: exactly one
probe request is admitted, and full recovery waits for it to succeed. A failed
probe re-opens the circuit and revokes the slot. The canary is a real request
that was going out anyway — there is no health-check call to the provider.

## Self-hosted and mixed deployments

Register your own backends. `cost_factor` is your marginal cost relative to list
price; `capacity_rps` makes the router shed load rather than queue into a
cascade.

```python
from llmrouter import BackendSpec, DeploymentClass, SELF_HOSTED_CACHE, PriceCard

router.prices.register(PriceCard(
    "llama-70b-local", 0.0, 0.0, SELF_HOSTED_CACHE,
    quality_prior={"chat": 0.72, "code": 0.68},
))
router.backends.register(BackendSpec(
    "vllm-gpu-0", DeploymentClass.SELF_HOSTED,
    models=("llama-70b-local",), base_url="http://gpu-0:8000",
    priority=0, timeout_s=8.0, capacity_rps=40, cost_factor=0.0,
))
```

Keep local timeouts aggressive. A 10× spike that saturates a GPU times
everything out and cascades the whole lot to the cloud at ~100× the cost.

## Observability

### Where your data lives

Local only — nothing is pushed anywhere unless you ship the file yourself.
Pass `--trace trace.jsonl` (or `Router(trace=TraceSink(...))`) and the recorder
appends to that one file on your disk; skip it and nothing is written (the
in-memory `stats()` snapshot still works). Committed eval artifacts live in
`eval/v0/` in the repo; durable session state goes where you point `--state`.
That is the whole map.

**Storage format**: append-only JSONL — the same choice Stripe and GitHub make
for audit logs, because nested events (candidates, TTL maps, reasons) don't
flatten into CSV and schemas evolve. Raw JSONL costs ~1 KB per turn, but the
repeated keys compress 8–12x, so the sink rotates size-based (default 32 MB)
and gzips every closed segment (`trace.1.jsonl.gz` … `trace.N.jsonl.gz`,
oldest dropped): ~120–180 bytes/event effective — *smaller than CSV* while
keeping the full schema. CSV remains an export format for spreadsheets
(`llmrouter trace export`).

### The trace

Pass a `TraceSink` and recorded decisions, usage reports, and feedback judgements
are appended to one JSONL flight recorder — audit log and training corpus in the
same file (`llmrouter train` reads it directly):

```python
from llmrouter import Router, TraceSink
router = Router.pure(trace=TraceSink("trace.jsonl"))
```

Each row carries `schema: llmrouter-trace-v1`, a timestamp, and an event
discriminator (`decision` | `usage` | `feedback`). Decision rows record the
selected pair and its estimates, reasons and session metadata; they are not
the complete `Decision.to_payload` candidate list. The TypeScript sidecar
writes compatible JSONL records. A failing sink degrades to
one stderr warning; it never breaks routing. On the sidecar:
`llmrouter serve --trace trace.jsonl`, with `--trace-max-mb` / `--trace-files`
(rotation), `--trace-sample N` (trace every Nth decision; usage/feedback are
always recorded) and `--trace-redact` (sha256 the prompt text — privacy at the
cost of trainability).

### Inspecting it: four ways

```bash
llmrouter trace summarize trace.jsonl      # mix, hit rate, cost, p50/p95, top reasons
llmrouter trace tail trace.jsonl --follow  # live stream
llmrouter trace show trace.jsonl --request-id gw-42
llmrouter trace export trace.jsonl --out decisions.csv    # spreadsheet rows
llmrouter trace report trace.jsonl --html report.html --open   # visual dashboard
```

The sidecar adds two live surfaces: **`GET /ui`** — a server-rendered HTML
dashboard of `stats()` that refreshes every 5 seconds, zero JS — and
**`GET /metrics`** — Prometheus text exposition (`llmrouter_decisions_total`,
`llmrouter_cost_usd_total`, `llmrouter_cache_hit_rate`,
`llmrouter_backend_circuit_open`, …), so Grafana or any scraper picks it up
with a plain HTTP check. `/stats.cost_estimate` is a process-local modeled
subtotal with priced/unpriced coverage and a nullable amount. The legacy
numeric field remains for compatibility, not as evidence of measured zero.
The cost metric is absent until a price is available; use the coverage
metrics and the gateway's actual billing records. Gateway correlation: `POST /decide` accepts an
optional top-level `"request_id"` on a single request, echoed in its
successful decision trace row (if retained after sampling) and back as an
`X-Request-Id` header. Batch items may carry their own IDs. A sampled or failed
decision can have no decision row; previous-turn usage must not inherit the
current decision's ID.

Raw traces can contain prompt text, free-form reasons, and session/client
identifiers. `--trace-redact` hashes the text field only, at the cost of
trainability; it is not blanket PII or credential redaction. Set restrictive
file permissions and retention, use non-sensitive opaque IDs, and never
place provider credentials in a decision payload.

```python
router.stats()
# {'decisions': 1204, 'estimated_cost_usd': 3.41, 'misroutes': 2,
#  'sessions': {'sessions': 88.0, 'switched': 3.0, 'stranded': 11.0,
#               'avg_hit_rate': 0.87},
#  'backends': {...}, 'fingerprints': 7, 'volatile_clients': []}
```

`volatile_clients` flags callers whose prompts embed a timestamp or request id —
they generate unbounded distinct fingerprints, so their cache never hits. That
warning is a cache-hit-rate bug report for *their* prompts.

The metric that matters most: **cache hit rate broken down by routing decision**.
If the hit rate for pinned sessions is not materially higher than for the rest,
the affinity logic is not working. `stats()["sessions"]["hit_rate_by_source"]`
breaks it down by how the workload class was learned.

## Learned quality: `train` closes the loop

The price-card `quality_prior` is a placeholder until you measure your own
traffic. `llmrouter train` fits one logistic head per model from feedback
JSONL (pointwise `{"text","model","outcome"}` or pairwise
`{"text","model_a","model_b","winner"}` — including the rows
`router.export_feedback()` writes from `report_feedback`) and emits a frozen
checkpoint:

```python
from llmrouter import Router, QualityModel
router = Router.with_defaults(anthropic_key=..., quality_model=QualityModel.load("quality.json"))
```

**Attribute feedback to the decision being judged.** For immediate feedback,
`router.report_feedback("session-a", misrouted=False)` labels the latest
decision when its explicit session ID matches. If another request has run,
supply the original SDK request and its matching decision instead:

```python
decision = router.decide(request)  # request.session_id == "session-a"
# Later, after other requests:
router.report_feedback("session-a", misrouted=False, request=request, decision=decision)
```

The caller is responsible for matching the exact turn; an explicit session ID
alone is not a turn ID. An uncorrelated report still counts toward the aggregate
misroute statistic when applicable but produces no training or feedback trace
row. This intentionally replaces the old fallback to an unrelated last request.
The router keeps no additional per-session prompt history. A decision label
is not a receipt for actual provider delivery. This is the Python SDK's offline
training path, not an HTTP session or gateway authorization API.

**Keep related judgments on one side of the split.** By default `train` holds
out a share of each model's rows, so a repeated or paired judgment can stand on
both sides and flatter `eval acc`. Give each row an opaque dataset group ID
(`"group": "g17"`, no customer data) and hold out whole groups instead:

```bash
python -m llmrouter train --data feedback.jsonl --out quality.json --group-holdout --holdout 0.2
```

`--seed` picks the groups, whatever the order of the rows, and every head holds
out the same ones; both samples of a pairwise row share its group. Only training
rows count for a head's `samples` and for `--min-samples`, so held-out rows never
raise the trust in a head, and a model with too few training rows keeps its
prior. The report counts rows and groups on both sides; `eval acc` is `n/a` for a
model without held-out rows. A row without a group, or a split with an empty
side, is an error. The checkpoint format does not change. The groups are only as
disjoint as you label them, and a group-disjoint `eval acc` is no evidence of
calibrated probabilities or of answer quality in production.

The blend is `quality = clamp(prior + λ·(b + w·x))` with `λ = n/(n+k)`:
a model with no feedback behaves exactly like before; the learned delta only
talks as loudly as its sample count earns. The feature vector is 17 bounded
numbers derived from the request shape — the inference is 17 multiply-adds,
so it stays inside the zero-dependency cold-path rule. The Node engine loads
checkpoints; `scripts/parity.mjs` checks covered fixture decisions. Historical
quality-v1 feature semantics differ between Python and Node on Unicode and
structured input. Retrain with `llmrouter train --portable` for a versioned v2
checkpoint with shared feature encoding. See [compatibility, training, and
migration guidance in the source docs](https://github.com/AnshRoshan/llmrouter/blob/main/docs/portable-quality.md); no existing checkpoint or
session state is silently converted. Real-provider quality and universal
runtime equivalence are not established.

## Streaming

`router.astream(...)` is the twin of `acomplete()`: it yields `StreamChunk`s —
text deltas, then a final chunk carrying the `Completion` with the provider's
real usage counters, so session affinity and the learning loop work on the
stream path. Failover is honest about the boundary: an upstream failure is
retried on the next backend **only while nothing has reached the caller**; a
break after the first token raises instead of duplicating rendered text.

## Durable state

All learned state — session pins and hit-rate EWMAs, circuit health, prompt
fingerprints, (lead, sidekick) pair economics — fits in one JSON snapshot:

```python
from llmrouter import Router, FileStateStore
router = Router.with_defaults(..., state_store=FileStateStore("state.json"))
# autosaves every 25 decisions; rebases TTLs on restore; router.save_state()
# on shutdown
```

Without it, a restart converts a warm cache into a cold one the router thinks
is cold. The format (`llmrouter-state-v1`) is shared with the Node engine and covered
restore fixtures. Format compatibility is not concurrent shared-file safety.
Use one writer per state file and separately manage shared state and session
identity across workers.

## The decide-sidecar (`serve`)

Running your own gateway (LiteLLM, Bifrost, Envoy, your proxy)? Point it at
`llmrouter serve`: `POST /decide` with a routing-request JSON body answers the
full Decision (pair, TTLs, candidate scores, reasons); `GET /stats` and
`GET /healthz` complete the surface. Binds localhost by default, `--token` for
bearer auth, `--state` to keep affinity durable, `--trace` for the JSONL
flight recorder. The gateway owns execution, provider credentials, retries,
rate limits, policy and billing. A following request's `observed_usage` feeds
the prior completed turn's provider counters back into the learned hit rate,
only when the previous selected pair actually served the known serialized
session. Do not submit usage for failed, ambiguous or speculative decisions,
or retransmit observations after an ambiguous HTTP retry; v1 feedback is not
retry-idempotent. A usage trace price is
modeled from configured price cards, not a billed amount.

## The laptop is a backend: Ollama and self-hosted fleets

`Router.with_ollama()` puts your local models and the cloud on **one score
line**. Model discovery happens at build time (`GET /api/tags`); the decision
layer stays pure and offline.

```python
router = Router.with_ollama(
    openai_key="sk-...",                    # mix cloud capacity in (optional)
    per_model={"qwen2.5-coder:32b": {"quality": 0.86, "supports_tools": True,
                                     "tokens_per_sec": 9.0, "gpu_cost_per_hr": 1.80}},
)
```

The economics are honest, not "local is free": each model gets a price card
whose $/MTok is derived from the GPU's hourly rent and its decode throughput
($0.35/hr at 35 tok/s → $2.78/MTok output — cheaper than gpt-mini's $3; a
$1.80/hr box at 140 tok/s → $3.57, and it loses). Prefill is priced 6× cheaper
than decode, matching how the hardware actually behaves.

Operational rules baked in: an **8-second timeout** (a saturated GPU that
queues is the cascade trap — everything tips to cloud at 100× the cost at
once), `capacity_rps` shedding, and the normal circuit breaker — when the
laptop saturates, traffic fails over to the API automatically, and drains
back when it recovers. A text-only local model is *excluded* from vision
traffic by the hard constraints, not merely scored low. vLLM/SGLang learn
hit rates properly (`cached_tokens` counters); Ollama's OpenAI shim reports
no cache counters, so those sessions lean on the workload priors.

## Other runtimes

The decision engine is also available for Node.js: [`npm/llmrouter` source](https://github.com/AnshRoshan/llmrouter/tree/main/npm/llmrouter)
(`npm install llmprism`) is a zero-dependency TypeScript port of this package's
decision layer — shared price cards, formulas and parity checks for covered
fixtures, not a guarantee of identical decisions for all requests or states.
The documentation site in [`website/` source](https://github.com/AnshRoshan/llmrouter/tree/main/website) covers
both packages side by side.

## Development

```bash
pip install -e ".[dev]"
pytest            # run the current Python suite
```

## Caveats

- **Prices go stale.** The bundled `$/token` figures are illustrative starting
  points — override them with your contracted rates. The *cache multipliers*
  (1.25× / 2.0× / 0.1×, and OpenAI's no-write-premium) were verified against
  primary docs on 2026-09-12, re-checked 2026-10-25
  (see `../research/11-market-landscape-2026.md`).
- **Quality priors are placeholders.** Calibrate them on your own traffic; the
  bundled numbers are not benchmarks.
- **The session store is in-process.** Distributed state and synchronized
  multi-worker routing require an external integration; a shared snapshot file
  is not a distributed coordinator.
- **TTLs do not translate across providers.** A `cache_control` ttl is dropped
  toward OpenAI, which has its own `prompt_cache_options`. The TTL decision is
  backend-specific.

### The 2026 cache-price matrix

The bundled cards now encode the cache-economics leaders — DeepSeek (cache
hits ~30× under misses), Gemini (90% off implicit cache, 2,048-token floor),
Kimi (~80% off) — plus an `OPENAI_CACHE_WRITE` semantic for GPT-5.6-era
three-bucket billing. DeepSeek's card also carries **peak/off-peak billing**:
half-price input outside 01:00-04:00 and 06:00-10:00 UTC Mon-Fri. The
multiplier only applies when the caller stamps `at_utc` on `decide()` —
without it you get list price, never a silent discount:

```python
from datetime import datetime, timezone
router.decide(req, at_utc=datetime.now(timezone.utc))
```

One-constructor wiring (all three speak the OpenAI wire format; Gemini via
Google's compatibility layer):

```python
from llmrouter import Router

router = Router.with_deepseek(deepseek_key="sk-...",
                              openai_key="sk-...")   # any mix of keys
# or wire the backend yourself for a decision-only router:
#   Router.pure().backends.register(BackendSpec(
#       "deepseek", base_url="https://api.deepseek.com/v1",
#       models=("deepseek-class",), priority=2))
```

### Security posture

The LiteLLM CVE record (42 advisories, two supply-chain compromises) and
Bifrost's CVE-2026-90898 define what an LLM gateway must NOT do; see
`../research/12-security-posture.md` for the mapping. In short: zero runtime
dependencies, no eval/templates/plugin-loading, loopback-only by default
(non-loopback binds without a token are refused), constant-time bearer auth,
and body/batch/concurrency caps. Do not put provider
keys, secrets or sensitive identifiers in prompts, routing payloads, or raw
trace fields; the optional trace text hash is not comprehensive redaction.

## License

Apache-2.0
