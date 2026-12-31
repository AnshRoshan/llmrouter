# Offline operator tariff catalog compiler

This is the next bounded [#125](https://github.com/AnshRoshan/llmrouter/issues/125)
slice: an auditable, byte-pinned local compiler for existing **flat** exact-pair
fleet-v2 tariffs. It does not add a new runtime fleet version, runtime
effective-date scheduler, price lookup, provider integration, or mandatory
dependency. The compiler is a **source-checkout script**; its result is the
same ordinary `llmrouter-fleet-v2` file already accepted by both packages.

## Review and compile the invented example

From repository root on Python 3.10+, no installation or keys:

```sh
python -ISB llmrouter/scripts/compile_fleet_tariffs.py \
  --base docs/fleet-catalog.base.example.json \
  --base-sha256 5d0768b401d785526b6a98fe82ded5652c7f32214c11a7af456c0e3da8e03b3c \
  --catalog docs/fleet-catalog.example.json \
  --catalog-sha256 6fcaa4ae01f33b1a70715ce2397c1b3ad2e79995cc341403a11d0be3c4b4fc33 \
  --at 2026-06-01T00:00:00Z
```

Default is a review-only JSON report on stdout. Add
`--emit-fleet reviewed-fleet.json` to create **one new** loadable file, only
after validation. Existing destinations are refused, including the original
base; the compiler stages and exclusively links the complete artifact on a
local filesystem supporting hard links. Never redirect stdout over a live
fleet file. The report includes the exact compiled fleet and its SHA-256,
so an operator can review before using it.

The example's digests pin the checked-in invented [base](fleet-catalog.base.example.json)
and [catalog](fleet-catalog.example.json) bytes. In real work record the
SHA-256 of the independently reviewed local inputs beforehand and supply those
known values; hashing unexpected data immediately before compiling it is not
a source-authenticity check. The script reads each file once, bounds it to
1 MiB, validates the exact pinned bytes, and neither discovers nor downloads
anything.

## Catalog schema (offline, not a runtime input)

The original base must be valid **fleet v1**. Recompile from the same approved
base, not from a prior generated v2. The root of the local catalog has exactly
`schema: "llmrouter-tariff-catalog-v1"`, `tariffs`, `overrides` and
`retain_v1_pairs` arrays, up to 4,096 total rows. Each tariff/override
declares a configured exact model/backend pair and complete five-lane
**absolute USD per million tokens** with verified operator assumptions:

```json
{
  "model_id": "example/cloud-large",
  "backend_id": "cloud-region-a",
  "valid_from": "2026-01-01T00:00:00Z",
  "valid_until": "2026-06-01T00:00:00Z",
  "rates": {
    "input_per_mtok": 10,
    "output_per_mtok": 2,
    "cache_read_per_mtok": 0.25,
    "cache_write_5m_per_mtok": 11,
    "cache_write_1h_per_mtok": 20
  },
  "provenance": {
    "source_ref": "fixture-a-first",
    "source_sha256": null,
    "recorded_at_utc": "2025-12-01T00:00:00Z"
  }
}
```

All values are invented. Use opaque non-sensitive source references, never
URLs, credentials or contract text. The referenced document's SHA is
**declared** (lowercase SHA-256 or explicit null); the compiler verifies the
catalog's bytes, not that document's contents/authenticity. Retain and verify
contract/source records separately. Each full row has one declared provenance
record; per-lane merging of source records is intentionally unsupported.

- Explicit UTC timestamps use whole seconds ending in `Z`. Intervals are
  half-open `[valid_from, valid_until)`; adjacent intervals are allowed,
  overlaps in the same layer are rejected even when not active. There is no
  implicit infinity or clock. The compiler selects at the explicit `--at`
  instant; selected rate sources recorded after that instant are refused.
- A complete explicitly authored `overrides` row replaces the whole tariff
  only within its interval. An active override supersedes a catalog row,
  not its backend factor or just one bucket; an expired override returns
  to a still-valid catalog row. Missing active records (gap/stale/future)
  or any active unknown rate fail compilation, including unknown overrides.
- A rate is a finite nonnegative number ≤ 1e9 or explicit `null` meaning
  **unknown**. The catalog parser preserves decimal values until conversion
  to existing binary64 runtime rates and rejects nonzero underflow to zero.
  Known zero is valid; all five lanes must have known rates on the selected
  record. This limitation is intentional even for a model whose cache tier
  is not used by the current policy; use explicit retain if the complete
  static v2 tariff cannot be established.
- Every base exact pair must have a tariff/override history or be explicitly
  listed in `retain_v1_pairs` as an object with only model/backend IDs.
  Retained pairs keep original model card and backend factor, not an inferred
  absolute tariff. Retention cannot coexist with tariff records for that pair.
  Catalog membership cannot grant routing eligibility. All-retain inputs
  are refused; keep the original v1 rather than emit an empty v2 override list.
- Only the existing flat five-rate v2 arithmetic is represented. Prompt-size
  tiers, conditional/service/batch/range pricing, additional write tiers,
  cache storage charges and provider lifecycle/refresh rules cannot be
  flattened safely (see e.g. [Gemini's pricing documentation](https://ai.google.dev/gemini-api/docs/pricing)).
  Extra fields, nested rates, numeric strings, provider-specific tariff
  conditions, duplicate JSON keys (including escaped spellings), unsupported
  version, and unknown pairs are rejected. This is a strict **operator local
  catalog format**, not a universal LiteLLM/vendor price-map importer.

For a separate, read-only comparison of deployment-specific lifecycle declarations
against the shared model cache metadata, use the [cache contract shape audit](cache-contract-audit.md).
It does not validate prices or cache residency.

## What to inspect

The JSON review report includes exact base/catalog/output byte digests, as-of
UTC, all exact pairs' selected layer/interval/declared source, existing
effective v1 rates (including the legacy backend factor), new absolute rates
and their per-lane difference. Reported differences are configured rate
assumptions, not observed bills. Retained pairs have zero rate difference;
legacy derived rate products may exceed the v2 absolute-rate range and are
reported without clipping, never copied as new overrides.

For the example the January cloud A and B effective base rates
(input/output/read/5m/1h) are `6/18/.6/7.5/12` vs
`8/24/.8/10/16`; compiled A `10/2/.25/11/20` and B `2/8/4/3/5` apply
without the old 1.5×/2× factors. June 1 atomically selects A's adjacent new
row and B's explicitly active temporary override; July 1 returns B to its
catalog row. All local-small rates retain the v1 behavior. Four fixed
existing synthetic eval cases total $0.01911 before June, $0.01801 during
the override and $0.01901 after. Those fixture estimates do not claim savings,
invoices, guaranteed quality or production spend.

The earliest future catalog/override interval boundary is
`catalog_next_boundary_utc`, a conservative **review deadline** (even
inactive-layer boundaries are included). Output is static; the runtime does
not check the deadline or know provenance/time validity. Recompile/review
before that deadline, or earlier if a source changes; do not silently use an
expired artifact. Confirm the saved fleet's exact digest equals the report.
Use a distinct reviewed state file/namespace and the existing [explicit
fleet configuration workflow](fleet-config.md). Rollback: stop/reconfigure
using the original pinned v1 or previously reviewed still-valid fleet and its
own state; never change deployed state or auto-roll out from compiler output.

## Optional read-only snapshot preflight

Before an operator uses or rolls back to a compiled snapshot, check the four
separately pinned artifacts and the intended check time. The verifier is a
source-checkout tool, not a deployment step or runtime expiry check. For the
invented June 1 example above, first save the exact compiler stdout as a
**new** `reviewed-report.json` in a scratch location, and emit
`reviewed-fleet.json` using `--emit-fleet`. Never redirect over a deployed
file or edit the JSON output. The fixture's exact known hashes are:

```sh
python -ISB llmrouter/scripts/verify_fleet_tariff_snapshot.py \
  --base docs/fleet-catalog.base.example.json \
  --base-sha256 5d0768b401d785526b6a98fe82ded5652c7f32214c11a7af456c0e3da8e03b3c \
  --catalog docs/fleet-catalog.example.json \
  --catalog-sha256 6fcaa4ae01f33b1a70715ce2397c1b3ad2e79995cc341403a11d0be3c4b4fc33 \
  --report reviewed-report.json \
  --report-sha256 48d6560903dedb91688d7cdf0e779cc209e2c66cb9acb464f5f08fcff02438a0 \
  --fleet reviewed-fleet.json \
  --fleet-sha256 bb813cbe6e27fe74a44f3ade549e526e067be47d55f8ab01b2cb56da3b57bfb3 \
  --at 2026-06-30T23:59:59Z
```

The same example refuses at `2026-07-01T00:00:00Z`, even if some or all
prices happen to remain unchanged. The tool reads the four regular files
once, checks their independently supplied byte pins, reproduces the
compiler's entire report and fleet at the report's original as-of UTC, and
requires exact byte equality. It does not trust a deadline, rate or
provenance field copied from an altered report. It accepts only
`as_of_utc <= check_at_utc < catalog_next_boundary_utc`, using the
**reproduced** conservative boundary. An absent deadline, malformed input,
changed catalog, tampered report/artifact, future-reviewed snapshot or
expired review is refused (exit 2, no stdout). A new review is needed even
for an adjacent equal-rate catalog record with different provenance: a
fleet hash alone cannot establish which review is current.

The verifier outputs only compact scope, dates and digests, writes no
files, uses no network, and adds no runtime or provider dependency. The
base, catalog and fleet each retain the 1 MiB limit; the expanded compiler
report can be up to 16 MiB for this preflight. Pin all four independently
reviewed bytes beforehand, use an explicitly chosen check time and the
same compiler format; a formatting edit or changed compiler output must be
reviewed again. Pins and declared source metadata are not signatures,
proof of human approval or when anyone reviewed a report, true provider
prices, proof of actual deployment or permission to dispatch traffic. For
example, a newly pinned report exactly equivalent to compiler output at
a different as-of within the same interval may pass; that does not prove
a new human review happened. This check does not substitute for
validating which configuration a running gateway actually uses.

## Compare fixed usage at two catalog instants

Before a tariff boundary, an operator may want to separate the effect of a
new flat price schedule from a change in traffic. The read-only comparison
command uses the **same declared traffic on the same exact pairs** twice.
It compiles both snapshots through the real compiler, without using a
prior report as input, then applies only the corresponding effective rates.
No route decisions, provider access, usage collection or deployment are made.

From repository root, using only the invented examples:

```sh
python -ISB llmrouter/scripts/compare_tariff_usage.py \
  --base docs/fleet-catalog.base.example.json \
  --base-sha256 5d0768b401d785526b6a98fe82ded5652c7f32214c11a7af456c0e3da8e03b3c \
  --catalog docs/fleet-catalog.example.json \
  --catalog-sha256 6fcaa4ae01f33b1a70715ce2397c1b3ad2e79995cc341403a11d0be3c4b4fc33 \
  --usage docs/tariff-usage.example.json \
  --usage-sha256 11c7dfd4d6e52914152d56c1b5bf56c42d667e0fa089d67a853c00b2fcbc9404 \
  --before 2026-05-31T23:59:59Z --after 2026-06-01T00:00:00Z
```

The [invented usage document](tariff-usage.example.json) declares the schema
`llmrouter-tariff-usage-v1`, `evidence` (`synthetic` or `operator_declared`)
and a nonempty `rows` list. Each row is one configured exact model/backend
pair with **five disjoint known counts**: ordinary (non-cached, non-write)
input, output, cache read, 5m cache write, and 1h cache write, each an
integer between 0 and 10^12 inclusive. Do not supply total input in the
ordinary-input field if it already includes reads or writes. The tool
cannot verify whether the declared buckets overlap in the original usage
source. Aggregate repeated pairs explicitly before authoring the file. Never
include raw prompts, user identifiers, URLs, credentials or contract text.

All three input files are byte-pinned, bounded to 1 MiB, and independently
reviewed by the operator. The usage list is limited to 4,096 rows, rejects
duplicate JSON fields, missing or null counts, numeric strings, duplicate
pairs and unknown pairs. Omitted pairs are *out of scope*, not evidence of
zero traffic; a reported zero for a declared row is not a missing price.
The compiler still requires valid known flat tariffs for both entire
snapshots (even when a targeted pair has declared zero usage). Both UTC
instants must be explicit and the second strictly later. Unknown prices,
gaps/expired intervals, unrepresentable conditional rates or unsupported
catalog fields fail the whole comparison (exit 2, no stdout).

The invented fixture's independent ledger is:

| Exact pair | Before estimated USD | After estimated USD | After minus before |
| --- | ---: | ---: | ---: |
| cloud-region-a / example/cloud-large | 13.25 | 12.25 | -1.00 |
| cloud-region-b / example/cloud-large | 5.45 | 4.18 | -1.27 |
| local-region-a / example/local-small | 0.30 | 0.30 | 0 |
| **Declared usage total** | **19.00** | **16.73** | **-2.27** |

The report gives the separate fleet and compiler report hashes, as-of times
and conservative next review deadlines; row-level selected layer and
provenance, rates and selection-change flags; every lane's estimate and
after-minus-before difference; plus totals and declared/omitted pair counts.
A selection change with equal prices remains visible even when both emitted
fleet hashes match. Amounts are decimal strings (no currency rounding),
computed with exact decimal arithmetic over the compiler's shortest decimal
representation of effective runtime binary64 rates. This includes the
retained v1 factor once, but never reapplies a factor to an absolute tariff.
They are not observed invoices, vendor price precision guarantees, evidence
of delivered traffic/cache hits or a forecast of savings from routing policy.
A real usage source must establish attribution, disjoint counts and coverage
separately. The comparison does not authorize any route or rollout, prove
human approval, or modify runtime configuration; it is intentionally only a
source-checkout tool.

## Verify the actual artifacts

```sh
python -m pytest -q llmrouter/tests/test_tariff_compiler.py llmrouter/tests/test_tariff_snapshot_preflight.py llmrouter/tests/test_tariff_usage_comparison.py
cd npm/llmrouter && npm run build
cd ../.. && python llmrouter/scripts/tariff_compiler_parity.py
```

The parity command compiles three TTL-independent UTC tariff snapshots,
loads each in the actual Python/Node SDK and evaluates one identical
configured fleet file through both existing CLIs. It checks the emitted
SHA-256, independent warm/cold price anchors and matching complete
non-timing reports. No real provider calls, dependency changes or arbitrary
current pricing claims.
