# Cache evidence without claiming cache residency

This is a local **synthetic** diagnostic supporting [#122](https://github.com/AnshRoshan/llmrouter/issues/122). It is not a new routing capability, API, authentication contract, cache index, usage parser, or billing calculation.

Run from the repository root:

```sh
python -IB llmrouter/eval/trials/cache_evidence.py
```

The output includes report `version: 1`. With an invented monotonic clock of 10,000 ms and 500 ms freshness window, the five independently eligible pairs in the example produce:

| Fixture backend | Source | Age | Matching prefix tokens / eligible prefix |
| --- | --- | ---: | --- |
| declared | host-declared (synthetic) | 100 ms | 3072 / 4096 |
| estimated | estimate (synthetic) | 200 ms | 2048 / 4096 |
| zero | host-declared (synthetic) | 0 ms | 0 / 4096 |
| expired | host-declared (synthetic) | 500 ms | unknown |
| missing | none | unknown | unknown |

To inspect a different invented declaration, save a UTF-8 JSON fixture (for example, as `synthetic-fixture.json`):

```json
{
  "version": 1,
  "mode": "synthetic",
  "frame": "example",
  "clockMs": 1000,
  "maxAgeMs": 250,
  "authorizedPairs": [["fixture-model", "a"], ["fixture-model", "b"]],
  "samples": [{
    "frame": "example",
    "pair": ["fixture-model", "a"],
    "kind": "host_declared_residency",
    "sampledAtMs": 900,
    "eligiblePrefixTokens": 4096,
    "matchingPrefixTokens": 0
  }]
}
```

```sh
python -IB llmrouter/eval/trials/cache_evidence.py --fixture synthetic-fixture.json
```

Pair A has a fresh zero and pair B is missing. The flag accepts only a local synthetic fixture file up to 64 KiB, including whitespace; duplicate JSON keys, invalid UTF-8, malformed/invalid declarations and oversized files produce exit code 2 with no JSON output. Do not put real request content, credentials, cache keys, or live observations into this example.

The in-process validator accepts at most sixteen exact fixture pairs with one sample each, a shared frame label, integer times in the same bounded clock domain, a 1–60,000 ms sample-age limit, and finite integer counts (1 ≤ eligible ≤ 10 million; 0 ≤ matches ≤ eligible). The expiry boundary is inclusive. Extra fields, cross-frame labels, unknown/duplicate pairs, malformed types, and future timestamps are rejected. Missing/expired rows report both counts as JSON null; zero is an explicit fresh declaration, not an absent count. These are demonstration limits, not recommended fleet limits. Labels are invented, not security claims; even a fresh host-declared value is only a **fixture declaration**.

## Why existing estimates are not enough

The tests also exercise the actual legacy `Router.decide` /`note_decision` /`note_usage` path using invented usage. Two all-hit observations on one prior pinned pair make its historical EWMA 1.0. Even with a 1,800-second expected gap hint, the existing engine predicts the pinned pair's hit rate at 1.0 while unobserved candidates use the 0.15 gap prior. This demonstrates that a gap hint and historical EWMA cannot establish current cache residency; it does not simulate elapsed time, eviction, delivery, or an actual invoice. A separate opt-in source of fresh evidence could eventually complement these estimates.

## Proposed scope for #122 (not implemented)

* Prefer existing serving infrastructure. [llm-d's precise prefix-cache routing](https://github.com/llm-d/llm-d/blob/main/guides/precise-prefix-cache-routing/README.md) uses actual rendered tokens and model-server KV events; [vLLM KV snapshots](https://docs.vllm.ai/en/latest/features/kv_events/) support recovery from missed events. Approximate and speculative matches remain estimates. [The llm-d scorer](https://github.com/llm-d/llm-d/blob/main/docs/architecture/kv-management/kv-indexer.md) weights tiers and normalizes scores: an arbitrary normalized score is **not** an exact token count. Confirm contiguous reusable prefixes and compatible tokenizer/rendering, model, adapter, and endpoint identity before treating a count as locality evidence.
* An eventual trusted host seam must bind evidence to the actual canonical request, exact authorized model/deployment pair, isolation scope, source version and generation, and a comparable freshness clock. Use an immutable bounded snapshot; invalidate it on loss of stream continuity or changed generation until the source has recovered. Never accept user-supplied labels as authorization. The diagnostic here has no authenticating host interface.
* Keep pre-routing residency separate from actual served-attempt usage and physical reuse separate from billable cached tokens. [OpenAI diagnostics](https://developers.openai.com/api/docs/guides/prompt-caching/diagnostics) explicitly differentiate them; [Claude's usage](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) separates read, creation and ordinary input; [Gemini generation metadata](https://aistudio.google.com/api-reference/generate-content) includes cached tokens within total input. Those response observations describe requests already served and do not locate other replicas. Pair-specific tariffs remain [#125](https://github.com/AnshRoshan/llmrouter/issues/125).
* First validate diagnostic evidence against the unchanged engine in fixed cross-runtime fixtures. Test fresh positive and zero, estimates, absence, expiry, event gaps/restart, incompatible frame, invalidation, cross-tenant, unauthorized pair, duplicate samples and empty candidate set. Use no raw prompts or KV keys. Do not update state or infer usage/bills from a plan.
* Only after reviewing a real pinned host seam, evaluate an opt-in scoring mode. Existing same-model sticky selection and cross-model migration guards need deliberate handling: changing candidate scores alone does not guarantee a different final route. Measure against existing predictions and independent actual served outcomes, not a claimed universal saving.

Keep execution, final acceptance, provider pricing and native scheduling in their existing owners. This example supplies no live evidence and makes no change to router decisions or existing wire formats.
