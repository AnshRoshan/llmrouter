# Opt-in trusted SDK latency snapshot

> **Source-checkout feature.** The published Python 0.6.0 release predates
> this API. Build/install the current source for either runtime before
> using the examples; do not assume the npm 0.3.0 package includes this API.

The current sidecar's backend health is local. Two models at one backend can
inherit the same EWMA latency, even when their real execution times differ;
`p99_latency_ms` is a decayed observed maximum, not a measured quantile. The
decision-only router cannot observe an external gateway's load by itself.

This first partial [#122](https://github.com/AnshRoshan/llmrouter/issues/122)
slice adds a **trusted in-process detached preview** with bounded,
request-bound, exact-pair **successful completed-attempt end-to-end p50**
observations. It does not add an HTTP endpoint, wire field, gateway adapter,
health ingestion API, cache-locality credit, queue scheduler, retry or SLO
enforcement. The current CLI, HTTP and SDK paths, session behavior, defaults
and public package dependencies are unchanged.

## Trusted caller contract

Use the existing canonical-v2 detached request and validated session copy from
the [private coordinator](detached-affinity-scoring.md), including a nonempty
explicit exact-pair allowlist and compatible engine identity. The authenticated
host independently obtains the observations, verifies trust/source/epoch and
scope, ensures the measurements belong to a comparable request cohort, creates
a new opaque request-frame reference per logical request, and binds the expected
context below to the actual private coordinator session key. These fields are
not authentication. Do not derive the expected context from the observation,
accept it from untrusted request JSON, or expose this method to clients.

Python (inside a trusted coordinator's selector, with `scoped_req` and
`session` already prepared):

```python
context = {
    "session_key": scoped_req.sticky_key(),  # private sid:aff2:... key
    "scope_ref": "a" * 64,  # fixture only: host-owned opaque scope reference
    "frame_ref": "b" * 64,  # fixture only: unique host-owned request nonce
    "source_ref": "fixture-host",
    "source_epoch": "epoch-1",
    "cohort_ref": "fixture-buffered-chat",
    "max_age_ms": 1000,
    "max_window_ms": 10000,
    "min_samples": 3,
}
signals = {
    "version": 1,
    "metric": "successful_completed_exact_pair_attempt_p50_ms",
    "scope_ref": "a" * 64,
    "frame_ref": "b" * 64,
    "source_ref": "fixture-host",
    "source_epoch": "epoch-1",
    "cohort_ref": "fixture-buffered-chat",
    "window_start_ms": 99000,
    "window_end_ms": 99500,
    "accepted_at_ms": 99900,
    "rows": [
        {"model_id": "a-model", "backend_id": "shared",
         "sample_count": 10, "p50_ms": 1500},
        {"model_id": "b-model", "backend_id": "shared",
         "sample_count": 10, "p50_ms": 100},
    ],
}
choice = engine.decide_detached_with_latency(
    scoped_req, session, context, signals, now=100.0
)
```

Node uses the identical snake_case context/observation shape:

```ts
const choice = engine.decideDetachedWithLatency(scopedReq, session, context, signals, 100.0);
```

Here the host independently authorized only `a-model@shared` and
`b-model@shared`. The fabricated source/frame values are examples, not a real
trust protocol. Callers use a separate private scope per tenant, do not send raw
tenant/session IDs, prompt text or provider/cache keys in observations, and
keep the request/fleet/health state stable during synchronous scoring (the same
contract as ordinary detached preview). The new method binds the expected
context's private session key to the request, then matches the separate
scope/frame/source/epoch/cohort references in the observation. The trusted host
must ensure frame uniqueness, source authenticity and clock-domain mapping.
There is no persisted replay detector or new network authorization. Repeating a
pure preview neither records state nor refreshes measurement age.

## Eligibility, time and coverage

- Validate the independently supplied request's exact configured pairs first.
  Snapshot rows can only refer to those exact pairs, never authorize a route or
  construct a cross-product. The usual model/capability constraints, local
  circuit, saturation and half-open gates, budget behavior and final sticky or
  migration selection remain in force.
- All rows represent one comparable window of successful completed **single
  exact-pair attempts**. Use the same latency boundary/units and host-attested
  comparable workload, output/streaming shape and measurement window. Do not
  attribute a multi-route retry task's aggregate latency to one pair. A success
  sample has selection bias, sample count is not statistical confidence, and
  neither a p50 nor a freshness check establishes p95/p99 or a hard SLO.
- Pass `now` independently using the **same monotonic seconds domain as the
  detached session and backend-health clock**. Only the observation check
  converts `floor(now * 1000)` to integer milliseconds. The actual session /
  health decision receives the original seconds value. Trusted host-mapped
  window and acceptance times are bounded safe integers with
  start < end <= accepted <= nowMs. Age is nowMs minus **window end**, not
  acceptance or fetch time; age >= maxAge is expired. Do not treat unknown
  remote clock mapping as a fresh sample.
- Version 1 caps rows at 16 independently of the request's pool size; a larger
  authorized pool remains intact and uses the unchanged detached baseline.
  Require plain records with exact fields, unique exact pairs (symbolic model/
  backend IDs 1–256 Unicode scalar values, no lone surrogates), bounded scope
  and frame references (64 lower-hex), source/epoch/cohort labels (1–64 safe
  ASCII), and safe nonnegative integer milliseconds/counts. Window/age policy
  is operator-bounded 1–60,000 ms; p50 0–3,600,000 ms, sample count 0–1,000,000
  and minSamples >= 1. Known zero p50 with adequate positive samples is not
  missing. Null p50 is unknown, zero samples cannot assert a numeric p50.
- Supplied malformed, conflicting/duplicate, wrong-context, future, unsupported
  or out-of-pool rows reject the enrichment before scoring. Never silently
  accept a malformed row because another was usable or the snapshot is stale.
  With no signal (`None` / `null` / `undefined` in Node), valid expired or missing/unknown/undersampled
  rows, or a larger authorized cohort, the **whole decision equals the original
  detached preview** at the same clock. Do not mix measured p50 for one pair with
  static estimates for its competitors, even if some allowed pairs later fail
  hard constraints. No state is imported from observations.

## What changes when complete fresh evidence is supplied?

The existing score uses the supplied per-pair measured p50 **instead of** its
entire old latency estimate (EWMA/model prior + queue + cold-start risk).
Adding queue or cold-start again to observed end-to-end latency would count
it twice. Candidate reasons identify applied enrichment only as
`latency_source=trusted_attempt_p50`; scope/source/frame values are not
returned. The result is the normal private SDK `Decision`, with the usual
private session-key provenance; do not expose it directly to untrusted clients.
No session turns, pin, provider cache, EWMA, health, capacity, decisions, usage,
or trace/cost counters are changed. Health admission is still checked before
ranking; a faster measurement cannot admit a saturated or unavailable route.

The common [hand fixture](../llmrouter/tests/fixtures/pair-latency-v1.json)
models equal prices and quality, with static A=100 ms/B=800 ms. Both actual
SDKs select A initially, select B for invented fresh A=1500/B=100 ms, and
return to the exact baseline at the freshness boundary (or on missing
coverage). Both models share a backend in this example, so a backend-only
EWMA cannot discriminate the measured pairs. Same-model backend stickiness
can still select A even if measured B ranks first; the cross-model migration
lock and budget fallback also remain unchanged. Report actual selected pair,
not merely ranking. These examples prove decision behavior, not real latency,
production savings, guaranteed SLO or billing. Positive cache-locality input
requires a separately verified rendered-prefix serving seam (#122/#164);
explicit SLO/capability policies belong to #120.


## Offline declared timing reduction

A source-checkout-only helper can produce the existing v1 snapshot shape from
**separately pinned local declarations**. It is not a measurement collector
or trust protocol. The host must independently own the authorized pair grant,
configuration-generation digest, scope/frame/source/epoch/cohort, mapped
monotonic clock identifier and exact window/policy. The timing declaration
binds to those exact expected bytes, repeats the bindings and declares its
evidence as `synthetic` or `operator_declared`. Neither SHA-256 pin proves
authenticity or that the measurements really describe a comparable workload.
The private coordinator session key never belongs in these files.

Run this invented fixture from checkout root, using only the Python standard
library (no install, API keys, network or providers):

```sh
python llmrouter/scripts/reduce_attempt_latency.py \
  --expected llmrouter/tests/fixtures/attempt-latency-expected.synthetic.json \
  --expected-sha256 edead054f177306d47f541e8d5baaf3b01ee92ef9d0a0ca2d257937d3f547009 \
  --timings llmrouter/tests/fixtures/attempt-latency-timings.synthetic.json \
  --timings-sha256 2c911a526657dc397f9f64c0f5d0f2ae47a640d8c8f52d6fb98608946cd6669c \
  --now-ms 100000
```

The helper requires the `single_physical_exact_pair_attempt_end_to_end`
measurement boundary. Each row is one physical attempt at the declared exact
model/backend pair, with source/epoch-local opaque attempt reference, mapped
integer completion milliseconds inside the half-open window [start,end),
duration milliseconds or null, and outcome `succeeded`, `failed` or
`unknown`. Map the completion clock independently and floor elapsed
milliseconds **after** measuring the actual duration, not by subtracting
separately rounded or unrelated wall clocks. An attempt may start before the
window; its completion determines membership. Do not pass cumulative fallback,
logical-request final delivery, TTFT or queue-only times. The helper rejects
out-of-window, out-of-grant, wrong-context or contradictory records even if
the window is already expired; an exact repeated normalized record in the
same input counts once. This is batch-local deduplication, not durable replay
protection across runs.

Only successful attempts with known integer durations contribute to the
sample count and p50. The nearest-rank p50 is sorted index
`(sample_count - 1) // 2` (lower middle for even counts), matching the existing
[actual LiteLLM timing witness](../integrations/litellm/tests/test_latency_timing.py).
Failed attempts, unknown outcomes and successes with unknown duration are
counted separately. Numeric zero is real evidence of an observed duration;
no known successes gives null p50. The fixture's four known successes per
pair yield A=1500/B=100 ms; failed/unknown records and one identical
replay do not influence either p50.

The report contains per-pair diagnostics, input digests, distinct attempt and
replay counts, baseline reasons, and an existing v1 `snapshot` only when every
authorized pair has sufficient known-success coverage, the pool has at most
16 pairs, and window age is below the expected limit. Exit 0 means complete
declared coverage, exit 3 means baseline (`snapshot: null`, not a reduced
grant), exit 2 means invalid input with no JSON output. At `--now-ms 100500`
the same fixture is expired; acceptance time cannot refresh window age.
Incomplete and over-cap grants likewise retain the full original host
authorization, with no measured/static mix. Input files are capped at 1 MiB
each, grants and attempts at 4096 records, and exact fields and duplicate
decoded JSON keys are checked. Keep reports local: they contain symbolic pair
IDs and opaque binding references; do not embed raw credentials, prompts,
provider keys or session identifiers in those labels.

### Optional declared-attempt deadline diagnostic

A successful-attempt p50 is conditional on known-duration successes: it does
not describe how often attempts succeed promptly, and the minimum sample
floor is not a reliability measure. To inspect this gap, append
`--deadline-ms 250` to the preceding command. The optional
`deadline_diagnostics` is separate from the snapshot and does not change
eligibility, coverage, freshness, p50, scoring, status or exit code.

For each independently declared exact pair, the denominator is **all unique
physical attempts declared in this validated batch**, after deduplication,
not just known-duration successes:

- Known timely success: succeeded with known elapsed milliseconds at or
  below the threshold (inclusive, using the declared floored integer
  duration).
- Known not timely success: failed at any duration, or any outcome with a
  known duration greater than the threshold. An unknown outcome that is
  already late cannot be a timely success.
- Unknown timely success: neither of the preceding cases, such as success
  with missing duration, or unknown outcome at an otherwise timely duration
  or no duration.

The lower possible timely-success count is the known timely-success count;
the upper adds all unknowns. Each fraction is an exact
`{"numerator": count, "denominator": declared_unique_attempt_count}` object,
not a rounded percentage. An empty/missing pair has zero declared attempts
and null fractions, not 0% timely success. The threshold is an integer
0–3,600,000 ms. Counts and fractions describe the reported finite cohort,
including historical expired/undersampled batches with no valid snapshot;
they neither refresh data nor make unknown or unrecorded attempts observed.

For example, in an invented ten-attempt cohort for each pair, A has three
100 ms successes, six failures and one unknown outcome with duration 200 ms;
B has nine 240 ms successes and one failure. A's p50 is faster (100 vs
240 ms), yet its possible timely-success fraction at 250 ms is only
3/10–4/10, versus B's 9/10–9/10. This arithmetic is not a confidence
interval, population estimate, production reliability claim, task completion
rate or customer SLO. The input may omit attempts, and the host must establish
its own evidence completeness and comparability; no route recommendation can
be inferred or automatically enforced by the diagnostic.

A trusted host would still have to independently verify the original trust
and current request/session context, bind its actual eligible grant, and pass
only the snapshot to the already existing detached SDK method with its own
current mapped clock. A prior complete snapshot may expire before consumption;
the SDK independently rechecks age. Nothing here changes routing or gateway
policy, accepts a client-provided grant, claims production latency or
automatically enables enrichment. There is no network-facing ingestion,
collector, automatic decision or native gateway enforcement.

## Verify locally

```sh
# from checkout root, Python dev install and Node build as in CONTRIBUTING.md
python -m pytest -q llmrouter/tests/test_pair_latency.py llmrouter/tests/test_attempt_latency_reducer.py
cd npm/llmrouter && npm run build && node --test test/pair-latency.test.mjs
cd ../.. && python llmrouter/scripts/pair_latency_parity.py
```

This checks actual Python and compiled Node SDK selection/candidate fields
against common independently specified numeric anchors and fixed-clock parity,
including invalid metadata, expiry, absent coverage, known zero, authorized
pair limits, health gates, stickiness and no live learning. The parity script also feeds actual reducer CLI output through both detached SDKs, checking fresh, aged-in-SDK, expired-at-reduction and incomplete coverage against the exact unchanged baseline. Browser engine
assets are regenerated solely to keep the existing build freshness contract;
the playground itself does not supply trusted snapshots.
