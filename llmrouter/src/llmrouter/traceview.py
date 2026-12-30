"""Read-side of the flight recorder: inspect, summarize, export, render.

The write side (trace.py) optimizes for append speed and compressibility.
This module optimizes for HUMANS: stream a trace (active + gzipped history,
order-preserving) into an aggregate, a CSV for spreadsheets, or a
self-contained HTML report. Zero dependencies — the HTML is inline CSS/SVG
with no JS, no CDN, and renders offline in any browser.

Shared by `llmrouter trace ...` (the CLI) and the sidecar's live `/ui`
endpoint, which renders the same visual language from a `stats()` snapshot.
"""
from __future__ import annotations

import csv
import gzip
import json
import math
import os
import statistics
from collections import Counter, deque
from datetime import datetime
from typing import Any, BinaryIO, Iterator, Mapping, Sequence

from .trace import _segment

#: The report's visual language = the docs-site design tokens (DESIGN.md):
#: near-black zinc ground, one electric-blue accent, mono for every number.
_CSS = """
:root{--ink:#09090b;--panel:#111114;--raised:#17171b;--line:rgba(255,255,255,.08);
--line2:rgba(255,255,255,.14);--bone:#f4f4f5;--mute:#a1a1aa;--dim:#71717a;
--accent:#3b6bff;--accent-hi:#6b8fff;--ok:#2dd4a7;--bad:#f0576a}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--ink);color:var(--bone);font:15px/1.65 'Segoe UI',system-ui,
sans-serif;padding:40px 24px}
.wrap{max-width:960px;margin:0 auto}
h1{font-size:22px;font-weight:650;letter-spacing:-.02em;margin-bottom:4px}
.sub{color:var(--dim);font:12px/1.6 ui-monospace,'Cascadia Mono',Consolas,monospace;
text-transform:uppercase;letter-spacing:.1em;margin-bottom:28px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;
padding:20px 22px;margin-bottom:16px}
.card h2{font:12px/1.6 ui-monospace,monospace;text-transform:uppercase;
letter-spacing:.12em;color:var(--accent-hi);margin-bottom:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:1px;
background:var(--line);border:1px solid var(--line);border-radius:10px;overflow:hidden}
.cell{background:var(--panel);padding:14px 16px}
.cell .k{font:10px/1.4 ui-monospace,monospace;text-transform:uppercase;
letter-spacing:.1em;color:var(--dim)}
.cell .v{font:20px/1.3 ui-monospace,monospace;color:var(--bone);margin-top:4px}
.cell .v.acc{color:var(--accent-hi)} .cell .v.ok{color:var(--ok)}
table{width:100%;border-collapse:collapse;font-size:13.5px}
td,th{padding:7px 10px;text-align:left;border-bottom:1px solid var(--line)}
th{font:10px/1.4 ui-monospace,monospace;text-transform:uppercase;letter-spacing:.1em;
color:var(--dim)} td.num{font:13px/1.4 ui-monospace,monospace;text-align:right}
.bar{height:10px;border-radius:99px;background:var(--accent);min-width:2px}
.barrow{display:grid;grid-template-columns:170px 1fr 70px;gap:12px;align-items:center;
padding:5px 0}
.barrow .name{font:12.5px/1.4 ui-monospace,monospace;color:var(--mute);
overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.barrow .n{font:12.5px/1.4 ui-monospace,monospace;color:var(--bone);text-align:right}
.track{background:var(--raised);border-radius:99px;height:10px;overflow:hidden}
.foot{color:var(--dim);font:11px/1.6 ui-monospace,monospace;margin-top:24px}
"""


def _mono(x: float) -> str:
    return f"{x:,.4f}".rstrip("0").rstrip(".")


def _history_segments(path: str) -> list[str]:
    segments = []
    i = 1
    # Follow the writer's exact naming contract, including paths without
    # a .jsonl suffix. Scan until a gap rather than assuming its max_files.
    while os.path.exists(segment := _segment(path, i)):
        segments.append(segment)
        i += 1
    segments.reverse()  # highest index (oldest) first
    return segments


def iter_events(path: str) -> Iterator[dict[str, Any]]:
    """Yield events oldest-first across contiguous gzipped history segments
    (highest index = oldest), then the active file."""
    yield from _read_segments([(s, True) for s in _history_segments(path)] + [(path, False)])


