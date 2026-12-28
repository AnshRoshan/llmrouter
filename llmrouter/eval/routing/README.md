# Time the routing decision, offline

How much does one decision cost as the fleet and the prompt grow? Two runners, one per runtime, time the engine's own `decide` on synthetic fleets. They need no model key, make no network call and add no dependency.

From the repository root, with Python 3.10+:

```sh
python -B llmrouter/eval/routing/benchmark.py
python -B llmrouter/eval/routing/benchmark.py --json
```

With Node 20+, on the built package:

```sh
(cd npm/llmrouter && npm install --no-audit --no-fund && npm run build)
node llmrouter/eval/routing/benchmark.mjs
node llmrouter/eval/routing/benchmark.mjs --json
```

Both read [workload.json](workload.json) and print one row for each combination of:

- **Eligible pairs:** 2, 10, 50 or 100. Each model of the fleet runs on both synthetic backends, so 100 pairs are 50 models. Prices and quality priors are invented.
- **Prompt:** `short` is one sentence. `long` is a system text and three messages, about 48,000 characters.
- **Mode:** `cold` is a stateless decision, which neither reads nor writes a session. `warm` finds the logical session that one recorded decision has pinned; it does not mean that a provider's KV cache was hit or measured.

A row gives `decision_p50_ms`, `decision_p95_ms` (nearest rank) and the chosen pair. The report also names the runtime, the platform, `iterations` (500 timed decisions for each row, `--iterations N`) and `warmup` (50 untimed ones before them, `--warmup N`). Both take 1 to 10,000; any other value is refused before anything is measured. Reading the workload, building the fleet and the request, recording the session and the warmup all happen before the clock starts.

The request declares no workload, so the time includes the engine's own reading of the prompt to classify it. It does not include JSON parsing, HTTP, a gateway, a quality checkpoint, a classifier, tracing or saved state.

**Limits:** the figures describe one machine at one moment, and only the decision. They say nothing about provider latency, prices, savings or answer quality, and they are no comparison with another router. A difference between the two runtimes is also a difference between their clocks and JIT warmup. Compare runs only on the same idle machine with the same options. No test or CI gate sets a threshold for a time: the [smoke tests](../../tests/test_routing_benchmark.py) check the shape of the rows, that no time is negative or its p50 above its p95, and that both runtimes choose [the same pairs](../../tests/fixtures/routing-benchmark.json).
