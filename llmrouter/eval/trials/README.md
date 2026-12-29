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
