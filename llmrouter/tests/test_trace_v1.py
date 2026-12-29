"""Observability v1: storage management, the trace inspector, /ui, /metrics.

The write side (trace.py) now rotates + gzips; the read side (traceview.py)
summarizes/exports/renders; the sidecar exposes /metrics, /ui and request-id
correlation. Everything here is zero-dependency and offline.
"""
from __future__ import annotations

import gzip
import json
import threading

import pytest

from llmrouter.adapters import Usage
from llmrouter.router import Router
from llmrouter.trace import TraceSink
from llmrouter.traceview import (
    export_csv,
    find_event,
    iter_events,
    metrics_text,
    render_live_html,
    render_report_html,
    summarize,
)
from llmrouter.types import Message, RoutingRequest, WorkloadClass


def _chat(text: str, **kw) -> RoutingRequest:
    return RoutingRequest(messages=(Message("user", text),), **kw)


def _traced_router(tmp_path, name="trace.jsonl", **sink_kw):
    trace_path = tmp_path / name
    sink = TraceSink(str(trace_path), **sink_kw)
    router = Router.pure(trace=sink)
    return trace_path, sink, router


def _drive(router: Router, turns: int = 3, session_id: str = "s1") -> None:
    for i in range(turns):
        req = _chat(f"turn {i}", workload=WorkloadClass.CHAT,
                    session_id=session_id)
        d = router.decide(req)
        router.note_decision(req, d)
        router.note_usage(req, Usage(input_tokens=100, output_tokens=50,
                                     cache_read_tokens=80,
                                     cache_write_tokens=20))


# --------------------------------------------------------------------------- #
# storage: rotation, sampling, redaction
# --------------------------------------------------------------------------- #
def test_rotation_gzips_closed_segments_and_keeps_max_files(tmp_path):
    trace_path, sink, router = _traced_router(
        tmp_path, max_bytes=1024, max_files=3)
    # 30 decisions at ~700 bytes each force many rotations; retention keeps
    # only the newest `max_files` segments — that is the contract.
    for i in range(30):
        req = _chat(f"rotate me {i} " + "x" * 60, workload=WorkloadClass.CHAT)
        router.decide(req)
    sink.close()

    seg = lambda i: tmp_path / f"trace.{i}.jsonl.gz"
    assert seg(1).exists() and seg(2).exists()
    assert not (tmp_path / "trace.4.jsonl.gz").exists()  # cap honored
    for i in (1, 2):
        with gzip.open(seg(i), "rt", encoding="utf-8") as f:
            rows = [json.loads(l) for l in f if l.strip()]
        assert rows and all(r["event"] == "decision" for r in rows)
    # the surviving recorder is a tail: newest event present, nothing older
    # than the retention window made it, and every surviving row is valid
    events = list(iter_events(str(trace_path)))
    assert 1 <= len(events) <= 30
    assert events[-1]["text"].startswith("rotate me 29")
    assert all(e["schema"] == "llmrouter-trace-v1" for e in events)


def test_iter_events_orders_oldest_first(tmp_path):
    trace_path, sink, router = _traced_router(
        tmp_path, max_bytes=600, max_files=5)
    for i in range(8):
        router.decide(_chat(f"ordered {i}", workload=WorkloadClass.CHAT))
    sink.close()
    flat = [r["text"] for r in iter_events(str(trace_path))]
    # retention may drop the head, but what survives is an ordered suffix
    assert flat == [f"ordered {i}" for i in range(8 - len(flat), 8)]
    assert flat[-1] == "ordered 7"


