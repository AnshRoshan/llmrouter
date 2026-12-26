import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync, existsSync } from "node:fs";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const attrs = (pattern) => Array.from(html.matchAll(pattern), (m) => m[1]);

test("public entrypoint has unique IDs and every fragment and control target resolves", () => {
  // Match full attribute names, not ARIA compound names or script/style text.
  const ids = attrs(/\sid="([^"]+)"/g);
  assert.equal(new Set(ids).size, ids.length, "duplicate HTML ID");
  for (const target of [...attrs(/\shref="#([^"]+)"/g), ...attrs(/\saria-controls="([^"]+)"/g), ...attrs(/\saria-labelledby="([^"]+)"/g).flatMap(s => s.split(/\s+/))]) {
    assert.ok(ids.includes(target), `unresolved #${target}`);
  }
  for (const anchor of ["why","signal","quickstart","demo","concepts","cli","packages","integrations","community"]) {
    assert.ok(ids.includes(anchor), `public anchor #${anchor}`);
  }
});

test("local browser assets use Pages-compatible relative paths without remote scripts", () => {
  for (const path of [...attrs(/\ssrc="([^"]+)"/g), ...attrs(/<(?:link|image)\b[^>]*\bhref="([^"]+)"/g)]) {
    assert.ok(!path.startsWith("/") && !/^\w+:/.test(path), `expected project-relative local asset: ${path}`);
    assert.ok(existsSync(new URL("../" + path, import.meta.url)), path);
  }
});

test("source-first install controls copy the exact commands shown", () => {
  for (const panel of ["pip","npm"]) {
    const block = html.match(new RegExp('id="panel-' + panel + '"[^>]*>([\\s\\S]*?)</div>'))[1];
    const visible = block.match(/<code>([\s\S]*?)<\/code>/)[1];
    const copied = block.match(/data-copy="([^"]+)"/)[1];
    assert.equal(copied, visible);
    assert.ok(visible.startsWith("git clone https://github.com/AnshRoshan/llmrouter.git\n"));
    assert.ok(panel === "pip" ? visible.includes("python -m pip install ./llmrouter") :
      visible.includes("cd llmrouter/npm/llmrouter\nnpm ci\nnpm run build"));
  }
});
