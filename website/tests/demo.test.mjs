import assert from "node:assert/strict";
import test from "node:test";

// Exercise the actual deployed demo.js module and its Route button callback,
// backed by the shipped browser engine. The small DOM stub avoids needing a
// headless browser or external network in CI; this is not a layout test.
test("playground reuses only the current simulated session", async (t) => {
  const controls = new Map();
  for (const [id, value] of Object.entries({
    "demo-prompt": "Summarize this support request",
    "demo-system": "Stable system prefix. ".repeat(700),
    "demo-session": "session-a",
    "demo-workload": "Chat",
    "demo-gap": "60",
    "demo-pool": "all",
    "demo-route": "",
    "demo-out": "",
  })) {
    const listeners = new Map();
    controls.set(id, {
      value, innerHTML: "",
      addEventListener(event, handler) { listeners.set(event, handler); },
      click() { listeners.get("click")?.(); },
    });
  }
  const saved = globalThis.document;
  globalThis.document = { getElementById: (id) => controls.get(id) };
  t.after(() => {
    if (saved === undefined) delete globalThis.document;
    else globalThis.document = saved;
  });

  const selected = [];
  const savedHook = globalThis.route3DSetSelected;
  globalThis.route3DSetSelected = (model, backend) => selected.push([model, backend]);
  t.after(() => {
    if (savedHook === undefined) delete globalThis.route3DSetSelected;
    else globalThis.route3DSetSelected = savedHook;
  });

  await import("../demo.js");
  assert.equal(selected.length, 0, "initial illustration is not a user decision");
  const output = () => controls.get("demo-out").innerHTML;
  const route = () => controls.get("demo-route").click();
  assert.match(output(), /class="s-chip">new session</);
  route();
  assert.match(output(), /session reused/);
  assert.doesNotMatch(output(), /unroutable/);

  controls.get("demo-session").value = "session-b";
  route();
  assert.match(output(), /class="s-chip">new session</);
  route();
  assert.match(output(), /session reused/);

  controls.get("demo-pool").value = "anthropic";
  route();
  assert.match(output(), /class="dh-at">@anthropic<\/span>/);
  const receipt = output().match(/class="dh-model">([^<]+)<span class="dh-at">@([^<]+)<\/span>/);
  assert.ok(receipt, "decision receipt includes model and backend");
  assert.deepEqual(selected.at(-1), [receipt[1], receipt[2]], "hero follows the actual engine decision");
  assert.doesNotMatch(output(), /unroutable/);
});
