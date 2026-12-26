"""Gateway logs: accurate candidate attribution, bounded projection, no stale IDs."""
from __future__ import annotations

import hashlib
import json
import threading
import urllib.request
from dataclasses import replace
from types import SimpleNamespace

import pytest

from llmrouter.adapters import Usage
from llmrouter.router import Router
from llmrouter.serve import build_router, create_server
from llmrouter.trace import (
    GATEWAY_EXPLANATION_FORMAT,
    TraceSink,
    decision_fields,
    gateway_explanation,
    usage_fields,
)
from llmrouter.traceview import summarize
from llmrouter.types import Message, RoutingRequest


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_sampled_or_cancelled_annotation_never_leaks(tmp_path):
    path = tmp_path / "trace.jsonl"
    sink = TraceSink(str(path), sample_rate=2)
    sink.annotate(request_id="first")
    sink.write("decision", {})
    sink.annotate(request_id="sampled-out")
    sink.write("decision", {})
    sink.write("usage", {})
    sink.write("decision", {})
    try:
        sink.annotate(request_id="failed-decision")
        raise RuntimeError("no eligible candidates")
    except RuntimeError:
        pass
    finally:
        sink.clear_annotation()
    sink.write("usage", {})
    sink.close()

    assert [(row["event"], row.get("request_id")) for row in _rows(path)] == [
        ("decision", "first"), ("usage", None), ("decision", None), ("usage", None)
    ]


def test_pending_annotation_is_thread_local(tmp_path):
    path = tmp_path / "trace.jsonl"
    sink = TraceSink(str(path))
    sink.annotate(request_id="main-thread-only")
    other = threading.Thread(target=sink.write, args=("usage", {}))
    other.start()
    other.join(timeout=5)
    assert not other.is_alive()
    sink.write("decision", {})
    sink.close()
    assert [(row["event"], row.get("request_id")) for row in _rows(path)] == [
        ("usage", None), ("decision", "main-thread-only")
    ]


def test_trace_picked_economics_follow_selected_pair():
    req = RoutingRequest(messages=(Message("user", "test"),))
    decision = Router.pure().decide(req)
    assert len(decision.candidates) > 1
    actual = decision.candidates[1]
    # Sticky policy can deliberately select a non-leading ranked pair.
    decision = replace(decision, model_id=actual.model_id, backend_id=actual.backend_id)
    picked = decision_fields(req, decision)["picked"]
    assert picked["score"] == actual.score
    assert picked["cost_usd"] == actual.cost_usd
    assert picked["switch_cost_usd"] == actual.switch_cost_usd
    missing = replace(decision, backend_id="not-a-candidate")
    assert decision_fields(req, missing)["picked"] is None


def test_explanation_bounded_allowlist_and_exact_selected_pair():
    private = "SENSITIVE text not for gateway logs"
    first = {"model_id": "model-one", "backend_id": "backend-a", "score": .9,
             "quality": .8, "cost_usd": .02, "latency_ms": 500, "affinity": 0,
             "switch_cost_usd": .01, "reasons": [private]}
    selected = {**first, "backend_id": "backend-b", "score": .4,
                "cost_usd": .01, "affinity": .6, "switch_cost_usd": float("nan")}
    payload = {
        "model_id": "model-one", "backend_id": "backend-b", "workload": "chat",
        "workload_source": "explicit_tag", "workload_confidence": .95,
        "is_first_turn": False, "reused_session": True, "switched": False,
        "stranded": True, "ttl_by_segment": {
            "system": "1h", "history": "5m", private: "5m", "user": private,
        },
        "request_id": private, "sticky_key": private, "session_key": private,
        "reasons": [private], "messages": [private], "client_id": private,
        "cost_usd": 12345, "latency_ms": 2000, "cache_read_tokens": 999,
        "candidates": [first, selected] + [first] * 1000,
    }

    log = gateway_explanation(payload, request_id="gw-0001")
    assert log == {
        "schema": GATEWAY_EXPLANATION_FORMAT,
        "request_id": "gw-0001", "model_id": "model-one", "backend_id": "backend-b",
        "workload": "chat", "workload_source": "explicit_tag", "workload_confidence": .95,
        "is_first_turn": False, "reused_session": True, "switched": False,
        "stranded": True, "ttl_recommendation": {"system": "1h", "history": "5m"},
        "candidate_count": 1002,
        "selected": {
            "model_id": "model-one", "backend_id": "backend-b", "score": .4,
            "estimated_quality": .8, "estimated_cost_usd": .01,
            "estimated_latency_ms": 500, "affinity": .6,
            "estimated_switch_cost_usd": None,
        },
        "ranked_alternative": {
            "model_id": "model-one", "backend_id": "backend-a", "score": .9,
            "estimated_quality": .8, "estimated_cost_usd": .02,
            "estimated_latency_ms": 500, "affinity": 0,
            "estimated_switch_cost_usd": .01,
        },
    }
    encoded = json.dumps(log, allow_nan=False)
    assert private not in encoded
    assert len(encoded) < 1500
    assert gateway_explanation(payload)["request_id"] is None


def test_explanation_does_not_invent_missing_candidate_or_measurement():
    payload = {
        "model_id": "a" * 129, "backend_id": "backend\n",
        "workload": "arbitrary prompt", "workload_confidence": True,
        "candidates": [{"model_id": "other", "backend_id": "b", "score": float("inf")}],
    }
    log = gateway_explanation(payload, request_id="bad request\n")
    assert log["model_id"] is None and log["backend_id"] is None
    assert log["request_id"] is None
    assert log["workload"] is None and log["workload_confidence"] is None
    assert log["selected"] is None
    assert log["ranked_alternative"]["score"] is None
    assert log["ranked_alternative"]["estimated_latency_ms"] is None
    assert gateway_explanation(None)["candidate_count"] is None


