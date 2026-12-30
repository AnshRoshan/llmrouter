# Inspecting a local trace (keyless recipe)

Debug one router decision at a time from the local JSONL flight recorder
(`llmrouter-trace-v1`), with no provider keys and no real requests. This is
separate from the gateway scorecard walkthrough: for gateway joins, billing
and coverage semantics see
[gateway-routing-observability.md](gateway-routing-observability.md).

## 1. Create a tiny invented trace

Every value below is synthetic — never paste a real customer prompt, key,
session identifier or tenant ID into a trace you share. Save this as
`trace.jsonl`:

```jsonl
{"schema": "llmrouter-trace-v1", "event": "decision", "ts": "2026-01-01T00:00:00Z", "request_id": "req-demo-1", "model_id": "gpt-frontier-class", "backend_id": "demo-backend", "workload": "chat", "workload_source": "explicit_tag", "session_key": "demo-session", "is_first_turn": true, "reused_session": false, "switched": false, "n_candidates": 3, "picked": {"quality": 0.9, "score": 0.85, "cost_usd": 0.004}, "turn_index": 1, "reasons": ["demo reason"], "text": "invented demo prompt"}
{"schema": "llmrouter-trace-v1", "event": "usage", "ts": "2026-01-01T00:00:01Z", "request_id": "req-demo-1", "model_id": "gpt-frontier-class", "backend_id": "demo-backend", "input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 80, "cache_write_tokens": 20, "cost_usd": 0.0, "latency_ms": 123.4}
{"schema": "llmrouter-trace-v1", "event": "usage", "ts": "2026-01-01T00:00:02Z", "request_id": "req-demo-2", "model_id": "gpt-frontier-class", "backend_id": "demo-backend", "input_tokens": 40, "output_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": null, "latency_ms": 98.0}
```

A real trace comes from `Router(trace=...)` in Python or
`python -m llmrouter serve --trace trace.jsonl`; both write the same format, including
rotated `trace.N.jsonl.gz` segments, which the inspector reads oldest-first.

## 2. Summarize offline

```bash
python -m llmrouter trace summarize trace.jsonl
python -m llmrouter trace summarize trace.jsonl --json
```

The summary aggregates event counts, routing mix, workloads, cache tokens,
the modeled cost subtotal with its priced/unpriced coverage, measured
latency, sessions and feedback outcomes. Nothing leaves the machine.

## 3. Show one event by correlation ID

Use the opaque, non-sensitive request ID you passed per routing invocation
(never a prompt, credential or reusable session key):

```bash
python -m llmrouter trace show trace.jsonl --request-id req-demo-1
# or by retained parseable event number across segments:
python -m llmrouter trace show trace.jsonl --line 1
```

`--request-id` returns the first matching retained event, not every event for a request. `--line` is the retained parseable event number across segments, rather than a physical line number (blank or malformed lines are skipped).

## 4. Export decisions to CSV

```bash
python -m llmrouter trace export trace.jsonl --out decisions.csv
```

Only `decision` events are flattened (one row each); usage and feedback rows
stay in the JSONL. Note the CSV includes the `text` and `reasons` fields, so
treat the export with the same care as the trace itself.

## 5. Render a standalone HTML report

```bash
python -m llmrouter trace report trace.jsonl --out report.html
```

The report is a single self-contained HTML file (no server, no JavaScript
dependencies) built from the same summary as step 2. Add `--open` to open it
in your browser.

## Reading the result honestly

- **Selected route vs actual outcome.** A `decision` row is the router's
  recommendation before execution. What actually served the request —
  retries, fallbacks, final status, billed cost — is known only to the
  gateway/executor. A retained decision with no matching usage row may not have executed,
  may have failed, or may lack a correlated usage report. Conversely, a
  usage row may have no retained decision because decisions were sampled or
  rotated out. Neither absence proves success or zero cost.
- **Priced zero vs unknown.** In the fixture above, the first usage row has
  `"cost_usd": 0.0`: an observed, priced zero. The second has
  `"cost_usd": null`: unknown/unpriced. The summary keeps them distinct —
  `cost_usd` is the modeled subtotal of priced rows only, and
  `cost_coverage` counts `usage_rows`, `priced_rows` and `unpriced_rows`.
  Any unpriced row means the subtotal is incomplete; if no row is priced the
  subtotal is `null` ("unknown"), never an invented `0`.
- **Partial coverage.** Sampling (`--trace-sample N`) keeps every Nth
  decision but all usage rows, and rotation retains only the newest
  segments. Counts therefore describe the retained window, not all traffic
  ever routed. Check `first_ts`/`last_ts` in the summary before comparing
  two traces.
- **Hashing is not redaction.** `--trace-redact` hashes only the `text`
  field. Session/client identifiers, free-form reasons and other fields can
  still be sensitive, and a short or guessable prompt can be confirmed
  against its hash. Restrict file permissions and retention, and do not
  export a raw trace wholesale to a gateway or a public issue.
