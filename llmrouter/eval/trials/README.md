# Replay a quota reset, offline

Should a session return to its preferred route after its quota resets, or stay on the fallback? From a **source checkout** with Python 3.10+, run:

```sh
python llmrouter/eval/trials/quota_replay.py
python llmrouter/eval/trials/quota_replay.py --json
```

No installation, model keys, network calls or running gateway. Each arm executes one five-turn conversation against an independent copy of the same virtual provider. Turn 3's first attempt on A fails; B serves the retry. Turn 4 starts with only B known eligible. A's reset becomes visible **before** turn 5 selection. Both arms serve all five turns:

| Fixed tariff (units per served A/B turn) | Switch back | Stay sticky |
| --- | ---: | ---: |
| Reference (0/2) | 4 | 6 |
| Equal-price (2/2) | 10 | 10 |
| Expensive primary (3/2) | 13 | 12 |

The reference arm results are checked against the [contributed expected ledger](../../tests/fixtures/five-turn-reset-v1.json) **after** simulation. The simulator never receives expected selected/served routes, success, or costs from that ledger. Only synthetic rates and scheduled virtual events from the [workload](five-turn-workload.json) drive these results. The JSON report records each turn's eligible routes, first selection, ordered attempts and simulated outcomes, raw cost, served route and success, plus coverage and totals. Its `workloadDeclaration` embeds the exact validated input version, ID, ordered routes, turn count, events and tariffs, so the simulated observations can be reproduced without finding the original manifest. A session with a failed turn has no cost per successful task, even when some attempts cost zero.

## Make a different workload

Copy the workload and edit its ordered route IDs (first is preferred), turn count, events, and named tariffs. A turn is an opaque request: these policies do not inspect natural-language prompts. `switch_back` always tries the highest-ranked known-eligible route first; `sticky` first tries the last successfully serving route if still known eligible. On rejection each tries the remaining candidates in preference order, once per route. A quota event makes a route unavailable starting on that turn until reset; the policy learns of the rejection only upon attempt. Reset signals are explicitly visible to both policies. Events for the same route on the same turn are rejected as ambiguous.

Each tariff must specify known nonnegative integer costs for every successful route and every rejected attempt (`rejection`); unknown prices are refused rather than treated as free. A turn with no known eligible routes has no attempts, zero **fixture** cost and an unsuccessful outcome. For the five-turn example, rejections are explicitly priced at zero.

```sh
python llmrouter/eval/trials/quota_replay.py --workload my-workload.json --json
python llmrouter/eval/trials/quota_replay.py --workload my-workload.json --expect my-independent-ledger.json --json
```

With a custom workload the oracle comparison is opt-in. The expected-ledger format is illustrated by the contributed fixture; it checks the `reference` tariff only, including the declared events, per-turn routing and rejection accounting. Exit 0 means the run completed (and the oracle matched, **if supplied**), 1 means expected values disagreed, and 2 means invalid input or usage. The report distinguishes unchecked (`oracle: null`) from matched.

**Limits:** these are two explicit simulator policies, not the production LLM Router, a real gateway's retry policy or a third-party product. Fixture units are not dollars, actual token usage, observed latency or answer quality. No real provider quota is inferred. Use the [gateway scorecard](../gateway/) for actual host observations; do not submit these fixture-unit costs as observed dollars. This checkout tool is one small part of [issue #123](https://github.com/AnshRoshan/llmrouter/issues/123), not its complete trial lab.

## What the current routing engine actually does

A separate [engine regression](../../tests/test_eligibility_restoration.py)
calls the real Python Router without dispatching any request. Under declared
exact-pair eligibility `A+B, A+B, A+B, B, A+B`, equal fictional quality/latency
priors and A's lower fictional tariff, decision-only recommendations are
`A/A/A/B/A`. Recording each predicted decision with the legacy
`note_decision` path instead produces `A/A/A/B/B`: the no-oscillation guard
keeps the migrated session pinned. If the caller never changes eligibility,
decision-only recommendations remain on A.

