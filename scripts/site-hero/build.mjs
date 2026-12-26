import { build } from "esbuild";
import { fileURLToPath } from "node:url";

// Ship a static, self-contained illustration. No browser CDN, runtime installation
// or package publication is needed. Three.js' license ships next to the bundle.
const pathTo = (name) => fileURLToPath(new URL(name, import.meta.url));
await build({
  entryPoints: [pathTo("./hero.js")],
  outfile: pathTo("../../website/assets/hero/hero-bundle.js"),
  bundle: true,
  minify: true,
  format: "iife",
  legalComments: "inline",
});
