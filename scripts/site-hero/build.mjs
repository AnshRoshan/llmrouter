import { build } from "esbuild";
import { fileURLToPath } from "node:url";
import { readFile, writeFile } from "node:fs/promises";
import { renderFallbackSvg } from "./optics.js";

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


// Generate the exact same illustrative paths in the no-WebGL fallback,
// replacing only the scoped SVG inside the author-owned website markup.
const htmlPath=pathTo("../../website/index.html");
const original=await readFile(htmlPath,"utf8");
const fallback=/<!-- OPTIC FALLBACK START -->[\s\S]*?<!-- OPTIC FALLBACK END -->/g;
if([...original.matchAll(fallback)].length!==1)throw Error("Missing unique optical fallback markers");
const updated=original.replace(fallback,`<!-- OPTIC FALLBACK START -->\n  ${renderFallbackSvg()}\n  <!-- OPTIC FALLBACK END -->`);
if(updated!==original)await writeFile(htmlPath,updated);
