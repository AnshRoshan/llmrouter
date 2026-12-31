# Which check proves my change?

**Start with the user's outcome.** Record a concrete input, expected result and one wrong result that must not pass. Pick the closest row below. Local checks guide development; the reviewer independently reproduces the acceptance case on the PR head through the actual CLI, package, HTTP host or browser, not just a mocked helper.

## Public Python CLI

From the repository root on Python 3.10+, run:

```sh
python scripts/verify_features.py
```

No install, keys, provider, or database required. This checks the live CLI command list against the rows below, verifies that each named regression exists, and runs the real CLI with site-packages disabled against valid and malformed synthetic JSONL. It also rejects unconditional literal-True assertions (including `assert condition or True`) in repository-owned Python test suites. This small static check is not a general proof of test quality. It doesn't run the six named test functions. To run one, install the [dev requirements](../CONTRIBUTING.md#develop-and-test-locally), enter `llmrouter/`, then run `python -m pytest -q` followed by the test ID from that row.

| Command | Observable behavior | Regression (pytest ID, relative to llmrouter/) |
| --- | --- | --- |
| `explain` | A declared chat request produces an auditable route. | `tests/test_cli.py::test_explain_prints_an_auditable_decision` |
| `calibrate` | A target strong-model share yields a usable quality floor. | `tests/test_cli.py::test_calibrate_prints_an_operating_point` |
| `eval` | Both file and stdin diagnostics locate the physical line of malformed evaluation data. | `tests/test_cli.py::test_eval_jsonl_reports_physical_line` |
| `train` | A saved checkpoint can be used in a subsequent decision. | `tests/test_learning.py::test_train_cli_writes_checkpoint` |
| `serve` | An HTTP request receives the expected decision fields from the sidecar. | `tests/test_serve.py::test_decide_happy_path_returns_full_decision` |
| `trace` | A local trace can be summarized as JSON. | `tests/test_trace_v1.py::test_trace_cli_summarize_and_json` |

## Other public surfaces

