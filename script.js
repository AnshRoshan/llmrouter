/* Static docs interactions. The live playground has its own ES module. */
(() => {
  "use strict";
  function tabs(selector, activate) {
    const controls = [...document.querySelectorAll(selector)];
    const select = (at, focus = false) => {
      controls.forEach((button, i) => {
        button.tabIndex = i === at ? 0 : -1;
        button.setAttribute("aria-selected", String(i === at));
        button.classList.toggle("active", i === at);
      });
      activate(controls[at], at);
      if (focus) controls[at].focus();
    };
    controls.forEach((button, i) => {
      button.addEventListener("click", () => select(i));
      button.addEventListener("keydown", (event) => {
        const destinations = {ArrowRight: (i + 1) % controls.length,
          ArrowLeft: (i + controls.length - 1) % controls.length, Home: 0, End: controls.length - 1};
        if (event.key in destinations) {
          event.preventDefault();
          select(destinations[event.key], true);
        }
      });
    });
    if (controls.length) select(0);
    return select;
  }

  tabs(".tabs .tab", (current) => {
    document.querySelectorAll(".install-command").forEach((panel) => {
      panel.hidden = panel.id !== current.getAttribute("aria-controls");
    });
  });

  document.querySelectorAll("[data-copy]").forEach((button) => {
    const label = button.textContent;
    let reset;
    button.addEventListener("click", async () => {
      clearTimeout(reset);
      try {
        await navigator.clipboard.writeText(button.dataset.copy);
        button.textContent = "copied";
      } catch {
        button.textContent = "select text";
      }
      reset = setTimeout(() => { button.textContent = label; }, 1500);
    });
  });

  const stages = [
    ["Classify", "Use a declared workload or infer it from request structure and prompt fingerprints. An optional configured classifier can handle abstentions.", ["Declared intent", "Local signals", "Optional classifier"]],
    ["Score", "Rank eligible model and backend pairs using estimated quality, cost, latency, migration cost and cache affinity. The gateway still enforces which deployments are allowed.", ["Eligible pairs", "Quality floor", "Cache economics"]],
    ["Decide", "Weigh the cost of moving a session against its expected remaining turns. Return a recommendation and cache tiers where the provider supports them.", ["Migration payback", "Session affinity", "Segment TTLs"]],
    ["Observe", "The gateway executes the request. In supported modes, a trusted host can report what actually served, so measured usage informs subsequent routing. A recommendation alone is not a delivery receipt.", ["Actual served pair", "Gateway telemetry", "Independent quality labels"]],
  ];
  let stage = 0;
  const selectStage = tabs(".pill-dot", (button, i) => {
    stage = i;
    const [title, description, facts] = stages[i];
    const get = (id) => document.getElementById(id);
    get("stage-plate").setAttribute("aria-labelledby", button.id);
    get("stage-count").textContent = `0${i + 1} / 04`;
    get("stage-title").textContent = title;
    get("stage-desc").textContent = description;
    get("stage-facts").replaceChildren(...facts.map((text) => {
      const li = document.createElement("li"); li.textContent = text; return li;
    }));
  });
  document.getElementById("stage-prev").addEventListener("click", () => selectStage((stage + 3) % 4));
  document.getElementById("stage-next").addEventListener("click", () => selectStage((stage + 1) % 4));

  const examples = {
    py: `from llmrouter import BackendSpec, Message, Router, RoutingRequest

# Example fleet; decide() does not contact a provider.
router = Router.with_defaults(extra_backends=[
    BackendSpec("example", models=("gpt-mini-class",)),
])
request = RoutingRequest(messages=(Message("user", "Hello"),))
decision = router.decide(request)
print(decision.model_id, decision.backend_id)`,
    ts: `// In npm/llmrouter after npm run build.
import {
  Message, RoutingRequest, WorkloadClass, buildEngine,
} from "./dist/index.js";

const engine = buildEngine();
const request = new RoutingRequest(
  [new Message("user", "Hello")], WorkloadClass.Chat,
);
const decision = engine.decide(request);
console.log(decision.modelId, decision.backendId);`,
    sh: `# Terminal 1: run one local source-built sidecar
python -m llmrouter serve --port 8787

# Terminal 2: ask for a recommendation, not execution
curl -s http://127.0.0.1:8787/decide \\
  -H 'content-type: application/json' \\
  -d '{"messages":[{"role":"user","content":"Hello"}],"workload":"chat"}'`,
  };
  tabs(".seg-b", (button) => {
    const panel = document.getElementById("qs-code");
    panel.textContent = examples[button.dataset.code];
    panel.setAttribute("aria-labelledby", button.id);
  });

  const menu = document.querySelector(".mobile-menu");
  menu.addEventListener("click", (event) => { if (event.target.closest("a")) menu.open = false; });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && menu.open) { menu.open = false; menu.querySelector("summary").focus(); }
  });
  document.addEventListener("click", (event) => { if (!menu.contains(event.target)) menu.open = false; });
  function revealAnchor() {
    const section = document.getElementById(location.hash.slice(1));
    if (section?.matches("details.ref-item")) section.open = true;
  }
  window.addEventListener("hashchange", revealAnchor);
  revealAnchor();
})();
