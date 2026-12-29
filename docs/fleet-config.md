# Explicit gateway fleet configuration

A gateway deployment knows the actual model IDs, deployment IDs, eligible
capabilities and negotiated pricing. The optional `llmrouter-fleet-v1` loader
lets an operator supply those facts to the decision engine, instead of mapping
arbitrary upstream models to bundled GPT/Claude price classes. It constructs
**only** the registries in the file and makes no network requests. No provider
credentials, upstream URLs, transport, automated discovery, or live price
synchronization are accepted or supplied. Gateway execution, policy checks,
credential selection, and actual billing remain authoritative.

The [example](fleet-config.example.json) uses **invented** model/backend IDs,
rates, priors and latency. Replace all of them with your approved deployment
mappings and calibrated assumptions. This is optional; default constructors
and the existing default sidecar remain unchanged. The HTTP sidecar can load the same file in both runtimes (see below).

## JSON input

- Root: `schema: "llmrouter-fleet-v1"`, nonempty `models`, nonempty `backends`.
  Each object key is checked; duplicate raw JSON object keys (including
  escaped spellings), unknown fields and duplicate identifiers are errors.
- Model required: `model_id`, `input_per_mtok`, `output_per_mtok`
  (USD per **million** tokens), `context_window` (tokens), `supports_tools`,
  `supports_vision`, `quality_prior`, `p50_latency_ms`, `cache`.
  Model `deployment` optionally describes where it runs (default `api`);
  `residency_tags` optionally lists model-level tags (default empty).
  The prior map must explicitly supply all seven workloads: `agent`, `chat`,
  `rag`, `batch`, `code`, `vision`, `unknown`; each number is 0–1
  and is a prior, **not** an actual quality score.
- Cache required: `read_mult`, `write_mult_5m`, `write_mult_1h`
  multiply ordinary input USD/Mtok (e.g. 0.1 read = 90% discount).
  Also `min_cacheable_tokens`, `ttl_options` (distinct supported tiers
  drawn from `"5m"`, `"1h"`), `ttl_refreshes_on_hit`,
  `supports_mixed_ttl`, and `max_breakpoints`.
  Mixed TTL needs both tiers and at least 2 breakpoints. The current engine
  may choose 5m, so 1h-only TTL declarations are rejected until that logic
  supports them. Empty TTL tiers require 0 breakpoints; for no cache discount, explicitly use neutral
  read/write multipliers of 1. Implicit cache discounts can still be
  represented with zero explicit breakpoints. TTL is a recommendation,
  not a gateway-applied provider cache marker; this loader does not change
  the engine's cache eligibility/affinity algorithms. The adapter must only
  apply supported TTL tiers and ignore suggestions on a model with no tiers.
- Backend required: `backend_id`, nonempty explicit `models` list of
  known model IDs, and `deployment` (one of `api`, `self_hosted`,
  `serverless`, `edge`; same enum for model metadata). Every configured
  model must appear in at least one backend. A model may have multiple
  backends. Empty/wildcard membership is rejected.
- Optional backend fields: `priority` (0; lower first),
  `timeout_s` (60), `max_concurrency` (64), `cold_start_risk` (0,
  unit interval), `cost_factor` (1, multiplier applied to model price)
  and `capacity_rps` (null, or positive). These are decision-engine
  assumptions; the gateway is responsible for real capacity and timeout
  enforcement. Do not set a shared model's price to one backend's contract
  and also apply that same discount in `cost_factor`.
- IDs and tags are 1–128 identifier-shaped ASCII characters. They must
  designate non-sensitive configuration identifiers accepted by the gateway,
  **never** secrets. URL delimiters, common URI scheme prefixes and
  user-info-shaped strings such as `name:pass@host` are rejected; ordinary
  model/version delimiters are allowed. Shape validation alone is not a
  credential scanner. Counts and context values are integral, numeric quantities finite and
  nonnegative (integers up to 2,147,483,647; general float estimates up to
  1,000,000,000; unit intervals where specified). Context and concurrency,
  timeout and provided rate cap must be positive. Prices may be explicitly
  zero. File loaders enforce valid UTF-8, JSON and a 1 MiB input limit.
- v1 intentionally does not load dynamic pricing schedules, token efficiency
  factors, provider-specific cache keys, transport credentials, or arbitrary
  metadata. The default neutral task-cost/fixed-list pricing behavior is used;
  model-level residency tags are an estimate/control hint, not an access grant.

Correct source of rates: the operator's provider contract, pricing tables and
invoices at a recorded timestamp; recalibrate quality/latency priors with
authorized external evaluations. Do not load an unknown/missing model as a
cheap default; fail before starting the custom router if the config is invalid.
A tenant's request cannot extend the configured fleet. The gateway must still
check its authenticated tenant/deployment allowlist and map only exact approved
recommendations to real provider destinations, including on fallback.

## Optional exact-pair tariffs (fleet v2)

