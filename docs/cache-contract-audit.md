# Offline cache contract shape audit

The [flat tariff compiler](fleet-catalog-compiler.md) introduced in #176 can
set five prices for each exact model/backend pair. It cannot describe a
provider's full billing or cache lifecycle. Both runtimes still attach cache
metadata to the symbolic model, not each deployment. The [policy engine](../llmrouter/src/llmrouter/policy.py)
plans TTLs per model before entering the backend loop. The stored refresh
flag is metadata, not proof that a real gateway enforces a refresh rule.
Compiling exact prices does not make two deployments' lifecycle interchangeable.

At the 2026-12-29 documentation review, [OpenAI](https://developers.openai.com/api/docs/guides/prompt-caching#cache-lifetime)
describes GPT-5.6-and-later Responses API minimum 30-minute/12-hour coverage,
paid upgrades and shorter-read refresh behavior distinct from restarting the
long interval. [Claude Messages API](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#mixing-different-ttls)
documents different 5-minute/1-hour choices, refresh rules and ordered mixed
breakpoints. [Gemini](https://ai.google.dev/gemini-api/docs/caching) distinguishes
best-effort cache retention from scheduled future billing changes. These are
examples of why an operator must review the actual API/model/deployment and
effective dates; do not map unfamiliar lifetimes to 5m/1h, flatten conditional
charges or infer a provider contract from a symbolic name.

This separate local diagnostic partially addresses #125. It reports
**declared metadata shape**, never edits a fleet, changes routing, grants
eligibility, produces a tariff, estimates a cache hit, or makes a pricing
claim. Physical cache residency, lookup scope, matching rendered prefixes,
eviction and comparable latency evidence remain separate (#122, #163).

## Run the invented example

From the repository root, Python 3.10+ without installing dependencies.
Use a new output filename; the compiler refuses overwrites:

```sh
python -ISB llmrouter/scripts/compile_fleet_tariffs.py \
  --base docs/fleet-catalog.base.example.json \
  --base-sha256 5d0768b401d785526b6a98fe82ded5652c7f32214c11a7af456c0e3da8e03b3c \
  --catalog docs/fleet-catalog.example.json \
  --catalog-sha256 6fcaa4ae01f33b1a70715ce2397c1b3ad2e79995cc341403a11d0be3c4b4fc33 \
  --at 2026-06-01T00:00:00Z --emit-fleet reviewed-fleet.json

python -ISB llmrouter/scripts/audit_cache_contract.py \
  --fleet reviewed-fleet.json \
  --fleet-sha256 bb813cbe6e27fe74a44f3ade549e526e067be47d55f8ab01b2cb56da3b57bfb3 \
  --declarations docs/cache-contract.example.json \
  --declarations-sha256 0ba7c2554082f3dff58b2b96c97e0c1025b3d0bbf0aa36c0ccf90dd2bea08170 \
  --at 2026-06-01T00:00:00Z
```

Both deployments share the same model's configured 300/3600-second TTLs,
restart metadata, mixed tiers, 1024-token minimum and four breakpoints.

| Invented declaration | Expected audit status |
| --- | --- |
| cloud-region-a: same nominal metadata and flat-five-lane shape | limited_shape_match_not_verified |
| cloud-region-b: minimum 1800/43200-second coverage, tier-specific refresh, six breakpoints, not flat-five-lane shape, unknown minimum | mismatch (five fields), one unknown field |
| local-region-a: no declaration (retained v1 pricing) | unknown |

The audit reads exact v2 bytes through the existing loader; it compares the
same actual cache metadata that both backend routes inherit. Before/after the
declaration validity window the pair is unknown. Neither invented deployment
represents an actual provider. See
`llmrouter/tests/test_cache_contract_audit.py` for the real CLI test oracle.

## Input and interpretation

The [example document](cache-contract.example.json) shows the entire strict
schema `llmrouter-cache-contract-declarations-v1`: `fleet_sha256`, `evidence`
(`synthetic` or `operator_declared`), and one `records` array with at most
4096 entries. Both local files are limited to 1 MiB and pinned to exact bytes
through the existing compiler's pinning code. Record one declaration per
configured pair; a missing pair stays unknown, a duplicate or unconfigured
pair is rejected. This is one snapshot of metadata, not an interval catalog or
historical replay tool. Re-author a new pinned declaration after a reviewed
change. Never put raw prompts, credentials, tenant IDs or provider secrets in
references; opaque syntax is not source authentication.

Each record has a model/backend ID, opaque deployment and API-scope references,
whole-second UTC `valid_from` inclusive and `valid_until` exclusive, and
provenance (`source_ref`, declared document SHA-256 or null, and
`recorded_at_utc`). Use a fixed, externally chosen audit time. Validity dates
are caller-declared review bounds, not verified provider effective dates;
a declaration recorded after the audit instant or outside those bounds never
passes. The source document itself is not read or authenticated.

The declared metadata fields are explicit: null means unknown, not false,
zero, or unrestricted.

- `ttl_seconds`: list of up to 16 distinct positive durations in seconds
  (≤604800); an empty list declares no named tiers, not no physical cache.
- `retention_kind`: `nominal_tier_duration`, `minimum_billing_coverage`, or
  `best_effort`. Only the nominal tier shape can be compared to the legacy
  model metadata, not retention guarantees.
- `read_refresh`: `same_tier_restart`, `no_refresh`, or `tier_specific`.
  The last cannot be represented by the existing single stored Boolean.
- `mixed_ttl`, `min_cacheable_tokens`, and `max_breakpoints`: declared
  Boolean/integer metadata. Known contradictory mixed-tier declarations are
  rejected.
- `placement`: `implicit`, `explicit`, `explicit_or_implicit`, or `none`.
  The last value declares no placement/breakpoint control, not absence of a
  physical cache. It may coexist with named request-scope retention options,
  but known positive breakpoint counts or mixed-TTL support contradict it
  and are rejected. Use null when placement is unknown. The current fleet
  cache schema cannot encode placement; it is reported but not compared.
- `flat_five_lane_shape`: whether an operator asserts that necessary pricing
  can fit the current five lanes. False flags a shape mismatch, including
  conditional tariffs, additional write durations and storage charges; true
  does not verify actual prices or a bill.

A known mismatch outranks missing fields and both are shown. With no mismatch
but unknown data, status is unknown. A complete apparent match is only
`limited_shape_match_not_verified`—it does not prove compatibility, that the
runtime uses all metadata, or that prices and cache behavior correspond to a
real endpoint. The report distinguishes exact-pair pricing from retained v1,
but does not report rates, charges, or recommendations. Every pair explicitly
reports unknown physical residency; declaration strings have no authority.
The audit exits zero on a structurally valid diagnostic even if mismatches or
unknowns exist, and exits 2 on invalid inputs. Do **not** use exit zero or a
limited shape match as a deployment authorization.

No network discovery, live provider calls, new cache protocol, dependencies,
runtime/fleet version, or default TTL/price changes. The next step needs
separate evidence of the actual gateway's rendered cache behavior and
disjoint billing buckets, not a more elaborate field map.