def test_usage_correlation_only_when_explicit():
    usage = Usage(input_tokens=10, output_tokens=3)
    row = usage_fields("session", "model", usage, None)
    assert "request_id" not in row and "backend_id" not in row
    explicit = usage_fields(
        "session", "actual-model", usage, None,
        request_id="previous-turn", backend_id="actual-backend",
    )
    assert explicit["request_id"] == "previous-turn"
    assert explicit["backend_id"] == "actual-backend"
    assert explicit["cost_usd"] is None


def test_http_wire_explanation_and_sampled_trace(tmp_path):
    path = tmp_path / "http.jsonl"
    router = build_router(trace_path=str(path), trace_sample_rate=2, trace_redact=True)
    server = create_server(router, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/decide"

    def post(request_id=None):
        payload = {
            "messages": [{"role": "user", "content": "example private prompt"}],
            "session_id": "gateway-session",
        }
        if request_id:
            payload["request_id"] = request_id
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            assert response.status == 200
            assert response.headers.get("X-Request-Id") == request_id
            return json.loads(response.read())

    try:
        first = post("gateway-1")
        post("sampled-out")
        last = post()
        log = gateway_explanation(first, request_id="gateway-1")
        assert log["selected"]["model_id"] == first["model_id"]
        assert log["selected"]["backend_id"] == first["backend_id"]
        assert gateway_explanation(last)["selected"] is not None
        assert "example private prompt" not in json.dumps(log)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        router.close_trace()
    decisions = [row for row in _rows(path) if row["event"] == "decision"]
    assert [row.get("request_id") for row in decisions] == ["gateway-1", None]


def test_explicit_unbilled_cache_misses_keep_hit_rate_honest(tmp_path):
    path = tmp_path / "usage.jsonl"
    sink = TraceSink(str(path))
    implicit = SimpleNamespace(
        input_tokens=100, output_tokens=3, cache_read_tokens=20,
        cache_write_tokens=0, cache_miss_tokens=80, cache_write_1h_tokens=0,
    )
    first = usage_fields("session", "implicit-cache", implicit, None)
    assert first["cache_miss_tokens"] == 80
    assert first["cache_write_tokens"] == 0
    assert first["cache_write_1h_tokens"] == 0
    sink.write("usage", first)
    summary = summarize(str(path))
    assert summary["cache"]["hit_rate"] == .2
    assert summary["cache"]["write_tokens"] == 0
    # Legacy traces continue to fall back to writes when misses are absent.
    sink.write("usage", {"cache_read_tokens": 80, "cache_write_tokens": 20})
    # Explicit zero misses must not fall back to (nonzero) writes.
    sink.write("usage", {"cache_read_tokens": 10, "cache_write_tokens": 5,
                         "cache_miss_tokens": 0})
    sink.close()
    summary = summarize(str(path))
    assert summary["cache"]["miss_tokens"] == 100
    assert summary["cache"]["write_tokens"] == 25
    assert summary["cache"]["hit_rate"] == round(110 / 210, 4)


def test_redacted_trace_handles_malformed_unicode_without_leaking(tmp_path):
    path = tmp_path / "trace.jsonl"
    sink = TraceSink(str(path), redact=True)
    sink.annotate(request_id="bad-unicode")
    # A lone surrogate is accepted by some JSON parsers but is not a Unicode
    # scalar. Ensure a direct recorder consumer cannot crash on redaction.
    sink.write("decision", {"text": "bad\ud800"})
    sink.write("usage", {"cost_usd": 0})
    sink.close()
    rows = _rows(path)
    assert rows[0]["text"] == hashlib.sha256("bad\ufffd".encode()).hexdigest()[:16]
    assert rows[0]["request_id"] == "bad-unicode"
    assert "request_id" not in rows[1]
    assert "bad" not in rows[0]["text"]


@pytest.mark.parametrize(
    "prices,subtotal,priced,expected_text",
    [
        ([], None, 0, "unknown"),
        ([None, -1, True, "0.2", float("nan"), float("inf")], None, 0, "unknown"),
        ([0.0], 0.0, 1, "$0.000000"),
        ([0.0, None], 0.0, 1, "$0.000000"),
        ([.125, 0.0, None], .125, 2, "$0.125000"),
        ([.00000001], .00000001, 1, "<$0.000001"),
    ],
)
def test_trace_cost_coverage_through_cli_and_html(tmp_path, capsys,
                                                  prices, subtotal, priced, expected_text):
    from llmrouter.cli import main
    path = tmp_path / "cost.jsonl"
    events = [{"event": "decision", "model_id": "m"}]
    events.extend({"event": "usage", "cost_usd": cost,
                   "ts": f"2026-01-01T00:{i:02}:00Z"} for i, cost in enumerate(prices))
    path.write_text("\n".join(json.dumps(row) for row in events) + "\n")

    assert main(["trace", "summarize", str(path), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["cost_usd"] == subtotal
    assert report["cost_coverage"] == {
        "usage_rows": len(prices), "priced_rows": priced,
        "unpriced_rows": len(prices) - priced,
    }
    assert main(["trace", "summarize", str(path)]) == 0
    text = capsys.readouterr().out
    assert f"modeled cost subtotal: {expected_text}" in text
    assert f"{priced}/{len(prices)} usage rows priced" in text

    output = tmp_path / "report.html"
    assert main(["trace", "report", str(path), "--html", str(output)]) == 0
    html = output.read_text()
    assert f"{priced}/{len(prices)} usage rows priced" in html
    if priced == 0:
        assert "no priced usage rows to plot" in html
        assert "unknown" in html
    else:
        assert html.count("<rect x=") == priced
        assert "priced usage subtotal over time" in html
