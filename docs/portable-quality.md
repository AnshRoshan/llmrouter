# Portable learned-quality features

The optional learned layer uses a frozen 17-feature logistic head and
shrinks its contribution toward the configured quality prior. The checkpoint's
`format` selects the feature encoder. This is distinct from session identity,
state snapshots, and gateway outcome receipt versions.

## Compatibility and migration

| Checkpoint format | Behavior in new runtimes |
|---|---|
| `llmrouter-quality-v1` | **Unchanged** runtime-local feature extraction, head blend, loading, and default Python training. Python counts code points and ASCII-escaped tool JSON; Node historically counts UTF-16 code units and `JSON.stringify` tool text. Structured message coercion can differ. Identical weights need not imply identical learned scores. |
| `llmrouter-quality-v2` | Explicit portable encoder defined below, unchanged feature order and head/blend formula. Supported by new Python and Node runtimes; old loaders reject the unknown format rather than silently interpret its weights using v1. |

Do not edit an existing checkpoint's `format` to migrate it. The historical
weights depend on the original feature encoder, and an untagged v1 file does
not prove which runtime or representation generated its features. Even a
Python-trained v1 checkpoint may have used different JSON number lengths
and object stringification. There is no automatic retag, state-key migration,
or checkpoint overwrite. Keep the old checkpoint for rollback or continue
using it with its original runtime. Retrain from trusted original labeled
feedback into a **different file** and validate the resulting operating point
before switching deployments:

```bash
python -m llmrouter train --data feedback.jsonl --out quality-portable.json --portable
python -m llmrouter eval --data cases.jsonl --quality-model quality-portable.json --ci
```

The Node SDK loads that file with `QualityModel.fromJson(...)`; both sidecar
CLIs accept it via their existing `--quality-model` option. The explicit SDK
training path is:

```python
from llmrouter import PORTABLE_CHECKPOINT_FORMAT, load_feedback, train_heads

samples = load_feedback("feedback.jsonl", checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)
model, reports = train_heads(samples, checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)
model.save("quality-portable.json")
```

Training rejects mismatched feature-format tags; old or manually untagged
`FeedbackSample` objects default to v1. If constructing samples directly,
extract with the requested version and accurately tag their provenance;
merely tagging previously computed features does not convert them. Portable
samples contain 17 bounded features and outcomes in [0, 1]. Portable JSONL
feedback rows must be objects and nonfinite numeric outcomes (including
numeric overflow) are rejected before the historical label coercion; finite
labels and supported textual aliases retain their semantics. Portable
checkpoints contain finite numeric biases/weights, nonnegative safe-integer
sample counts, and positive finite `shrinkage_k` (integral numeric coefficients
must fit the safe-integer range). No checkpoint strings are coerced to numbers in v2.

As before, pointwise and pairwise feedback labels are offline input, not
proof of actual gateway delivery or real provider quality. The optional v2
feedback input preserves supplied `messages` (string or JSON block array),
`tools` (JSON objects) and `retrieved` (strings). Historic trace/feedback rows
that only contain text cannot recover tool definitions, retrieval or session
history. Use appropriately authorized, independently labeled examples that
represent the deployment's real request shapes. No new trace fields or prompt
retention are introduced by this feature.

## V2 feature contract

The workload one-hot order, tool/image/tool-result presence flags, turn-depth,
first-turn indicator, code-marker list and retrieved-count feature are unchanged.
The length-derived features use a common metric:

- **Literal text:** count Unicode scalar values (code points, not UTF-16 code
  units, UTF-8 bytes or grapheme clusters). No Unicode normalization: a
  decomposed accent is still distinct from a precomposed code point. Reject
  unpaired surrogates in text measured by this encoder. A string message is
  literal text. In a block array, include literal string blocks, `text`
  blocks with a string `text`, and `tool_result` blocks with a string
  `content`, joined by a single newline. Ignore unknown, image/nontext and
  structured nonstring result values rather than stringify native objects.
- **Tool schema size:** sum each tool object's length in bytes using the
  existing [bounded typed canonical JSON value encoding](canonical-identity.md).
  It has explicit type tags and length frames, UTF-8 scalar strings, finite
  binary64 numbers (safe integers, negative zero normalized), and sorted
  object keys. JSON escapes, key order, `1` versus `1.0`, and different decimal
  spellings of the same numeric value therefore do not introduce runtime-local
  JSON text lengths. Invalid non-JSON values and encoder bounds are rejected.
  This is a *feature size proxy*, not a provider token count or billed usage.
- **Normalization:** `tool_schema_size` is `min(1, log10(1 + tool_bytes)/5)`.
  `prefix_size` sums tool bytes, projected text code points from non-user
  messages (all user messages are also included when there is more than one
  user turn), and code points of the supplied retrieved strings; apply the
  same divisor 5. `user_text_size` applies divisor 4 to the first user
  message's projected text code-point count. Code-marker detection uses that
  same projected first-user text. As in v1, separate history messages are
  summed without inserting an extra newline between messages.

This format changes the length feature definitions for tools and certain
structured inputs, even ASCII ones, so retraining is required. It does not
change prior-only routing, workload inference, economics, session keys,
feedback attribution, price cards or authorization. Shared fixture vectors
and a synthetic model-choice boundary test demonstrate portable learned
features for covered inputs; identical routing across all states/gateways,
production quality or cost savings are not claimed.

The existing prompt-cost estimator is separate: it still estimates text
length from each runtime's compact JSON serialization. In the synthetic
`multi-turn-unicode-and-heterogeneous-json` fixture, the original Python
and Node estimators count 150 and 148 tool characters respectively (46 and
45 total estimated prompt tokens), partly because numeric JSON rendering
loses lexical distinctions such as `1.0` versus `1`. With the same newly
trained v2 checkpoint both selected the same pair and returned the same
candidate quality values; the estimated GPT-mini input/output turn cost was
$0.0015345 versus $0.00153375. This is an existing modeled-estimate difference,
not a difference in billed usage or the portable quality features. V2
intentionally does not redefine the prompt-cost estimator.