@pytest.mark.parametrize(("name", "history", "wrong"), [
    ("trace.jsonl", "trace.{}.jsonl.gz", "trace.jsonl.{}.gz"),
    ("app.log", "app.log.{}.gz", "app.log.{}.jsonl.gz"),
    ("trace", "trace.{}.gz", "trace.{}.jsonl.gz"),
])
def test_reads_exact_rotated_filename_family(tmp_path, name, history, wrong):
    path = tmp_path / name
    sink = TraceSink(str(path), max_bytes=1024, max_files=3)
    for turn in range(6):
        # One event exceeds the rotation threshold; four events survive:
        # three history slots plus the active segment.
        sink.write("decision", {"request_id": f"fixture-{turn}", "text": "x" * 1500})
    sink.close()
    for i in (1, 2, 3):
        assert (tmp_path / history.format(i)).is_file()
    assert not (tmp_path / history.format(4)).exists()

    # A sibling matching the other naming convention is not this trace.
    # For non-.jsonl paths the original reader even picked up an unrelated
    # recorder's valid archives; use its actual writer, not malformed input.
    if name.endswith(".jsonl"):
        with gzip.open(tmp_path / wrong.format(1), "wt", encoding="utf-8") as f:
            f.write(json.dumps({"schema": "llmrouter-trace-v1", "event": "decision",
                                "ts": "2026-01-01T00:00:00Z",
                                "request_id": "other-trace"}) + "\n")
    else:
        sibling_path = tmp_path / f"{name}.jsonl"
        sibling = TraceSink(str(sibling_path), max_bytes=1024, max_files=3)
        sibling.write("decision", {"request_id": "other-trace", "text": "y" * 1500})
        sibling.write("decision", {"request_id": "other-active", "text": "z" * 1500})
        sibling.close()
        assert [row["request_id"] for row in iter_events(str(sibling_path))] == [
            "other-trace", "other-active",
        ]
    assert (tmp_path / wrong.format(1)).is_file()
    assert [row["request_id"] for row in iter_events(str(path))] == [
        "fixture-2", "fixture-3", "fixture-4", "fixture-5",
    ]
    assert find_event(str(path), request_id="fixture-2")[0] == 1
    assert find_event(str(path), request_id="fixture-1") is None
    assert find_event(str(path), request_id="other-trace") is None


def test_sampling_traces_every_nth_decision_but_all_usage(tmp_path):
    trace_path, sink, router = _traced_router(tmp_path, sample_rate=3)
    _drive(router, turns=9)
    sink.close()
    rows = [json.loads(l) for l in trace_path.read_text(encoding="utf-8").splitlines()]
    decisions = [r for r in rows if r["event"] == "decision"]
    usages = [r for r in rows if r["event"] == "usage"]
    assert len(decisions) == 3  # 1st, 4th, 7th
    assert len(usages) == 9     # sampling never drops the bill


def test_redaction_hashes_prompt_text(tmp_path):
    trace_path, sink, router = _traced_router(tmp_path, redact=True)
    router.decide(_chat("my secret prompt", workload=WorkloadClass.CHAT))
    sink.close()
    raw = trace_path.read_text(encoding="utf-8")
    assert "my secret prompt" not in raw
    row = json.loads(raw.splitlines()[0])
    assert len(row["text"]) == 16  # sha256 prefix


def test_annotate_rides_on_the_next_event(tmp_path):
    trace_path, sink, router = _traced_router(tmp_path)
    sink.annotate(request_id="gw-42")
    router.decide(_chat("hi", workload=WorkloadClass.CHAT))
    sink.close()
    row = json.loads(trace_path.read_text(encoding="utf-8").splitlines()[0])
    assert row["request_id"] == "gw-42"


# --------------------------------------------------------------------------- #
# usage events now carry the measured latency
# --------------------------------------------------------------------------- #
def test_usage_event_latency_passthrough(tmp_path):
    trace_path, sink, router = _traced_router(tmp_path)
    req = _chat("hi", workload=WorkloadClass.CHAT)
    d = router.decide(req)
    # _learn with a measured latency = what acomplete/astream do after a call
    from llmrouter.adapters import Usage
    router._learn(d, Usage(input_tokens=10, output_tokens=5), req,
                  latency_ms=123.4)
    sink.close()
    usage = [json.loads(l) for l in trace_path.read_text(encoding="utf-8").splitlines()
             if json.loads(l)["event"] == "usage"]
    assert usage and usage[-1]["latency_ms"] == pytest.approx(123.4)


# --------------------------------------------------------------------------- #
# the inspector: summarize / export / show / report
# --------------------------------------------------------------------------- #
def test_summarize_aggregates_mix_cache_cost_and_latency(tmp_path):
    trace_path, sink, router = _traced_router(tmp_path)
    _drive(router, turns=4)
    router.report_feedback("s1", misrouted=False)
    sink.close()

    s = summarize(str(trace_path))
    assert s["events"] == {"decision": 4, "usage": 4, "feedback": 1}
    assert sum(s["routing_mix"].values()) == 4
    assert all(v == 4 for v in s["routing_mix"].values())  # single-model fleet
    assert s["cache"]["hit_rate"] == pytest.approx(80 / 100)
    assert s["cost_usd"] > 0
    assert s["sessions"]["distinct"] == 1
    assert s["sessions"]["reused_turns"] == 3  # turns 2..4
    assert s["outcomes"]["count"] == 1 and s["outcomes"]["mean"] == 1.0


def test_export_csv_flattens_decisions_only(tmp_path):
    trace_path, sink, router = _traced_router(tmp_path)
    _drive(router, turns=3)
    sink.close()
    out = tmp_path / "decisions.csv"
    rows = export_csv(str(trace_path), str(out))
    assert rows == 3
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("ts,request_id,model_id,backend_id,workload")
    data = lines[1].split(",")
    assert data[2] == "gpt-frontier-class" and data[4] == "chat"


