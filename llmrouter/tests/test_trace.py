"""The decision trace: sink format, Router hooks, and the train-file bridge.

The trace is the flight recorder — every decide/usage/feedback appended as
JSONL, feedback rows verbatim in training format so one file is both audit log
and training corpus (`llmrouter train --data trace.jsonl`).
"""
from __future__ import annotations

import json

import pytest

from llmrouter.adapters import Usage
from llmrouter.learning import load_feedback
from llmrouter.router import Router
from llmrouter.trace import TRACE_FORMAT, TraceSink
from llmrouter.types import Constraints, Message, RoutingRequest, WorkloadClass


def _chat(text: str, **kw) -> RoutingRequest:
    return RoutingRequest(messages=(Message("user", text),), **kw)


def _read_lines(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_sink_writes_the_trace_envelope(tmp_path):
    sink = TraceSink(str(tmp_path / "trace.jsonl"))
    sink.write("decision", {"model_id": "gpt-mini-class"})
    sink.close()
    rows = _read_lines(tmp_path / "trace.jsonl")
    assert len(rows) == 1
    assert rows[0]["schema"] == TRACE_FORMAT == "llmrouter-trace-v1"
    assert rows[0]["event"] == "decision"
    assert rows[0]["model_id"] == "gpt-mini-class"
    assert "ts" in rows[0]  # ISO timestamp present


def test_router_emits_decision_and_usage_events(tmp_path):
    trace_path = tmp_path / "trace.jsonl"
    router = Router.pure(trace=TraceSink(str(trace_path)))
    req = _chat("hello there", workload=WorkloadClass.CHAT, session_id="s1")
    d = router.decide(req)
    router.note_decision(req, d)
    router.note_usage(req, Usage(input_tokens=100, output_tokens=50,
                                 cache_read_tokens=80, cache_write_tokens=20))

    rows = _read_lines(trace_path)
    events = [r["event"] for r in rows]
    assert events == ["decision", "usage"]

    dec = rows[0]
    assert dec["model_id"] == d.model_id
    assert dec["workload"] == "chat"
    assert dec["workload_source"] == "explicit_tag"
    assert dec["session_key"] == d.session_key
    assert dec["text"] == "hello there"
    assert dec["turn_index"] == 1
    assert dec["picked"]["quality"] == pytest.approx(d.candidates[0].quality)

    usage = rows[1]
    assert usage["model_id"] == d.model_id
    assert usage["cache_read_tokens"] == 80
    assert usage["cost_usd"] is not None and usage["cost_usd"] > 0.0


def test_feedback_rows_are_training_format(tmp_path):
    trace_path = tmp_path / "trace.jsonl"
    router = Router.pure(trace=TraceSink(str(trace_path)))
    req = _chat("route me", workload=WorkloadClass.CHAT, session_id="trace-example")
    router.decide(req)
    router.report_feedback("trace-example", misrouted=False)

    rows = _read_lines(trace_path)
    assert rows[-1]["event"] == "feedback"
    assert rows[-1]["outcome"] == 1  # not misrouted
    assert rows[-1]["text"] == "route me"

    # The bridge: a trace file feeds `llmrouter train` directly — decision and
    # usage rows are skipped, feedback rows parse as training samples.
    samples = load_feedback(str(trace_path))
    assert len(samples) == 1
    assert samples[0].model_id == rows[-1]["model"]  # training-format field
    assert samples[0].outcome == 1.0


def test_interleaved_reports_keep_training_labels_and_prompts_together(tmp_path):
    trace = tmp_path / "feedback.jsonl"
    router = Router.pure(trace=TraceSink(str(trace)))
    a = _chat("fixture A", workload=WorkloadClass.CODE, session_id="A",
              constraints=Constraints(allowed_models=frozenset({"gpt-frontier-class"})))
    b = _chat("fixture B", workload=WorkloadClass.CHAT, session_id="B",
              constraints=Constraints(allowed_models=frozenset({"claude-haiku-class"})))
    da = router.decide(a)
    router.note_decision(a, da)
    db = router.decide(b)
    router.note_decision(b, db)
    # A is still a known, pinned session. Its pin cannot reconstruct its prompt.
    router.report_feedback("A", misrouted=True)
    router.report_feedback("unknown", misrouted=True)
    assert router.feedback_count() == 0 and router.stats()["misroutes"] == 2
    assert not any(row["event"] == "feedback" for row in _read_lines(trace))

    # Caller can still submit the actual known earlier context explicitly.
    router.report_feedback("A", misrouted=True, expected_model=db.model_id,
                           request=a, decision=da)
    router.report_feedback("B", misrouted=False)
    rows = [json.loads(line) for line in router.export_feedback().splitlines()]
    assert rows == [
        {"text": "fixture A", "session_id": "A", "workload": "code",
         "model_a": db.model_id, "model_b": da.model_id, "winner": "a"},
        {"text": "fixture B", "session_id": "B", "workload": "chat",
         "model": db.model_id, "outcome": 1},
    ]
    logged = [row for row in _read_lines(trace) if row["event"] == "feedback"]
    assert [{k: log[k] for k in row} for row, log in zip(rows, logged)] == rows
    assert len(logged) == 2 and len(load_feedback(str(trace))) == 3


def test_feedback_requires_consistent_explicit_context():
    router = Router.pure()  # No trace sink or trained model is required.
    a, b = _chat("one", session_id="a"), _chat("two", session_id="b")
    db = router.decide(b)
    for kwargs in ({"request": a}, {"decision": db}, {"request": a, "decision": db},
                   {"request": b, "decision": db}):
        with pytest.raises(ValueError):
            router.report_feedback("a", misrouted=True, **kwargs)
    assert router.stats()["misroutes"] == router.feedback_count() == 0
    router.decide(_chat("implicit session"))
    router.report_feedback("b", misrouted=False)
    assert router.export_feedback() == ""


def test_load_feedback_skips_non_feedback_rows(tmp_path):
    p = tmp_path / "mixed.jsonl"
    rows = [
        {"schema": TRACE_FORMAT, "ts": "t", "event": "decision",
         "model_id": "gpt-mini-class"},
        {"schema": TRACE_FORMAT, "ts": "t", "event": "usage",
         "model_id": "gpt-mini-class", "cost_usd": 0.001},
        {"text": "hi", "model": "gpt-mini-class", "outcome": 0},
    ]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    samples = load_feedback(str(p))
    assert len(samples) == 1
    assert samples[0].outcome == 0.0


def test_plain_feedback_format_still_parses(tmp_path):
    # Rows WITHOUT an `event` key (the original format) flow through unchanged.
    p = tmp_path / "plain.jsonl"
    p.write_text('{"text": "hi", "model": "x", "outcome": 1}\n', encoding="utf-8")
    assert len(load_feedback(str(p))) == 1


def test_pairwise_feedback_row_survives_the_trace(tmp_path):
    trace_path = tmp_path / "trace.jsonl"
    router = Router.pure(trace=TraceSink(str(trace_path)))
    req = _chat("route me", workload=WorkloadClass.CHAT, session_id="trace-example")
    router.decide(req)
    router.report_feedback(
        "trace-example", misrouted=True, expected_model="claude-opus-class")

    rows = _read_lines(trace_path)
    assert rows[-1]["event"] == "feedback"
    assert rows[-1]["winner"] == "a"
    samples = load_feedback(str(trace_path))
    assert len(samples) == 2  # pairwise expands to two pointwise samples
    assert samples[0].model_id == "claude-opus-class"


def test_failing_sink_never_breaks_routing(tmp_path, capsys):
    # A sink pointed INSIDE a non-existent directory: the first write fails,
    # the sink disables itself with ONE warning, and every later decide() is
    # clean — observability degrades, routing does not.
    sink = TraceSink(str(tmp_path / "no-such-dir" / "trace.jsonl"))
    router = Router.pure(trace=sink)
    d1 = router.decide(_chat("hi", workload=WorkloadClass.CHAT))
    assert d1.model_id  # the decide itself succeeded
    captured = capsys.readouterr()
    assert "trace sink" in captured.err
    d2 = router.decide(_chat("hi again", workload=WorkloadClass.CHAT))
    assert d2.model_id
    assert capsys.readouterr().err == ""  # warned exactly once, then silent


def test_close_trace_is_inert_without_a_sink():
    Router.pure().close_trace()  # must not raise