Choose checks by the behavior you touch, not by the number of files changed. These are starting points, not a claim of exhaustive coverage. For Python/Node parity scripts, first install the Python package and build the Node package as in [Contributing](../CONTRIBUTING.md#develop-and-test-locally). Commands below start at the repository root unless stated otherwise.

| Surface | Evidence to reproduce |
| --- | --- |
| Node SDK/CLI and shared routing | In `npm/llmrouter`: `npm ci && npm test`, then `node dist/cli.js eval --data ../../llmrouter/eval/v0/cases.jsonl --ci --json --baseline ../../llmrouter/eval/v0/baseline.json`. For shared decisions run the Python and Node parity bundle commands in [Contributing](../CONTRIBUTING.md#develop-and-test-locally). |
| Trusted exact-pair latency preview | `python -m pytest -q llmrouter/tests/test_pair_latency.py`; from `npm/llmrouter`: `npm run build && node --test test/pair-latency.test.mjs`; then `python llmrouter/scripts/pair_latency_parity.py` from root. Verify [complete fresh vs unchanged baseline](trusted-latency-snapshot.md), actual selected pair and no state/auth changes. |
| Eligibility and cache learning | `python -m pytest llmrouter/tests/test_allowed_pairs.py llmrouter/tests/test_cache_migration_correctness.py`. Verify the actual selected pair, not just model-level eligibility. |
| Sidecar auth and final outcomes | `python -m pytest llmrouter/tests/test_serve.py::test_token_auth`; `python llmrouter/scripts/sidecar_final_http.py`. Distinguish a recommendation, an upstream attempt and an authoritative final receipt. |
| Offline cache re-entry trial | `python -ISB llmrouter/eval/trials/cache_return.py --json`; `python -ISB -m unittest discover -s llmrouter/tests -p test_cache_return_trial.py`. Check the [independent ledger and delayed-evidence controls](../llmrouter/eval/trials/README.md#does-returning-to-a-actually-save-a-cache-write). |
| Offline candidate-cost diagnostic | `python -ISB llmrouter/eval/trials/cache_cost.py --json`; `python -ISB -m unittest discover -s llmrouter/tests -p test_cache_cost_trial.py`; `node --test website/tests/cache-cost-pricing.test.mjs`. Reproduce the [independent disjoint cost ledger](../llmrouter/eval/trials/README.md#are-the-modeled-switch-penalty-and-task-dollars-the-same-thing), eligible-stay deltas and unknown charges. |
| Offline quality-score audit | Run the [missing-outcome fixture command](../llmrouter/eval/quality/README.md#can-missing-judgments-reverse-the-measured-difference) and `python -ISB -m unittest discover -s llmrouter/tests -p test_quality_audit.py`. Confirm the favorable labeled delta can reverse over declared missing outcomes; no provider calls or checkpoint promotion. |
| Offline legacy identity source inventory | `python -ISB llmrouter/scripts/inspect_legacy_snapshot.py llmrouter/tests/fixtures/legacy-inspection-python.json` and `python -m unittest discover -s llmrouter/tests -p test_legacy_snapshot_inspection.py`; check both SDK fixtures, immutable bytes, conservative/unknown deadline bounds, no cold/warm import or raw IDs. See [migration limits](legacy-explicit-migration-rfc.md#read-only-source-inventory-for-an-operator). |
| Offline tariff catalog compiler and snapshot preflight | `python -m pytest -q llmrouter/tests/test_tariff_compiler.py llmrouter/tests/test_tariff_snapshot_preflight.py`; build Node SDK then `python llmrouter/scripts/tariff_compiler_parity.py`. Review [byte-pinned inputs, exact UTC boundaries and compiled v2 artifact](fleet-catalog-compiler.md); malformed/stale/unknown inputs must emit nothing, even stale reports with identical fleet bytes. |
| Fixed declared tariff usage comparison | `python -ISB -m unittest discover -s llmrouter/tests -p test_tariff_usage_comparison.py`. Verify the [same-traffic tariff boundary ledger](fleet-catalog-compiler.md#compare-fixed-usage-at-two-catalog-instants), exact review hashes, zero vs omitted usage and unknown-rate refusal. No routing or billing claim. |
| Offline declared structured compatibility | `python -ISB -m unittest discover -s llmrouter/tests -p test_structured_capability_preflight.py`; after building both runtimes, `python -B llmrouter/scripts/structured_capability_preflight_parity.py`. Reproduce [exact-pair subset, unknowns and generation/expiry refusals](structured-capability-rfc.md#implemented-offline-declaration-compatibility-preflight), without a structured payload, authorization or native dispatch claim. |
| Pricing and cost coverage | `python llmrouter/scripts/sidecar_cost_coverage.py` and `python llmrouter/scripts/pair_tariff_parity.py`. An unknown price is not a priced zero. |
| Offline first-dispatch diagnostic | `python -B llmrouter/eval/gateway/report.py --first-dispatch llmrouter/eval/gateway/example.first-dispatch.synthetic.jsonl` and `python -m unittest discover -s llmrouter/eval/gateway -p test_first_dispatch.py`. Verify explicit observed recommendation→first attempt→served agreement and unknowns on the [pinned native synthetic witness](../llmrouter/eval/gateway/README.md#optional-first-dispatch-diagnostic), without inferring dispatch order from outcome receipts. |
| Matched whole-task replay | `python -B -m unittest discover -s llmrouter/eval/gateway -p test_task_report.py -v`; with the pinned optional LiteLLM SDK run the [five-scenario tariff suite with `--task-evidence`](../integrations/litellm/experiment/README.md#optional-matched-whole-task-artifacts) and its independent ledger tests. Check the predeclared denominator, group-specific rows, unknown task verdicts and incomplete cost coverage. Do not pool the shared sidecar run or equate HTTP success with task success. |
| Local SDK quota recovery | With the pinned optional LiteLLM SDK installed, run `python -B -m unittest discover -s integrations/litellm/tests -p test_quota_turn4_control.py -v`. Reproduce the [matched turn-four control](../integrations/litellm/README.md#matched-turn-four-quota-recovery-control-123): actual emitted allowed pairs, recommendation, independent arrival, SDK return and stipulated fixture ledger; host retry is not native fallback. |
| Real gateway host | Build the pinned host and plugin using the [Bifrost host workflow](../.github/workflows/bifrost-host-smoke.yml); run `python integrations/bifrost/smoke_bifrost.py --bifrost HOST_BINARY --plugin PLUGIN_FILE` with those outputs. Loopback, no provider keys. Don't infer final client delivery from a host route choice. |
| Browser playground | In `npm/llmrouter`: `npm run build && node scripts/sync-engine.mjs && npm run build:demo`. Run `node --test website/tests/*.test.mjs` at the root, then follow the [actual browser journey](website.md): send two requests in one session, change the pool, inspect the selected endpoint. Record browser and viewport or a sanitized recording. |

For packaging, use the [release validation workflow](../.github/workflows/release-validation.yml), not a source checkout as evidence that released artifacts install. For performance, compare equivalent workloads on the same machine and report units, sample count and dispersion; don't infer speed or memory from a language choice. Review escaped defects and user-visible outcomes rather than counting PRs.
