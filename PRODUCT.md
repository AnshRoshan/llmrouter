# PRODUCT.md — llmrouter docs site

## Context (inferred from the explicit brief; labeled per skill rules)
- **Product**: llmrouter — cache-aware LLM routing engine. Python package
  (decision + execution + learning), zero-dep Node decision engine, HTTP
  decide-sidecar. Repo: github.com/AnshRoshan/llmrouter.
- **Surface**: `website/` static docs/landing site (GitHub Pages), including a
  live in-browser demo running the real TypeScript engine.
- **Visitor mode**: Persuade (landing) carrying Read sections (concepts, CLI,
  parity). Visitor: backend/ML platform engineers paying LLM bills.
- **Action wanted**: `pip install llmrouter` / `npm install llmrouter`, open
  the playground, read the source.
- **Proof that exists**: paired test suites and covered cross-runtime parity
  fixtures, tested formula examples (R*=4.75 subsequent turns with 5m writes
  and unit backend factors, 6 total Sonnet-to-Haiku requests at equal read multipliers; E*=0.652), local engine demo
  with simulated session affinity. These do not establish universal parity,
  measured provider quality, latency SLAs, or a live customer savings rate.
  A 30–40% savings figure at at most 2% quality loss is a research target,
  not an llmrouter benchmark or guarantee. The HTTP sidecar recommends the
  route; existing gateways own execution and operational management.
- **Pinned brief (user)**: composition from IDEA design 1 (ink console hero,
  editorial rows, sticky stage viewer, bento, strip carousel, CTA band),
  color from IDEA design 1 (near-black zinc ground, soft matte surfaces,
  electric-blue #3b6bff single accent, Outfit + Plus Jakarta Sans), smooth radii — no
  blocky squares. The pin overrides concept rolls and aesthetic defaults.
- **Assets**: no photography available; hero visual is an honest SVG console
  labeled "illustrative fleet, synthetic scores".

- **Playground engine refresh**: after changing shared TypeScript routing
  logic, run `npm run build`, `node scripts/sync-engine.mjs`, and
  `npm run build:demo` from `npm/llmrouter`. Commit the generated
  `website/assets/engine/` modules and `website/assets/llmrouter-demo.js`
  together rather than editing them by hand. CI regenerates and rejects a
  stale asset diff.
- **Playground regression check**: run `node --test website/tests/*.test.mjs`
  from the repository root; it exercises the deployed demo script using its
  real bundled routing engine and Route button callback, with a minimal DOM
  stub. This is a functional check, not a browser-layout or provider test.
