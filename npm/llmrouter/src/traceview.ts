/**
 * Read-side of the flight recorder for the Node sidecar: the Prometheus
 * text-exposition endpoint and the live `/ui` dashboard — the TS mirror of
 * traceview.py's sidecar-facing half. Same metric names, same visual language
 * (the docs-site design tokens), zero dependencies, zero JS.
 */
import { VERSION } from "./version.js";

type Stats = Record<string, any>;

function esc(text: unknown): string {
  return String(text)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

const CSS = `
:root{--ink:#09090b;--panel:#111114;--raised:#17171b;--line:rgba(255,255,255,.08);
--bone:#f4f4f5;--dim:#71717a;--accent:#3b6bff;--accent-hi:#6b8fff;--ok:#2dd4a7}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--ink);color:var(--bone);font:15px/1.65 system-ui,sans-serif;padding:40px 24px}
.wrap{max-width:960px;margin:0 auto}
h1{font-size:22px;font-weight:650;letter-spacing:-.02em;margin-bottom:4px}
.sub{color:var(--dim);font:12px/1.6 ui-monospace,monospace;text-transform:uppercase;letter-spacing:.1em;margin-bottom:28px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:1px;
background:var(--line);border:1px solid var(--line);border-radius:10px;overflow:hidden}
.cell{background:var(--panel);padding:14px 16px}
.cell .k{font:10px/1.4 ui-monospace,monospace;text-transform:uppercase;letter-spacing:.1em;color:var(--dim)}
.cell .v{font:20px/1.3 ui-monospace,monospace;margin-top:4px}
.cell .v.acc{color:var(--accent-hi)} .cell .v.ok{color:var(--ok)}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:20px 22px;margin-bottom:16px}
.card h2{font:12px/1.6 ui-monospace,monospace;text-transform:uppercase;letter-spacing:.12em;color:var(--accent-hi);margin-bottom:14px}
table{width:100%;border-collapse:collapse;font-size:13.5px}
td,th{padding:7px 10px;text-align:left;border-bottom:1px solid var(--line)}
th{font:10px/1.4 ui-monospace,monospace;text-transform:uppercase;letter-spacing:.1em;color:var(--dim)}
td.num{font:13px/1.4 ui-monospace,monospace;text-align:right}
.foot{color:var(--dim);font:11px/1.6 ui-monospace,monospace;margin-top:24px}
`;

function page(title: string, subtitle: string, body: string, refresh = false): string {
  return `<!doctype html><html><head><meta charset='utf-8'>` +
    (refresh ? `<meta http-equiv='refresh' content='5'>` : "") +
    `<title>${esc(title)}</title><style>${CSS}</style></head>` +
    `<body><div class='wrap'><h1>${esc(title)}</h1>` +
    `<div class='sub'>${esc(subtitle)}</div>${body}</div></body></html>`;
}

function cell(k: string, v: unknown, cls = ""): string {
  return `<div class='cell'><div class='k'>${esc(k)}</div>` +
    `<div class='v ${cls}'>${esc(String(v))}</div></div>`;
}

function table(headers: string[], rows: (string | number)[][], numCols: number[] = []): string {
  const head = headers.map((h) => `<th>${esc(h)}</th>`).join("");
  const body = rows.map((r) => "<tr>" + r.map((v, i) =>
    `<td${numCols.includes(i) ? ` class='num'` : ""}>${esc(String(v))}</td>`
  ).join("") + "</tr>").join("");
  return `<table><tr>${head}</tr>${body}</table>`;
}

function liveCostView(stats: Stats): { subtotal: number | null; estimate: Stats | null } {
  const value = stats.cost_estimate;
  if (!value || typeof value !== "object"
    || ["usage_rows", "priced_rows", "unpriced_rows"].some(
      (name) => !Number.isSafeInteger(value[name]) || value[name] < 0)
    || value.priced_rows + value.unpriced_rows !== value.usage_rows) {
    return { subtotal: null, estimate: null };
  }
  const subtotal = value.available === true && typeof value.subtotal_usd === "number"
    && Number.isFinite(value.subtotal_usd) && value.subtotal_usd >= 0
    ? value.subtotal_usd : null;
  return { subtotal, estimate: value };
}

function formatCostSubtotal(subtotal: number | null): string {
  if (subtotal === null) return "unknown";
  if (subtotal > 0 && subtotal < 1e-6) return "<$0.000001";
  return `$${subtotal.toFixed(6)}`;
}

export function metricsText(stats: Stats): string {
  const sessions = stats.sessions ?? {};
  const backends = stats.backends ?? {};
  const out: string[] = [];
  const metric = (name: string, type: string, help: string,
    samples: [string, number][], ) => {
    out.push(`# HELP ${name} ${help}`, `# TYPE ${name} ${type}`);
    for (const [labels, value] of samples) out.push(`${name}${labels} ${value}`);
  };
  metric("llmrouter_decisions_total", "counter",
    "Routing decisions made since process start.",
    [["", stats.decisions ?? 0]]);
  const { subtotal, estimate } = liveCostView(stats);
  metric("llmrouter_cost_estimate_available", "gauge",
    "1 when any usage report has a usable modeled price.",
    [["", subtotal !== null ? 1 : 0]]);
  metric("llmrouter_cost_estimate_complete", "gauge",
    "1 when all tracked usage reports are priced; not coverage of all traffic.",
    [["", subtotal !== null && estimate?.complete === true ? 1 : 0]]);
  if (estimate) {
    for (const [field, name, help] of [
      ["usage_rows", "llmrouter_cost_usage_rows_total",
        "Usage reports considered for pricing since process start."],
      ["priced_rows", "llmrouter_cost_priced_rows_total",
        "Usage reports with usable modeled price since process start."],
      ["unpriced_rows", "llmrouter_cost_unpriced_rows_total",
        "Unpriced or unattributable usage reports since process start."],
    ]) metric(name, "counter", help, [["", estimate[field]]]);
  }
  if (subtotal !== null) metric("llmrouter_cost_usd_total", "counter",
    "Modeled subtotal of priced usage reports since process start; not billed cost.",
    [["", subtotal]]);
  metric("llmrouter_misroutes_total", "counter",
    "Judgements reported as misrouted.", [["", stats.misroutes ?? 0]]);
  metric("llmrouter_sessions", "gauge",
    "Live session-pinned conversations.", [["", sessions.sessions ?? 0]]);
  metric("llmrouter_cache_hit_rate", "gauge",
    "Mean observed provider cache hit rate across sessions.",
    [["", sessions.avg_hit_rate ?? 0]]);
  metric("llmrouter_backend_in_flight", "gauge",
    "Requests currently executing per backend.",
    Object.entries(backends).map(([bid, b]) =>
      [`{backend="${bid}"}`, (b as Stats).in_flight ?? 0] as [string, number]));
  metric("llmrouter_backend_circuit_open", "gauge",
    "1 when the backend's circuit breaker is open.",
    Object.entries(backends).map(([bid, b]) =>
      [`{backend="${bid}"}`, (b as Stats).circuit_open ?? 0] as [string, number]));
  metric("llmrouter_volatile_clients", "gauge",
    "Clients generating unbounded distinct fingerprints (cache-bug alarm).",
    [["", (stats.volatile_clients ?? []).length]]);
  return out.join("\n") + "\n";
}

export function renderLiveHtml(stats: Stats): string {
  const sessions = stats.sessions ?? {};
  const backends = stats.backends ?? {};
  const bySource = Object.entries(sessions.hit_rate_by_source ?? {});
  const { subtotal, estimate } = liveCostView(stats);
  const coverage = estimate
    ? `${estimate.priced_rows}/${estimate.usage_rows} usage reports priced. Modeled subtotal, not billed cost; unpriced or absent usage is excluded.`
    : "Pricing coverage unavailable in legacy stats.";
  const body =
    `<div class='grid'>` +
    cell("decisions", stats.decisions ?? 0) +
    cell("estimated cost subtotal", formatCostSubtotal(subtotal), "acc") +
    cell("misroutes", stats.misroutes ?? 0,
      Number(stats.misroutes ?? 0) === 0 ? "ok" : "") +
    cell("live sessions", sessions.sessions ?? 0) +
    cell("avg hit rate",
      `${(Number(sessions.avg_hit_rate ?? 0) * 100).toFixed(1)}%`, "ok") +
    `</div>` +
    `<p class='foot'>${esc(coverage)}</p>` +
    `<div class='card'><h2>cache hit rate by workload source</h2>` +
    (bySource.length > 0
      ? table(["source", "hit rate"],
        bySource.map(([k, v]) => [k, `${(Number(v) * 100).toFixed(1)}%`]), [1])
      : `<div class='foot'>no observed sessions yet</div>`) +
    `</div>` +
    `<div class='card'><h2>backends</h2>` +
    table(["backend", "in flight", "error rate", "ewma latency", "circuit"],
      Object.entries(backends).map(([bid, b]) => {
        const h = b as Stats;
        return [bid, String(Math.round(Number(h.in_flight ?? 0))),
          `${(Number(h.error_rate ?? 0) * 100).toFixed(1)}%`,
          `${Math.round(Number(h.ewma_latency_ms ?? 0))} ms`,
          h.circuit_open ? "OPEN" : "closed"];
      }), [1]) +
    `</div>` +
    `<div class='card'><h2>fleet</h2>` +
    table(["metric", "value"], [
      ["distinct fingerprints", stats.fingerprints ?? 0],
      ["volatile clients",
        (stats.volatile_clients ?? []).join(", ") || "none"],
      ["delegation pairs", Object.keys(stats.pairs ?? {}).join(", ") || "none"],
    ]) +
    `</div>`;
  return page("llmrouter live", `v${VERSION} · refreshes every 5s`, body, true);
}