def _read_segments(sources: Sequence[tuple[str, bool]]) -> Iterator[dict[str, Any]]:
    for src, is_gz in sources:
        opener = gzip.open if is_gz else open
        try:
            with opener(src, "rt", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue  # a torn final line never blocks the reader
        except (OSError, gzip.BadGzipFile):
            continue


def _priced_usage_cost(row: Mapping[str, Any]) -> float | None:
    """A known nonnegative modeled price, distinct from unpriced usage."""
    value = row.get("cost_usd")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        amount = float(value)
    except (OverflowError, ValueError):
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


def format_cost_subtotal(value: float | None) -> str:
    """Format a priced usage subtotal without rounding tiny prices to zero."""
    if value is None or not math.isfinite(value):
        return "unknown"
    if 0 < value < 1e-6:
        return "<$0.000001"
    return f"${value:,.6f}"


def summarize(path: str) -> dict[str, Any]:
    """One streaming pass -> the aggregate behind `trace summarize`/`report`.

    Usage events carry provider counters, cost priced off the cards (not a
    billing export) and measured latency when available; decision events carry
    the pick and its estimate.
    """
    events = Counter()
    mix: Counter = Counter()
    per_wl: Counter = Counter()
    reasons: Counter = Counter()
    sessions: Counter = Counter()
    first_ts = last_ts = None
    cost_total = 0.0
    priced_rows = 0
    cache_read = cache_write = cache_miss = 0
    latencies: list[float] = []
    reused = switched = 0
    outcome_sum = 0.0
    outcome_n = 0

    for row in iter_events(path):
        event = row.get("event")
        events[event or "?"] += 1
        ts = row.get("ts")
        if ts:
            first_ts = first_ts or ts
            last_ts = ts
        if event == "decision":
            mix[row.get("model_id", "?")] += 1
            per_wl[row.get("workload", "?")] += 1
            if row.get("reused_session"):
                reused += 1
            if row.get("switched"):
                switched += 1
            sessions[row.get("session_key", "?")] += 1
            for r in row.get("reasons") or []:
                reasons[r] += 1
        elif event == "usage":
            cost = _priced_usage_cost(row)
            if cost is not None:
                cost_total += cost
                priced_rows += 1
            cache_read += row.get("cache_read_tokens") or 0
            writes = row.get("cache_write_tokens") or 0
            cache_write += writes
            misses = row.get("cache_miss_tokens")
            # New adapters explicitly report misses, including unbilled misses
            # on implicit caches. Older traces used cache writes as a proxy.
            cache_miss += misses if misses is not None else writes
            lat = row.get("latency_ms")
            if isinstance(lat, (int, float)):
                latencies.append(float(lat))
        elif event == "feedback":
            oc = row.get("outcome", 1)
            value = 1.0 if oc in (1, True, "1", "true") else \
                0.0 if oc in (0, False, "0", "false") else \
                float(oc) if isinstance(oc, (int, float)) else 0.5
            outcome_sum += value
            outcome_n += 1

    cache_total = cache_read + cache_miss
    usage_rows = events.get("usage", 0)
    # Preserve sub-micro-dollar prices rather than silently rounding to zero.
    priced_total = None
    if priced_rows and math.isfinite(cost_total):
        priced_total = (cost_total if 0 < cost_total < 1e-6
                        else round(cost_total, 6))
    return {
        "file": path,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "events": dict(events),
        "routing_mix": dict(mix.most_common()),
        "per_workload": dict(per_wl.most_common()),
        "sessions": {
            "distinct": len(sessions),
            "reused_turns": reused,
            "switches": switched,
            "top": sessions.most_common(10),
        },
        "cache": {
            "read_tokens": cache_read,
            "write_tokens": cache_write,
            "miss_tokens": cache_miss,
            "hit_rate": round(cache_read / cache_total, 4) if cache_total else None,
        },
        "cost_usd": priced_total,  # subtotal of priced rows, not provider billing
        "cost_coverage": {
            "usage_rows": usage_rows,
            "priced_rows": priced_rows,
            "unpriced_rows": usage_rows - priced_rows,
        },
        "latency_ms": {
            "n": len(latencies),
            "p50": round(statistics.median(latencies), 2) if latencies else None,
            "p95": (round(sorted(latencies)[max(0, min(len(latencies) - 1,
                     int(len(latencies) * 0.95 + 0.999) - 1))], 2)
                    if latencies else None),
        },
        "outcomes": {
            "count": outcome_n,
            "mean": round(outcome_sum / outcome_n, 4) if outcome_n else None,
        },
        "top_reasons": reasons.most_common(10),
    }


def export_csv(path: str, out_path: str) -> int:
    """Flatten decision events into CSV (the spreadsheet-friendly export).
    Usage/feedback rows are NOT flattened — their schema is nested and the
    CSV exists for human slicing, not for re-training. Returns rows written."""
    columns = [
        "ts", "request_id", "model_id", "backend_id", "workload",
        "workload_source", "session_key", "is_first_turn", "reused_session",
        "switched", "n_candidates", "picked_quality", "picked_score",
        "picked_cost_usd", "turn_index", "client_id", "reasons", "ttl", "text",
    ]
    rows = 0
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(columns)
        for row in iter_events(path):
            if row.get("event") != "decision":
                continue
            picked = row.get("picked") or {}
            writer.writerow([
                row.get("ts", ""),
                row.get("request_id", ""),
                row.get("model_id", ""),
                row.get("backend_id", ""),
                row.get("workload", ""),
                row.get("workload_source", ""),
                row.get("session_key", ""),
                row.get("is_first_turn", ""),
                row.get("reused_session", ""),
                row.get("switched", ""),
                row.get("n_candidates", ""),
                picked.get("quality", ""),
                picked.get("score", ""),
                picked.get("cost_usd", ""),
                row.get("turn_index", ""),
                row.get("client_id", ""),
                "|".join(row.get("reasons") or []),
                "|".join(f"{k}={v}"
                         for k, v in (row.get("ttl_by_segment") or {}).items()),
                row.get("text", ""),
            ])
            rows += 1
    return rows


def find_event(path: str, *, line_no: int | None = None,
               request_id: str | None = None) -> tuple[int, dict[str, Any]] | None:
    """One event by physical line number (across segments, counting the active
    file as the tail) or by request_id. Returns (global_line_no, row)."""
    global_no = 0
    for row in iter_events(path):
        global_no += 1
        if line_no is not None and global_no == line_no:
            return global_no, row
        if request_id is not None and row.get("request_id") == request_id:
            return global_no, row
    return None


def _complete_rows(fh: BinaryIO) -> Iterator[dict[str, Any]]:
    """Read only newline-terminated records, leaving a partial row unread."""
    while True:
        pos = fh.tell()
        line = fh.readline()
        if not line.endswith(b"\n"):
            fh.seek(pos)
            return
        try:
            yield json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue


def _follow_active(path: str, poll_s: float, fh: BinaryIO | None = None
                   ) -> Iterator[dict[str, Any]]:
    import time

    try:
        while True:
            try:
                if fh is None:
                    fh = open(path, "rb")
                yield from _complete_rows(fh)
                # Drain the old descriptor first. At EOF, check the name,
                # not just its size: rotation can replace it with a larger file.
                try:
                    active = os.stat(path)
                except FileNotFoundError:
                    # Keep the old descriptor until its replacement appears.
                    pass
                else:
                    if (not os.path.samestat(active, os.fstat(fh.fileno()))
                            or active.st_size < fh.tell()):
                        fh.close()
                        fh = None
                        continue
            except OSError:
                if fh is not None:
                    fh.close()
                    fh = None
            time.sleep(poll_s)
    finally:
        if fh is not None:
            fh.close()


def follow_events(path: str, poll_s: float = 0.5) -> Iterator[dict[str, Any]]:
    """Follow the active file from byte zero, reopening on observed rotation.

    This is best effort: multiple rotations between polls or a truncate and
    regrow past the old offset can lose records.
    """
    yield from _follow_active(path, poll_s)


def tail_follow_events(path: str, n: int, poll_s: float = 0.5
                       ) -> Iterator[dict[str, Any]]:
    """Yield the retained tail once, then follow from the same active cursor.

    Archive enumeration is best effort during concurrent rotation.
    """
    recent = deque(_read_segments([(s, True) for s in _history_segments(path)]),
                   maxlen=max(1, n))
    fh = None
    try:
        try:
            fh = open(path, "rb")
            recent.extend(_complete_rows(fh))
        except OSError:
            if fh is not None:
                fh.close()
                fh = None
        yield from recent
        yield from _follow_active(path, poll_s, fh)
    finally:
        if fh is not None:
            fh.close()


def _bars(items: Sequence[tuple[str, int]]) -> str:
    if not items:
        return '<div class="foot">no data yet</div>'
    peak = max(n for _, n in items) or 1
    out = []
    for name, n in items:
        out.append(
            f'<div class="barrow"><span class="name">{_esc(name)}</span>'
            f'<span class="track"><span class="bar" '
            f'style="width:{n / peak * 100:.1f}%"></span></span>'
            f'<span class="n">{n}</span></div>')
    return "".join(out)


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]],
           num_cols: Sequence[int] = ()) -> str:
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = []
    for r in rows:
        cells = []
        for i, v in enumerate(r):
            cls = ' class="num"' if i in num_cols else ""
            cells.append(f"<td{cls}>{_esc(str(v))}</td>")
        body.append(f"<tr>{''.join(cells)}</tr>")
    return f"<table><tr>{head}</tr>{''.join(body)}</table>"


