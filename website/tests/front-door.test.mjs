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

// The install examples use literal command text and flat syntax-highlight
// spans. Validate that small grammar, rather than trying to sanitize HTML.
function quickstartCommandText(source) {
  const tokens = /<span class="(?:w|nb)">([^<>&]+)<\/span>|([^<>&]+)/gy;
  let consumed = 0;
  const parts = [];
  for (const token of source.matchAll(tokens)) {
    consumed += token[0].length;
    parts.push(token[1] ?? token[2]);
  }
  assert.equal(consumed, source.length, "unexpected quickstart code markup");
  return parts.join("");
}

test("quickstart code parser accepts only literal text and flat highlight spans", () => {
  assert.equal(quickstartCommandText('git<span class="w"> </span>clone\n<span class="nb">cd</span> repo'),
    "git clone\ncd repo");
  for (const invalid of [
    'git<<span class="w"> </span>>clone',
    'git<span class="w"><span class="nb"> </span></span>clone',
    'git<span class="w" hidden> </span>clone',
    'git<span class="w"> clone',
    'git </span>clone',
    'git <script>ignored</script>clone',
    'git <!-- ignored -->clone',
    'git &lt;span class="w"&gt;clone',
  ]) {
    assert.throws(() => quickstartCommandText(invalid), /unexpected quickstart code markup/);
  }
});

test("published quickstart precedes the unchanged source commands in each runtime panel", () => {
  const published = {
    pip: {
      release: "https://pypi.org/project/llmprism/0.6.0/",
      commands: ['python -m pip install llmprism',
        'python -m llmrouter explain --prompt "Refactor this function" --workload code'],
    },
    npm: {
      release: "https://www.npmjs.com/package/llmprism/v/0.3.0",
      commands: ['npm install llmprism',
        'npm exec -- llmrouter explain --prompt "Refactor this function" --workload code'],
    },
  };
  for (const [panel, release] of Object.entries(published)) {
    // Both install paths must stay within the existing runtime's tab panel.
    const htmlPanel = html.match(new RegExp('<div id="qp-' + panel +
      '"[^>]*>([\\s\\S]*?)</div>'))?.[1];
    assert.ok(htmlPanel, panel);
    const codeId = "clip-" + panel + "-published";
    const code = htmlPanel.match(new RegExp('<code id="' + codeId + '">([\\s\\S]*?)</code>'));
    assert.ok(code, codeId);
    assert.ok(htmlPanel.includes('href="' + release.release + '"'));
    assert.ok(htmlPanel.includes('data-clip="' + codeId + '"'));
    assert.equal(quickstartCommandText(code[1]), release.commands.join("\n"));
    const sourceIndex = htmlPanel.indexOf('<code id="clip-' + panel + '">');
    assert.ok(sourceIndex > code.index, "published commands must precede source commands");
  }
  assert.match(html, /published packages may not include later fixes or preview APIs/);
  assert.match(html, /This table describes the current source, not the published packages/);
  assert.match(html, /After the source installation above/);
});

test("source install controls reference the exact visible code", () => {
  const commands = {
    pip: ["cd llmrouter", "python -m pip install ./llmrouter"],
    npm: ["cd llmrouter/npm/llmrouter", "npm ci", "npm run build"],
  };
  for (const panel of ["pip","npm"]) {
    const codeId = "clip-" + panel;
    assert.match(html, new RegExp('data-clip="' + codeId + '"'));
    const code = html.match(new RegExp('<code id="' + codeId + '">([\\s\\S]*?)</code>'));
    assert.ok(code, "missing quickstart code block " + codeId);
    assert.equal(quickstartCommandText(code[1]),
      ["git clone https://github.com/AnshRoshan/llmrouter.git", ...commands[panel]].join("\n"));
  }
  assert.match(script, /document\.getElementById\(b\.dataset\.clip\)\.textContent/);
});

