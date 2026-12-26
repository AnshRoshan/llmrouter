# Work on the project website

The project website is a static GitHub Pages site. Run this from the repository
root and open **http://localhost:8000/website/**:

```sh
python -m http.server 8000 --bind 127.0.0.1
```

No npm install, provider credentials or remote font service is needed to view
the checked-in site. Start with `website/index.html` for content and semantics,
`website/styles.css` for presentation, and `website/script.js` for the navigation
and document controls. All public assets use URLs relative to the project path.

The Overview, Playground, Quickstart, Integrations and Reference views have
shareable fragment URLs. In particular, the existing public `#demo` bookmark
opens the Playground and `#community` opens the contribution section. Check a
fresh address-bar load as well as in-page navigation when changing these.

### Check keyboard navigation and shared links

1. With the local server above running, open `/website/#demo`, then try
   `#community` and `#mission` in fresh tabs. Expect the Playground, the
   contribution section and the project roadmap respectively.
2. Open `/website/#reference/evidence` and follow the Command-line tools
   link. Check that `#reference/cli` shows the CLI chapter, moves focus to
   its heading and highlights only that chapter. Go Back to check that
   Evaluation & evidence is selected again. Each navigation menu should mark just
   Reference as the current page.
3. At `/website/#quickstart`, Tab to the Runtime selector. Use Left from
   the first tab to wrap to the last, then Right to return. Try End and
   Home. Repeat on the Example selector. Each keystroke should move focus,
   selection and the visible code together within that group, leaving the
   other group unchanged.

## Two independent browser components

- **Playground:** `website/demo.js` drives the real decision engine using
  illustrative local fleet and pricing data. The lens visualizes the returned
  choice; it must never choose on behalf of the engine. The site makes no
  provider call. For engine changes regenerate the checked-in browser modules
  and demo bundle as described in [Contributing](../CONTRIBUTING.md).
- **Hero:** edit `scripts/site-hero/hero.js` and `scripts/site-hero/optics.js`, not the generated bundle or fallback SVG. The
  small, separately locked build project is only for the illustration; it does
  not add dependencies to Python or Node routing packages. Rebuild from source:

  ```sh
  cd scripts/site-hero
  npm ci --ignore-scripts --no-audit --no-fund
  npm run build
  ```

  This produces `website/assets/hero/hero-bundle.js` and the matching
  inline fallback SVG in `website/index.html`. The original V6 prism's
  projected cross-section, wavelength entrance/exit paths and single
  selector plane share one deterministic geometry plan. The selector's
  major axis follows the exit face and is centered on the central
  wavelength; candidate rays join into a soft spectral surface, with only
  the selected route transmitted as a tapered, attenuated light ribbon.
  Dispersion is deliberately exaggerated in this illustrative slice:
  the colors represent candidate decisions, not measured refractive
  indices, a physical passive filter, or provider characteristics.
  Keep the bundled Three.js notice with the distributed asset; keep the font license notices
  with the self-hosted fonts. When editing motion, check a narrow screen,
  keyboard/pause controls, reduced motion, and the no-WebGL fallback.

## Test and promote

From the repository root, run `node --test website/tests/*.test.mjs`. Also
serve it locally and check all five views, run two requests in the same demo
session, change the candidate pool, and check the selected endpoint.

The Pages branch serves **the contents of `website/`**, not an enclosing
`website` directory. Promote the reviewed commit's index, CSS, browser scripts,
and complete `assets/` tree to the root of `gh-pages`, preserving their paths,
along with the root project LICENSE. Tests and authoring tools are not web
assets. Verify that direct fragment URLs work on the deployed project path
and that assets return 200. A website deployment is not a package release.
