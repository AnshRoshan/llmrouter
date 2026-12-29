# Opt-in byte-bound whole-task adjudication

The existing [whole-task auditor](task-evidence.md) accepts v1 labels tied to
the declared experiment, task and ordered request IDs. Use those IDs only
within their original evidence run. IDs may be deterministic across separate
synthetic replays, while routes, costs, timing or responses differ. Reusing an
old labels file with the same IDs could silently combine evidence from two
runs. Artifact binding helps detect that mistake without changing existing
normalized observations, task manifests, v1 labels or v1 reports.

From the repository root, ask the new offline CLI for the binding of the
**actual files** to send to an independent evaluator. Share only authorized,
normalized and appropriately redacted artifacts; binding does not sanitize raw
input or make it safe to disclose prompts, client identifiers or credentials:

```sh
python -B llmrouter/eval/gateway/task_bound_report.py \
  manifest.json observations.jsonl --binding-only
```

The output is a `llmrouter-gateway-task-binding-v1` descriptor with the
existing group fields, `manifest_sha256`, `observations_sha256` and
`binding: "sha256_exact_bytes_not_authenticated"`. It validates the inputs
but does not generate or infer any labels, including on an incomplete run.

The evaluator's label document uses `schema: "llmrouter-gateway-task-labels-v2"`,
all existing v1 label fields, plus the two exact lowercase 64-hex input digests
from that particular artifact descriptor. The evaluator must independently
adjudicate the evidence and use the same ordered request IDs, group,
evaluator and rubric restrictions as v1; do not rebind old labels by replacing
their hashes. Then run:

```sh
python -B llmrouter/eval/gateway/task_bound_report.py \
  manifest.json observations.jsonl --labels independently-bound-labels.json
```

Use `-` for observations from stdin. This mode reads each bounded input
once; the SHA-256 values cover exactly the parsed bytes, including newlines,
whitespace, comments and observation ordering. Even semantically equivalent
reserialization changes the binding. Preserve the original artifact files.
A missing, malformed or mismatched digest, wrong schema/group or conflicting
request binding exits nonzero without a report.

The `llmrouter-gateway-task-report-v2` keeps the v1 task audit calculations and
adds `manifest_sha256`, `observations_sha256`, `labels_sha256` and the explicit
unauthenticated binding mode. Incomplete cases, unknown prices, mixed cost
sources and missing independent verdicts/scores retain all v1 restrictions.
A digest is **not** an authenticated evaluator, proof of provider execution,
proof of answer correctness, evidence that an evaluator saw a particular
response, or authorization to promote a policy. It identifies the exact
local artifacts declared by the label author; intentional relabeling or hash
replacement is not prevented. No provider calls or grading are performed.

The original `task_report.py` and v1 label/report contract are unchanged;
use the new script only when byte-bound adjudication is desired. The
gateway evaluation workflow discovers its dependency-free CLI regression
tests alongside the existing auditor tests.