These are selected-route observations, not served-route or cost measurements;
the independent simulator above owns its fictional rejection/retry/reset
events. No real quota reset is detected by the Router, and eligibility restored
by a gateway is not a mandatory switch-back. A gateway-specific comparison
must independently capture actual attempts and served outcomes before drawing
conclusions about a deployment.

A separate [shared two-slot regression](../../tests/fixtures/eligibility-empty-lru-v1.json)
checks the temporary all-denied case in both decision SDKs and their evaluation
functions. An explicit empty host grant returns no route without touching the
old session's eviction order or expiry; when the host later restores eligibility,
the same session can be fresh if normal capacity eviction occurred. A denied
preview does not authorize a retry or establish provider cache warmth. These
are local route decisions under declared eligibility, not observed provider
quota resets, delivery, billed cost or successful tasks.

## Does returning to A actually save a cache write?

From a **source checkout** (Python 3.10+, no install or keys):

```sh
python -ISB llmrouter/eval/trials/cache_return.py
python -ISB llmrouter/eval/trials/cache_return.py --json
```

The [built-in v1 workload](cache-return-v1.json) holds quality assumptions and
the host-eligible pairs fixed **across arms**, not across turns. Each arm starts
with its own virtual cache. A/B each name a distinct synthetic model/backend;
A starts warm, B cold. An identical 100,000-token prefix is cacheable on both.
A read/write costs $0.30/$3.75 per million tokens; B costs $0.10/$1.25.
Only the prefix is charged. These are fictional dollars, not observed spend,
whole-task cost, physical KV measurements or real quality/latency.

| Scenario | What changes | Fictional prefix cost |
| --- | --- | --- |
| Always eligible | Fixed A reads on all four turns | $0.120 |
| Both retained | Only A can serve turns 1–2, only B turn 3, either turn 4 | Returning to A costs $0.215; **staying on warm B costs less: $0.195** |
| Only A retained | B's eviction is reported before turn 4 | Evidence-guided A costs $0.215 vs B $0.310 |
| A evicted / expired | A must write again on return | A,A,B,A costs $0.560 |
| Partial A prefix | A can read 60k and must write 40k | $0.168 on return, $0.353 for the sequence |
| Hidden eviction | B's eviction is reported, A's isn't | Evidence-guided A wrongly assumes warmth: $0.560 vs B $0.310 |

The full report includes failed attempts with unknown or explicitly zero charges.
No automatic retries. An abstention makes no attempt. Neither is a completed task;
a missing charge makes the run total unknown. Never rank an incomplete task as a
cheaper success.

**What the arms do.** Fixed A abstains if A is ineligible. Prefer A falls back to
B when A is ineligible. The nominal arm chooses the lowest cold-write price.
The recorded-router arm actually calls the source checkout's Python
`Router.decide` and `note_decision` with identical allowed pairs, constant
fictional quality/latency and a stable synthetic system prefix (4 ASCII characters
per estimated token). It receives the expected gap, not the simulation's cache
state. Its session lives in this short process; the fixture clock does not
advance the SDK's monotonic session clock. Its prediction is not an execution
receipt. Only the synthetic host models the attempt and reports a charge.
The experimental arm minimizes the *next* prefix charge using timely evidence,
planning a full write when evidence is missing. No production policy changes.

**Reading the fixture.** A scheduled turn is `[seconds, eligible routes]`. A
cache event is `[observation time, route, matching tokens, acceptance time]`:
it changes virtual residency at observation time, but a policy can only see
the report after acceptance (null means never). Events sharing a route and
timestamp are not used. A successful virtual attempt refreshes the full prefix
for 300 seconds and is reported immediately; a failed attempt does not. An
expired or absent observation is *unknown*; a fresh zero is a known cold cache.
The report embeds the workload and uses integer nano-USD for exact arithmetic.

