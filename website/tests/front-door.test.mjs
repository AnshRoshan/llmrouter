import test from "node:test";
import assert from "node:assert/strict";
import { runInNewContext } from "node:vm";
import { readFileSync, existsSync } from "node:fs";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const script = readFileSync(new URL("../script.js", import.meta.url), "utf8");
const demo = readFileSync(new URL("../demo.js", import.meta.url), "utf8");
const css = readFileSync(new URL("../styles.css", import.meta.url), "utf8");
const attrs = (pattern, value = html) => Array.from(value.matchAll(pattern), (m) => m[1]);

test("public entrypoint has unique IDs and links/control targets resolve", () => {
  const ids = attrs(/\sid="([^"]+)"/g);
  assert.equal(new Set(ids).size, ids.length, "duplicate HTML ID");
  for (const target of [
    ...attrs(/\shref="#([^"]+)"/g),
    ...attrs(/\saria-controls="([^"]+)"/g),
    ...attrs(/\saria-labelledby="([^"]+)"/g).flatMap(s => s.split(/\s+/)),
    ...attrs(/\sdata-clip="([^"]+)"/g),
  ]) assert.ok(ids.includes(target), `unresolved #${target}`);
  for (const anchor of [
    "top", "demo", "why", "signal", "quickstart", "concepts", "cli", "packages",
    "integrations", "community", "mission", "playground", "reference",
    "reference/why", "reference/signal", "reference/concepts", "reference/policies",
    "reference/cli", "reference/packages", "reference/evidence",
  ]) assert.ok(ids.includes(anchor), `public anchor #${anchor}`);
  assert.match(script, /demo:'playground'/);
  assert.match(script, /community:'home\/community'/);
  assert.match(script, /why:'reference\/why'/);
});

test("site assets are local, Pages-relative, and independently cacheable", () => {
  for (const path of [
    ...attrs(/\ssrc="([^"]+)"/g),
    ...attrs(/<(?:link|image)\b[^>]*\bhref="([^"]+)"/g),
    ...attrs(/url\((assets\/[^)]+)\)/g, css),
  ]) {
    assert.ok(!path.startsWith("/") && !/^\w+:/.test(path), `expected project-relative local asset: ${path}`);
    assert.ok(existsSync(new URL("../" + path, import.meta.url)), path);
  }
  assert.ok(!html.includes("data:font/"), "fonts are external local assets");
  assert.match(html, /<script type="module" src="demo\.js"><\/script>/);
  assert.match(demo, /from "\.\/assets\/engine\/policy\.js"/);
  assert.match(demo, /route3DSetSelected/);
});

function textContent(source) {
  return source.replace(/<[^>]*>/g, "").replace(/&(?:amp|lt|gt|quot|#39);/g,
    m => ({"&amp;":"&","&lt;":"<","&gt;":">","&quot;":'"',"&#39;":"'"}[m]));
}

test("source-first install controls reference the exact visible code", () => {
  for (const panel of ["pip","npm"]) {
    const codeId = "clip-" + panel;
    assert.match(html, new RegExp('data-clip="' + codeId + '"'));
    const code = html.match(new RegExp('<code id="' + codeId + '">([\\s\\S]*?)</code>'))[1];
    const visible = textContent(code).trim();
    assert.ok(visible.startsWith("git clone https://github.com/AnshRoshan/llmrouter.git\n"));
    assert.ok(panel === "pip" ? visible.includes("python -m pip install ./llmrouter") :
      visible.includes("cd llmrouter/npm/llmrouter\nnpm ci\nnpm run build"));
  }
  assert.match(script, /document\.getElementById\(b\.dataset\.clip\)\.textContent/);
});

test("unknown fragments, including inherited names, default to the overview", () => {
  for (const hash of ["#not-a-page", "#constructor", "#__proto__", "#toString/chapter", "#demo"]) {
    const views = ["home", "playground", "quickstart", "integrations", "reference"]
      .map(view => ({ dataset: { view } }));
    const element = { addEventListener() {}, focus() {} };
    const document = {
      querySelectorAll: selector => selector === "[data-view]" ? views : [],
      querySelector: () => element,
      getElementById: () => element,
      addEventListener() {},
    };
    const window = { addEventListener() {}, scrollTo() {} };
    runInNewContext(script, { document, window, location: { hash } });
    const expected = hash === "#demo" ? "playground" : "home";
    assert.deepEqual(views.filter(view => !view.hidden).map(view => view.dataset.view), [expected], hash);
  }
});