def test_show_by_line_and_request_id(tmp_path):
    trace_path, sink, router = _traced_router(tmp_path)
    sink.annotate(request_id="gw-7")
    router.decide(_chat("tagged", workload=WorkloadClass.CHAT))
    router.decide(_chat("untagged", workload=WorkloadClass.CHAT))
    sink.close()

    found = find_event(str(trace_path), line_no=2)
    assert found and found[0] == 2 and found[1]["text"] == "untagged"
    found = find_event(str(trace_path), request_id="gw-7")
    assert found and found[1]["text"] == "tagged"
    assert find_event(str(trace_path), request_id="nope") is None


def test_report_html_is_self_contained(tmp_path):
    trace_path, sink, router = _traced_router(tmp_path)
    _drive(router, turns=3)
    sink.close()
    html = render_report_html(summarize(str(trace_path)))
    assert html.startswith("<!doctype html>")
    assert "routing mix" in html and "cache hit rate" in html
    # no external references: everything inline
    assert "http://" not in html.replace("http://127.0.0.1", "")
    assert "<script src" not in html and "cdn" not in html.lower()


def test_live_ui_and_metrics_from_stats(tmp_path):
    _, _, router = _traced_router(tmp_path)
    _drive(router, turns=2)
    stats = router.stats()

    html = render_live_html(stats, "0.6.0")
    assert "meta http-equiv='refresh' content='5'" in html
    assert "cache hit rate by workload source" in html
    assert "estimated cost" in html

    text = metrics_text(stats)
    assert "# TYPE llmrouter_decisions_total counter" in text
    assert "llmrouter_decisions_total 2" in text
    assert "llmrouter_cost_usd_total" in text
    assert "llmrouter_cache_hit_rate" in text
    assert 'llmrouter_backend_circuit_open{backend="anthropic"}' in text
    assert 'llmrouter_backend_circuit_open{backend="openai"}' in text


def test_metrics_is_thread_safe_over_live_stats(tmp_path):
    # The scrape endpoint reads stats() while decides mutate it; the render
    # must never raise on a snapshot that shifts under it.
    _, _, router = _traced_router(tmp_path)
    errors: list[Exception] = []

    def scrape():
        for _ in range(50):
            try:
                metrics_text(router.stats())
                render_live_html(router.stats(), "t")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    def decide():
        for i in range(50):
            router.decide(_chat(f"c{i}", workload=WorkloadClass.CHAT))

    threads = [threading.Thread(target=scrape) for _ in range(2)] + \
              [threading.Thread(target=decide) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


# --------------------------------------------------------------------------- #
# the `llmrouter trace` CLI
# --------------------------------------------------------------------------- #
def test_trace_cli_summarize_and_json(tmp_path, capsys):
    from llmrouter.cli import main

    trace_path, sink, router = _traced_router(tmp_path)
    _drive(router, turns=2)
    sink.close()

    rc = main(["trace", "summarize", str(trace_path)])
    out = capsys.readouterr().out
    assert rc == 0 and "routing mix" in out and "cache:" in out

    rc = main(["trace", "summarize", str(trace_path), "--json"])
    report = json.loads(capsys.readouterr().out)
    assert report["events"]["decision"] == 2


def test_trace_cli_tail_show_export_report(tmp_path, capsys):
    from llmrouter.cli import main

    trace_path, sink, router = _traced_router(tmp_path)
    sink.annotate(request_id="gw-1")
    _drive(router, turns=3)
    sink.close()

    rc = main(["trace", "tail", str(trace_path), "--lines", "2"])
    out = capsys.readouterr().out
    assert rc == 0 and len(out.strip().splitlines()) == 2

    rc = main(["trace", "show", str(trace_path), "--request-id", "gw-1"])
    out = capsys.readouterr().out
    assert rc == 0 and json.loads(out[out.index("{"):])["request_id"] == "gw-1"

    rc = main(["trace", "show", str(trace_path), "--line", "1"])
    assert rc == 0

    csv_path = tmp_path / "d.csv"
    rc = main(["trace", "export", str(trace_path), "--out", str(csv_path)])
    out = capsys.readouterr().out
    assert rc == 0 and "3 decision row(s)" in out

    html_path = tmp_path / "report.html"
    rc = main(["trace", "report", str(trace_path), "--html", str(html_path)])
    out = capsys.readouterr().out
    assert rc == 0 and "report written" in out and html_path.exists()
