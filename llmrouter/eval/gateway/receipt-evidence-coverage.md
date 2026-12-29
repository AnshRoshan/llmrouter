# Retained v2 receipt evidence coverage (offline)

The existing [v2 exporter](README.md#optional-accepted-v2-trace-exporter)
intentionally emits one logical request, not every upstream attempt. During
an incident, that is not enough to tell whether an observed successful
attempt was the actual delivered winner, a nonwinner, or had no resolved
delivery. Inspect retained accepted receipts separately:

```sh
python -B llmrouter/eval/gateway/receipt_coverage.py \
  llmrouter/eval/gateway/example.v2-host.synthetic.json \
  llmrouter/eval/gateway/example.v2-trace.synthetic.jsonl
```

The fixture's six declared requests include **six distinct observed attempt
receipts** (five succeeded, one failed), one with a different model from its
declared plan. One request has multiple observed attempts. Only four
logical requests have resolved delivery: two successes, one failure and one
cancellation. Two successful receipts are the resolved served winners;
one is a nonwinner of a resolved success, one belongs to a failed final
and one has unresolved delivery. The duplicate copy of a final and a
duplicate attempt count once each. A successful upstream receipt alone is
not a delivered answer. This is invented evidence, not a provider test.

The JSON contains fixed fields and fixed arm/outcome categories only:

- `delivery`: resolved final outcomes, missing final, or a successful final
  whose serving receipt is missing. Counts sum to declared requests.
- `requests_by_observed_attempt_receipts`: none, one, or multiple distinct
  receipts retained. None observed is not proof of zero upstream attempts.
  Multiple may include hedges or attempts for different decisions, not just
  retries. The manifest does not declare the expected attempts, so
  `complete_attempt_receipt_coverage` is always unknown (`null`), even when
  every logical request resolves.
- `observed_attempt_receipts`: terminal attempt outcome, relation of its
  actual pair to its own recorded plan, and counts of receipts that contain
  usage counters or latency. A pair difference is not an inferred gateway
  fallback. Counter presence is not verified provider billing provenance;
  no token, latency, cost, quality or retry-rate estimate is made.
- `successful_receipt_delivery_role`: exact winner of resolved success,
  another observed success of that request, success on a failed/cancelled
  final, or unresolved delivery. These are receipt counts, not user success
  rates. They sum to successful observed attempt receipts.

Use one protected, trusted host manifest and traces from its stateless v2
ledger namespace, as required by the existing exporter. Conflicting IDs,
plans, attempts, final/winner correlation, or host status assertions fail
closed. A marked receipt mode (including authoritative affinity) is rejected
for this stateless-only audit, even if the plan was lost. Exact replay rows
are deduplicated by that exporter. Unrelated requests are ignored, not
attributed to the manifest. Reused request IDs
across independent scopes cannot be authenticated here. This is not a
tenant-isolation mechanism or proof that a trace is authentic. The
`evidence` category is the host's declaration.

Input limits: one manifest (1 MiB), at most 64 explicit trace files (one
`-` for stdin), 8 MiB total of UTF-8 JSONL, 1 MiB per physical line, and
50,000 physical lines. Decompress gzip segments externally within these
limits. The existing report and exporter formats and commands are unchanged.
Exit 0 means all declared requests resolved, 2 means incomplete resolution
(including the example), and 1 rejects malformed, conflicting, oversized or
unreadable input. No report is emitted on rejection. No raw IDs, paths,
provider names, keys, prompts, labels, or other input strings are emitted
in the aggregate. Still restrict the source data and access to small-cohort
counts.

For a future gateway collector, the
[stable OpenTelemetry HTTP metrics](https://opentelemetry.io/docs/specs/semconv/http/http-metrics/)
have actual HTTP request boundaries and bounded dimensions. The separate
[GenAI conventions](https://github.com/open-telemetry/semantic-conventions-genai)
are versioned and developing; the
[client inference conventions](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/client-inference.md)
have their own operation boundaries and inclusive input-token semantics.
These receipt counts are neither HTTP histograms nor GenAI token or
duration measurements. Do not emit router predictions as actual provider
metrics or use request/session IDs as metric labels, in line with
[OpenTelemetry's low-cardinality guidance](https://opentelemetry.io/docs/specs/semconv/how-to-write-conventions/).
No OTLP exporter, collector or dashboard is installed by this tool.
