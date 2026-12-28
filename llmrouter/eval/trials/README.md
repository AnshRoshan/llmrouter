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