def _esc(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _page(title: str, subtitle: str, body: str) -> str:
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<title>" + _esc(title) + "</title><style>" + _CSS + "</style>"
            "</head><body><div class='wrap'>"
            f"<h1>{_esc(title)}</h1><div class='sub'>{_esc(subtitle)}</div>"
            + body + "</div></body></html>")


def _cost_over_time_svg(path: str) -> str:
    """Priced usage subtotal per minute; unpriced rows are not zero bars."""
    buckets: Counter = Counter()
    for row in iter_events(path):
        if row.get("event") != "usage":
            continue
        cost = _priced_usage_cost(row)
        if cost is None:
            continue
        try:
            minute = datetime.fromisoformat(str(row["ts"]).replace("Z", "+00:00")
                                            ).strftime("%Y-%m-%d %H:%M")
        except (ValueError, KeyError):
            continue
        buckets[minute] += cost
    minutes = sorted(minute for minute, amount in buckets.items()
                     if math.isfinite(amount))
    if not minutes:
        return '<div class="foot">no priced usage rows to plot</div>'
    peak = max(buckets[minute] for minute in minutes) or 1e-12
    span_w, span_h, bw = 900, 90, max(3, 880 // max(1, len(minutes)))
    bars = []
    for i, m in enumerate(minutes):
        h = buckets[m] / peak * (span_h - 16)
        bars.append(f"<rect x='{6 + i * bw:.0f}' y='{span_h - 6 - h:.0f}' "
                    f"width='{bw - 2}' height='{max(1, h):.0f}' fill='#3b6bff' "
                    f"rx='2'><title>{_esc(m)}  {_esc(format_cost_subtotal(buckets[m]))}</title></rect>")
    return (f"<svg viewBox='0 0 {span_w} {span_h}' style='width:100%;display:block'>"
            + "".join(bars)
            + f"<text x='6' y='{span_h - 6 + 0}' fill='#71717a' font-size='10' "
              f"font-family='monospace'>{_esc(minutes[0])} → {_esc(minutes[-1])}"
              f"</text></svg>")


def render_report_html(summary: Mapping[str, Any]) -> str:
    """`llmrouter trace report` — the whole flight recorder, one HTML file."""
    events = summary.get("events", {})
    cache = summary.get("cache", {})
    lat = summary.get("latency_ms", {})
    decisions = events.get("decision", 0)
    coverage = summary.get("cost_coverage")
    if isinstance(coverage, Mapping):
        priced = coverage.get("priced_rows", 0)
        total = coverage.get("usage_rows", 0)
        cost_note = (f"{priced}/{total} usage rows priced from configured cards. "
                     "Subtotal excludes unpriced rows; it is not a billed amount.")
    else:
        cost_note = "Pricing coverage unavailable in this older summary."
    body = [
        "<div class='grid'>",
        _cell("decisions", decisions),
        _cell("modeled cost subtotal",
              format_cost_subtotal(_priced_usage_cost(summary)), "acc"),
        _cell("cache hit rate",
              f"{cache.get('hit_rate') * 100:.1f}%" if cache.get("hit_rate")
              is not None else "n/a", "ok"),
        _cell("latency p50 / p95",
              f"{lat.get('p50') or 'n/a'} / {lat.get('p95') or 'n/a'} ms"),
        _cell("sessions", summary.get("sessions", {}).get("distinct", 0)),
        _cell("feedback", summary.get("outcomes", {}).get("count", 0)),
        "</div>",
        "<div class='card'><h2>routing mix</h2>",
        _bars(list(summary.get("routing_mix", {}).items())), "</div>",
        "<div class='card'><h2>workload split</h2>",
        _bars(list(summary.get("per_workload", {}).items())), "</div>",
        "<div class='card'><h2>priced usage subtotal over time ($/minute)</h2>",
        "<p class='foot'>" + _esc(cost_note) + "</p>",
        _cost_over_time_svg(str(summary.get("file", ""))), "</div>",
        "<div class='card'><h2>top reasons</h2>",
        _table(["reason", "count"],
               [[r, n] for r, n in summary.get("top_reasons", [])], [1]),
        "</div>",
        "<div class='card'><h2>busiest sessions</h2>",
        _table(["session key", "turns"],
               [[k, n] for k, n in summary.get("sessions", {}).get("top", [])],
               [1]),
        "</div>",
    ]
    window = f"{summary.get('first_ts', '?')} → {summary.get('last_ts', '?')}"
    return _page("llmrouter trace report", window, "".join(body))


def _cell(k: str, v: Any, cls: str = "") -> str:
    return (f"<div class='cell'><div class='k'>{_esc(k)}</div>"
            f"<div class='v {cls}'>{_esc(str(v))}</div></div>")


def _live_cost_view(stats: Mapping[str, Any]) -> tuple[float | None, Mapping[str, Any] | None]:
    """Do not infer pricing availability from the historical numeric field."""
    estimate = stats.get("cost_estimate")
    if (not isinstance(estimate, Mapping)
            or any(type(estimate.get(name)) is not int or estimate[name] < 0
                   for name in ("usage_rows", "priced_rows", "unpriced_rows"))
            or estimate["priced_rows"] + estimate["unpriced_rows"] != estimate["usage_rows"]):
        return None, None
    subtotal = (_priced_usage_cost({"cost_usd": estimate.get("subtotal_usd")})
                if estimate.get("available") is True else None)
    return subtotal, estimate


def render_live_html(stats: Mapping[str, Any], version: str) -> str:
    """The sidecar's `/ui`: the live stats() snapshot as HTML. Auto-refreshes
    via meta refresh (zero JS). Same design language as the report."""
    sessions = stats.get("sessions", {})
    backends = stats.get("backends", {})
    subtotal, estimate = _live_cost_view(stats)
    coverage = (f"{estimate['priced_rows']}/{estimate['usage_rows']} usage reports priced. "
                "Modeled subtotal, not billed cost; unpriced or absent usage is excluded."
                if estimate is not None else "Pricing coverage unavailable in legacy stats.")
    body = [
        "<div class='grid'>",
        _cell("decisions", stats.get("decisions", 0)),
        _cell("estimated cost subtotal", format_cost_subtotal(subtotal), "acc"),
        _cell("misroutes", stats.get("misroutes", 0),
              "ok" if not stats.get("misroutes") else ""),
        _cell("live sessions", sessions.get("sessions", 0)),
        _cell("avg hit rate",
              f"{sessions.get('avg_hit_rate', 0) * 100:.1f}%", "ok"),
        _cell("delegations", stats.get("delegations", 0)),
        "</div>",
        "<p class='foot'>" + _esc(coverage) + "</p>",
        "<div class='card'><h2>cache hit rate by workload source</h2>",
        _table(["source", "hit rate"],
               [[k, f"{v * 100:.1f}%"]
                for k, v in (sessions.get("hit_rate_by_source") or {}).items()],
               [1]) or '<div class="foot">no observed sessions yet</div>',
        "</div>",
        "<div class='card'><h2>backends</h2>",
        _table(["backend", "in flight", "error rate", "ewma latency",
                "circuit"],
               [[bid,
                 f"{b.get('in_flight', 0):.0f}",
                 f"{b.get('error_rate', 0) * 100:.1f}%",
                 f"{b.get('ewma_latency_ms') or 0:.0f} ms",
                 "OPEN" if b.get("circuit_open") else "closed"]
                for bid, b in backends.items()], [1]),
        "</div>",
        "<div class='card'><h2>fleet</h2>",
        _table(["metric", "value"],
               [["distinct fingerprints", stats.get("fingerprints", 0)],
                ["volatile clients",
                 ", ".join(stats.get("volatile_clients", [])) or "none"],
                ["delegation pairs",
                 ", ".join(stats.get("pairs", {}).keys()) or "none"]],
               []),
        "</div>",
    ]
    return (_page("llmrouter live", f"v{version} · refreshes every 5s",
                  "".join(body))
            .replace("<head>", "<head><meta http-equiv='refresh' content='5'>"))


def metrics_text(stats: Mapping[str, Any]) -> str:
    """Prometheus text exposition (format 0.0.4) from the live stats() — the
    zero-dependency scrape endpoint (`GET /metrics`)."""
    sessions = stats.get("sessions", {})
    backends = stats.get("backends", {})
    out: list[str] = []

    def metric(name: str, mtype: str, help_text: str,
               samples: Sequence[tuple[str, float]]) -> None:
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {mtype}")
        for labels, value in samples:
            out.append(f"{name}{labels} {value}")

    metric("llmrouter_decisions_total", "counter",
           "Routing decisions made since process start.",
           [("", stats.get("decisions", 0))])
    subtotal, estimate = _live_cost_view(stats)
    metric("llmrouter_cost_estimate_available", "gauge",
           "1 when any usage report has a usable modeled price.",
           [("", int(subtotal is not None))])
    metric("llmrouter_cost_estimate_complete", "gauge",
           "1 when all tracked usage reports are priced; not coverage of all traffic.",
           [("", int(subtotal is not None and estimate is not None
                     and estimate.get("complete") is True))])
    if estimate is not None:
        for field, name, help_text in (
            ("usage_rows", "llmrouter_cost_usage_rows_total",
             "Usage reports considered for pricing since process start."),
            ("priced_rows", "llmrouter_cost_priced_rows_total",
             "Usage reports with usable modeled price since process start."),
            ("unpriced_rows", "llmrouter_cost_unpriced_rows_total",
             "Unpriced or unattributable usage reports since process start."),
        ):
            metric(name, "counter", help_text, [("", estimate[field])])
    if subtotal is not None:
        metric("llmrouter_cost_usd_total", "counter",
               "Modeled subtotal of priced usage reports since process start; not billed cost.",
               [("", subtotal)])
    metric("llmrouter_misroutes_total", "counter",
           "Judgements reported as misrouted.",
           [("", stats.get("misroutes", 0))])
    metric("llmrouter_delegations_total", "counter",
           "Delegated (sidekick) tasks executed.",
           [("", stats.get("delegations", 0))])
    metric("llmrouter_sessions", "gauge",
           "Live session-pinned conversations.",
           [("", sessions.get("sessions", 0.0))])
    metric("llmrouter_cache_hit_rate", "gauge",
           "Mean observed provider cache hit rate across sessions.",
           [("", sessions.get("avg_hit_rate", 0.0))])
    metric("llmrouter_backend_in_flight", "gauge",
           "Requests currently executing per backend.",
           [(f'{{backend="{bid}"}}', b.get("in_flight", 0.0))
            for bid, b in backends.items()])
    metric("llmrouter_backend_circuit_open", "gauge",
           "1 when the backend's circuit breaker is open.",
           [(f'{{backend="{bid}"}}', b.get("circuit_open", 0.0))
            for bid, b in backends.items()])
    metric("llmrouter_volatile_clients", "gauge",
           "Clients generating unbounded distinct fingerprints (cache-bug alarm).",
           [("", len(stats.get("volatile_clients", [])))])
    return "\n".join(out) + "\n"


__all__ = [
    "iter_events", "summarize", "export_csv", "find_event",
    "render_report_html", "render_live_html", "metrics_text",
]