**Delayed reports.** The snapshot control compares a matching refresh on A at
t=240 reported at 245 or 305, versus no refresh. At t=301 only the early arm
can use it ($0.030 vs cold B's $0.125). The delayed and no-refresh views are
identical; choosing A *would* cost $0.030 or $0.375 respectively. Both the
cold and optimistic full-warm planning assumptions give indistinguishable
picks across those two worlds, although the assumptions can disagree with each
other. Snapshots execute nothing. The t=305 report ages from 240, expiring at
540, not 605. Inspecting an earlier snapshot does not renew it.

The [hand-calculated ledger](../../tests/fixtures/cache-return-oracle-v1.json)
is read only by the [CLI regression](../../tests/test_cache_return_trial.py),
not by the simulator. This is a bounded [#162](https://github.com/AnshRoshan/llmrouter/issues/162)
trial, **not** the general policy lab, a cross-runtime comparison or a live gateway benchmark.

## Are the modeled switch penalty and task dollars the same thing?

Use the fixed, invented [candidate-cost diagnostic](cache-cost-v1.json) from a
**source checkout** (Python 3.10+, no installation, credentials or provider calls):

```sh
python -ISB llmrouter/eval/trials/cache_cost.py
python -ISB llmrouter/eval/trials/cache_cost.py --json
python -ISB -m unittest discover -s llmrouter/tests -p test_cache_cost_trial.py
node --test website/tests/cache-cost-pricing.test.mjs
```

The diagnostic keeps the same synthetic model but compares exact deployments A/B.
A has ordinary/output/read/5m-write/1h-write rates of 3/12/.30/3.75/6 USD/Mtok;
B has 1/16/.10/1.25/2. Their complete v2 tariffs override, rather than additionally
apply, the configured backend factors. The omitted `legacy` pair uses the base
card and backend factor; the explicit `zero-input` pair has known zero ordinary
input price but paid cache writes. Catalog membership does not authorize a route:
each scenario explicitly supplies its eligible exact pairs as plan keys.

The ordinary 110k-token input includes the 100k reusable prefix; output is 5k
unless stated. A few independently calculated totals (fictional USD):

| Forecast at the declared token counts | Cost |
| --- | ---: |
| Cold A, 10k ordinary + 100k short writes + 5k output | 0.465 |
| A, 40k long + 60k short writes | 0.555 |
| A, 60k retained read + 40k short writes | 0.258 |
| A, 60k retained read + 14k short + 26k long writes | 0.3165 |
| Fully warm A / fully warm B | 0.120 / 0.100 |
| Return to warm A vs eligible warm B (first difference) | +0.020 |
| Return to expired A vs eligible warm B (first difference) | +0.365 |
| Switch from warm A to cold B, 5 calls incl. migration | 0.615 vs stay 0.600 |
| Same, 6 calls | 0.715 vs stay 0.720 |
| Both warm, 20k output (per call) | A 0.300 vs B 0.340 |
| B cold success plus one extra 4k-input / 1k-output failed attempt | 0.235 |

**Disjoint buckets.** Each call's ordinary input, reads, short writes and long
writes sum to the full input; output is separate. For automatic caching with
ordinary-billed misses, the fixture assigns misses to ordinary input instead of
writing twice. Below the cache minimum, all input is ordinary. The long-write
count is a subset of **misses**, not of the full prefix including reads.
The diagnostic resolves known prices with the existing SDK registry/card helpers,
then uses exact integer nano-USD at the built-in workload's whole-nano-USD/token
rates. It is not a general catalog compiler or arbitrary-tariff calculator.
The separate [hand ledger](../../tests/fixtures/cache-cost-oracle-v1.json)
checks 25 anchors; the JS pricing test checks the same known-price anchors
against the checked-in SDK-derived engine (CI syncs it from the new Node build).

**Evidence and comparison.** Declared tariffs are assumptions; inferred prices
come from the base card and factor. `observed` cache matching means a **synthetic**
prior observation, not a provider call; declared cold, inferred expiry and
unknown reuse are different. Unknown reuse is shown under two explicit planning
assumptions (cold and full warm), neither an observed hit. A withheld diagnostic
rate is distinct from a zero rate, and is not loaded as a partial v2 tariff
(which the fleet loader rejects). Unknown positive-token charges make the
forecast null; unknown rates on zero-token lanes contribute zero. Known subtotals
do not fill missing charges. The eligible stay counterfactual is required for
any delta; if the stay pair isn't authorized, all deltas are null. Prefix-only
first delta, full first-request delta, following per-call savings and whole-task
delta are different quantities.

**Whole task.** The declared expected call count includes the first intended
success. Later intended successes assume the same unchanged prefix is retained
where cacheable, with fixed rates and input/output estimates. More calls, higher
output or an extra same-pair failed attempt can erase migration savings; unknown
failure counters leave total cost unknown even after an assumed successful retry.
The fixture supplies failure counts separately, assumes no cache update on a
failed attempt and does not infer actual retries, latency, quality, success or
provider billing. It does not model stochastic calls, future expiry, storage
fees or provider-specific billing beyond these token buckets.

**Existing policy vs diagnostic.** A separate real Python `Router.decide` +
`note_decision` probe reports the unchanged candidate scores, inferred cache
assumptions and separate switch penalties. Prediction pinning is not delivery
evidence; the scorer assumes 500 output tokens in this probe. The arithmetic
control explicitly uses 5k output and cold A: its existing turn-cost helper
includes ordinary prefix misses ($0.390 total), and the independent prefix
helper returns the *absolute* cold write ($0.375). Adding these would give
$0.765, counting $0.300 of ordinary prefix twice. The disjoint estimate is
$0.465. The score is a weighted heuristic, not this sum or an invoice.
Existing task multipliers and scoring/break-even logic are untouched; the lab's
explicit call counts and output assumptions are not a new runtime estimate.
This is a bounded **Python source lab** for [#163](https://github.com/AnshRoshan/llmrouter/issues/163)
with shared price-method checks, not a Node diagnostic or a scoring migration.

## Exact-pair TTL counterfactual (offline)

```sh
python -ISB llmrouter/eval/trials/ttl_counterfactual.py
```

This small [#125](https://github.com/AnshRoshan/llmrouter/issues/125)
source-checkout diagnostic compiles the byte-pinned invented January example
from the [tariff compiler](../../../docs/fleet-catalog-compiler.md), hashes
its actual artifact and reuses the disjoint bucket arithmetic above. The
report is deterministic JSON, not a new fleet, evaluation-arm authorization,
or production TTL recommendation. It compares the same *exact pair*, rate
snapshot, initially cold **unchanged** prefix, 100 ordinary suffix tokens,
500 output tokens and virtual request times in independent 5m and 1h arms.
Each arm uses one tier only, with no mixed-tier prefix, routing migration,
retries, background keepalive or model call. Cacheable writes use that tier;
cache hits read the prefix; below the minimum all input is ordinary.

For two virtual calls at 0 and 600 seconds under explicitly hypothetical
sliding 300/3600-second retention, the independent whole-call totals are:

| Same pair (invented rates) | Both short writes | Long write + read | Long minus short |
| --- | ---: | ---: | ---: |
| cloud-region-a | $0.092 | $0.085 | −$0.007 |
| cloud-region-b | $0.0324 | $0.0444 | +$0.012 |

On both pairs the separate actual Python SDK decision-only probe recommends
`system=1h` for the 600-second gap; its existing heuristic does not establish
a least-cost tier. The *simulated* matched arms above have opposite cost
rankings, without varying the pair, input or price between its arms. The
other cases test equality at both expiry boundaries, sliding versus fixed
retention, and just below/at the existing cache minimum. Unsupported named
TTL tiers are refused with null costs, not silently priced as free. Each
virtual call's five disjoint buckets and expiry state are included.

If an invented eviction at second 590 clears the entry in both arms before
the second call, long minus short becomes +$0.072 on A and +$0.016 on B. The
report shows a conditional range for **these two worlds only**, not a
population estimate, calibrated probability or an exhaustive uncertainty
bound. A's apparent improvement reverses. No world weights, physical cache
residency or provider lifecycle are inferred. Fixed (no-refresh) retention
is a synthetic sensitivity case, not a claim about a real API. The
[cache contract shape audit](../../../docs/cache-contract-audit.md) remains
separate from cache observations and actual billing. Do not apply the
counterfactual automatically; no runtime/default/scoring policy changes,
new dependencies, provider requests, or live savings claims are made.