Use the [invented fleet-v2 example](fleet-config.v2.example.json) when the same
model has different negotiated deployment rates. Both runtimes accept
`schema: "llmrouter-fleet-v2"` with the same required v1 models/backends plus
a nonempty `pair_tariffs` array. Every row is a complete, flat, absolute
USD-per-million-token tariff for one exact configured model/backend pair:

```json
{
  "model_id": "example/cloud-large",
  "backend_id": "cloud-region-a",
  "input_per_mtok": 10,
  "output_per_mtok": 2,
  "cache_read_per_mtok": 0.25,
  "cache_write_5m_per_mtok": 11,
  "cache_write_1h_per_mtok": 20
}
```

All five rates are required, finite and nonnegative (maximum 1e9); explicit
zero is valid, but null, partial rows, extra fields, duplicates and pairs
not in the configured membership are rejected. v1 does not accept this
field. The array cannot exceed the number of configured pairs. A complete
row **replaces** model rates, including cache read/write rates, for that
pair only. Its backend cost factor is not reapplied; a non-overridden pair
keeps the former model-card rate and factor. Base price schedules do not
alter an absolute pair override. Model capabilities, cache eligibility,
TTL recommendation and migration/no-oscillation safeguards remain unchanged.
An absolute rate cannot grant eligibility.

For the example's A and B: a 4,100-token uncached input plus an assumed
500-token output costs an estimated $0.042 on A and $0.0122 on B; if 4,000
of those input tokens were fully reusable at the declared read price, the
corresponding estimates are $0.003 and $0.0202. These hand-calculated
invented tariff scenarios illustrate why a single cheapest backend is
not always best; neither result is an observed invoice or a prediction
of an actual cache hit. Actual ranking also uses quality, latency,
constraints and existing session rules. The opt-in candidate reason
`price_source=pair_tariff` identifies the applied rate source.

The v2 format deliberately supports only the existing 5m/1h cache-tier
economics and static operator-supplied prices. Other provider write tiers,
storage charges, schedules, context/service tiers and effective-date changes
are not inferred or mapped. Review and update the file deliberately;
keep contract source/date separately. Use a separate state file and
restart/reload the operator's configured fleet when changing assumptions.

Live cost telemetry is distinct from estimated routing cost. Legacy usage
feedback cannot establish the actual served deployment after a fallback,
so a registry using pair tariffs conservatively leaves inferred usage
cost unpriced, including for unlisted pairs. Inspect cost coverage
(`cost_estimate`) rather than treating the compatibility subtotal zero
as free usage. Provider invoices/normalized authoritative gateway
observations remain separate. Do not use this data as billing or production
budget enforcement.

## Optional offline tariff compilation

The [byte-pinned operator catalog compiler](fleet-catalog-compiler.md) can
produce a reviewable static fleet-v2 snapshot from a local fleet-v1 base and
explicit flat tariff/override records at a UTC instant. It is a separate
source-checkout tool: current runtime schema and defaults are unchanged.

## Use the loader

Python (package source or installed package):

```python
from llmrouter import Router
from llmrouter.fleet_config import load_fleet

prices, backends = load_fleet("docs/fleet-config.example.json")
router = Router(prices=prices, backends=backends)  # decision-only, no transport
# router.decide(request) chooses an exact configured model/backend pair
```

Node, from a repository checkout after building `npm/llmrouter`:

```js
import { loadFleet } from "./npm/llmrouter/dist/fleet_config.js";
import { PolicyEngine } from "./npm/llmrouter/dist/index.js";

const { prices, backends } = loadFleet("docs/fleet-config.example.json");
const engine = new PolicyEngine(prices, backends);
```

The Node loader is also exported from the package as `loadFleet`. Both runtimes
expose a pure parsed-object constructor and strict text parser in their
respective modules (`parse_fleet` / `parseFleet`,
`parse_fleet_json` / `parseFleetJson`). Use the file/text parser for JSON
because externally parsed objects may already have lost duplicate keys.

The same example is consumed by both test suites through their actual decision
engines, checking explicit selected routes, cache price arithmetic, capability
filters, and config rejection; no billed provider calls are made.

## Run the sidecar with an explicit fleet

From the repository root, using the invented example only for local testing:

```bash
python -m llmrouter serve --host 127.0.0.1 --port 8787 --fleet-config docs/fleet-config.example.json
# OR, with the Node package installed:
npx llmprism serve --host 127.0.0.1 --port 8787 --fleet-config docs/fleet-config.example.json
```

The standalone Node entrypoint (`node npm/llmrouter/dist/serve.js`) accepts
the same flag after building. The server will reject invalid or unreadable
configuration before listening; it will not fall back to bundled prices if
an explicit fleet was requested. Without the flag, bundled behavior is
unchanged. Use a distinct `--state` file and calibrated quality checkpoint
for each configured fleet; never reuse a state file across unrelated fleets
or share one writable state file between sidecar processes.

Probe `/healthz` and `POST /decide` using the private authenticated
gateway-to-sidecar connection. Map exact configured symbolic pairs to actual
gateway provider deployments and revalidate them through gateway policy.
The sample's IDs and rates are illustrative, not executable provider
identifiers or current prices.