// Exercise the shipped handlers, using the site's own destinations and tab groups.
function loadPage(hash) {
  const location = { hash };
  const window = Object.assign(new EventTarget(), { scrollTo() {} });
  const document = new EventTarget();
  function element(dataset = {}) {
    return Object.assign(new EventTarget(), {
      dataset,
      setAttribute(key, value) { this[key] = value; },
      removeAttribute(key) { delete this[key]; },
      focus() { document.activeElement = this; },
    });
  }

  const views = attrs(/data-view="([^"]+)"/g).map(view => element({ view }));
  const menus = attrs(/<nav\b[^>]*>([\s\S]*?)<\/nav>/g)
    .map(nav => attrs(/data-dest="([^"]+)"/g, nav).map(dest => element({ dest })))
    .filter(links => links.length);
  const links = attrs(/data-ch="([^"]+)"/g).map(ch => element({ ch }));
  const chapters = attrs(/data-content="([^"]+)"/g).map(content => {
    const heading = element();
    return Object.assign(element({ content }), { querySelector: () => heading });
  });
  const panels = new Map(attrs(/id="(qp-[^"]+)"/g).map(id => ["#" + id, { hidden: true }]));
  const groups = attrs(/<div [^>]*class="switch"[^>]*>([\s\S]*?)<\/div>/g).map(group => {
    const buttons = attrs(/<button\b([^>]+)>/g, group).map(tag => {
      const [panel] = attrs(/data-panel="([^"]+)"/g, tag);
      const [controls] = attrs(/aria-controls="([^"]+)"/g, tag);
      return Object.assign(element({ panel }), { controls });
    });
    return { buttons, querySelectorAll: () => buttons };
  });

  const collections = {
    "[data-view]": views, "[data-dest]": menus.flat(), "[data-ch]": links,
    "[data-content]": chapters, ".switch": groups,
  };
  document.querySelectorAll = selector => collections[selector] ?? [];
  document.getElementById = () => element();
  document.querySelector = selector => {
    const name = selector.match(/^\[data-content="([^"]+)"\]$/)?.[1];
    if (name) return chapters.find(c => c.dataset.content === name);
    if (selector.startsWith("#qp-")) return panels.get(selector);
    if (selector === "#community" || selector === ".plan")
      return { scrollIntoView() { document.scrolled = selector; } };
    return element();
  };
  runInNewContext(script, { document, window, location, requestAnimationFrame: fn => fn() });
  return {
    document, groups, panels,
    navigate(next) {
      location.hash = next;
      window.dispatchEvent(new Event("hashchange"));
    },
    check(page, chapter) {
      assert.deepEqual(views.filter(v => !v.hidden).map(v => v.dataset.view), [page]);
      assert.equal(menus.length, 2);
      for (const menu of menus) {
        assert.deepEqual(menu.filter(a => a["aria-current"] === "page").map(a => a.dataset.dest), [page]);
      }
      if (chapter) {
        assert.deepEqual(chapters.filter(c => !c.hidden).map(c => c.dataset.content), [chapter]);
        assert.deepEqual(links.filter(a => a["aria-current"] === "location").map(a => a.dataset.ch), [chapter]);
      }
    },
  };
}

test("fresh bookmarks select the right view, section and reference chapter", () => {
  loadPage("#demo").check("playground");
  for (const [hash, target] of [["#community", "#community"], ["#mission", ".plan"]]) {
    const site = loadPage(hash);
    site.check("home");
    assert.equal(site.document.scrolled, target, hash);
  }
  for (const chapter of ["evidence", "cli"]) loadPage("#reference/" + chapter).check("reference", chapter);
});

test("unknown fragments, including inherited names, default to the overview", () => {
  for (const hash of ["#not-a-page", "#constructor", "#__proto__", "#toString/chapter"]) {
    loadPage(hash).check("home");
  }
});

test("hash changes replace the previous current page and chapter", () => {
  const site = loadPage("#demo");
  for (const chapter of ["evidence", "cli"]) {
    site.navigate("#reference/" + chapter);
    site.check("reference", chapter);
  }
  site.navigate("#community");
  site.check("home");
  assert.equal(site.document.scrolled, "#community");
});

test("Quickstart keyboard selection moves focus and reveals just the matching panel per group", () => {
  const { document, groups, panels } = loadPage("#quickstart");
  assert.equal(groups.length, 2);
  for (const { buttons } of groups) {
    const last = buttons.length - 1;
    assert.ok(last >= 1);
    buttons[0].focus();
    const steps = [
      ["ArrowLeft", last], ["ArrowRight", 0], ["ArrowRight", 1],
      ["ArrowLeft", 0], ["End", last], ["Home", 0],
    ];
    for (const [key, index] of steps) {
      const event = Object.assign(new Event("keydown", { cancelable: true }), { key });
      document.activeElement.dispatchEvent(event);
      assert.ok(event.defaultPrevented, key);
      assert.equal(document.activeElement, buttons[index], key);
      buttons.forEach((button, i) => {
        assert.equal(button.tabIndex, i === index ? 0 : -1, key);
        assert.equal(button["aria-selected"], String(i === index), key);
        assert.equal(panels.get("#" + button.controls).hidden, i !== index, key);
      });
    }
  }
});
