"""Real CLI final-served receipt parity; localhost synthetic attempts only."""
from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

from sidecar_http_parity import COMMANDS, call, launch, row
from sidecar_outcomes_http import (
    PAIR_A, PAIR_B, SECRET_PROMPT, assert_malformed, outcome, plan, raw_json,
)

FINAL_PATH = "/feedback/v2/final"
CAPABILITY = "outcomes_final_v2"
V2 = ("--outcomes-v2", "--outcomes-max-decisions", "4")
FALSE_RECEIPT = {"replayed": False, "learning_applied": False}
TRUE_RECEIPT = {"replayed": True, "learning_applied": False}


def final_cap(headers):
    return CAPABILITY in headers.get("X-LLMRouter-Capabilities", "").split(",")


def issue(base, request_id):
    status, decision, headers = call(base, "/decide/v2", plan(request_id))
    assert status == 200 and final_cap(headers), (status, decision)
    assert decision["session_learning"] is False and decision["reused_session"] is False
    return decision


def final_event(decision, final_id, result, served_attempt_id=None):
    event = {
        "request_id": decision["request_id"], "decision_id": decision["decision_id"],
        "final_event_id": final_id, "outcome": result,
    }
    if served_attempt_id is not None:
        event["served_attempt_id"] = served_attempt_id
    return event


def actual_pair(decision):
    return {"model_id": decision["model_id"], "backend_id": decision["backend_id"]}


def report_attempt(base, decision, actual, event_id, attempt_id, result):
    # Two accepted successful hedges may both incur costs. The final receipt
    # references exactly one delivered result without copying their usage.
    event = outcome(
        decision, actual, event_id=event_id, attempt_id=attempt_id, outcome=result,
        usage={"input_tokens": 80, "output_tokens": 9, "cache_read_tokens": 20,
               "cache_write_tokens": 0, "cache_miss_tokens": 80},
        latency_ms=120,
    )
    status, receipt, headers = call(base, "/feedback/v2", event)
    assert (status, receipt) == (200, FALSE_RECEIPT) and final_cap(headers)
    return event


def scenario(runtime: str, folder: Path):
    state = folder / f"{runtime}-final-state.json"
    trace = folder / f"{runtime}-final-trace.jsonl"
    with launch(runtime, state, trace) as base:
        assert CAPABILITY not in call(base, "/healthz")[1]["capabilities"]
        assert call(base, FINAL_PATH, {})[0] == 404

    with launch(runtime, state, trace, extra=V2) as base:
        assert CAPABILITY in call(base, "/healthz")[1]["capabilities"]
        assert call(base, FINAL_PATH, {}, token="wrong")[0] == 401
        # Legacy affinity and observed-cost stats must not change under v2.
        status, _, headers = call(base, "/decide", row("existing"))
        assert status == 200 and final_cap(headers)
        status, _, _ = call(base, "/decide", row(
            "existing", turn=2, usage={"input_tokens": 20, "cache_read_tokens": 80,
                                      "cache_write_tokens": 0},
        ))
        assert status == 200
        before_state = state.read_bytes()
        before_stats = call(base, "/stats")[1]

        d = issue(base, "request-delivered")
        primary = actual_pair(d)
        fallback = PAIR_B if primary == PAIR_A else PAIR_A
        report_attempt(base, d, primary, "event-failed", "attempt-failed", "failed")
        rejected = final_event(d, "final-delivered", "succeeded", "attempt-failed")
        assert call(base, FINAL_PATH, rejected)[:2] == (
            409, {"error": "served_attempt_not_successful"},
        )
        final = final_event(d, "final-delivered", "succeeded", "attempt-winner")
        # Reordered final delivery cannot reserve an unverified winner.
        assert call(base, FINAL_PATH, final)[:2] == (
            409, {"error": "served_attempt_not_found"},
        )
        report_attempt(base, d, primary, "event-hedge", "attempt-hedge", "succeeded")
        report_attempt(base, d, fallback, "event-winner", "attempt-winner", "succeeded")

        encoded = raw_json(final)
        assert_malformed(base, FINAL_PATH, "duplicate final event id",
                         b'{"final_event_id":"shadow",' + encoded[1:])
        assert_malformed(base, FINAL_PATH, "escaped duplicate final event id",
                         br'{"final_event\u005fid":"shadow",' + encoded[1:])
        assert_malformed(base, FINAL_PATH, "duplicate served attempt",
                         b'{"served_attempt_id":"attempt-hedge",' + encoded[1:])
        assert_malformed(base, FINAL_PATH, "nonfinite final field",
                         raw_json({**final, "latency_ms": float("inf")}))
        for invalid in ({**final, "usage": {"input_tokens": 1}}, {**final, "actual": primary},
                        {**final, "scope": "untrusted"}, {**final, "prompt": SECRET_PROMPT},
                        {**final, "outcome": "failed"}, {**final, "served_attempt_id": None}):
            assert call(base, FINAL_PATH, invalid)[:2] == (400, {"error": "invalid_finalization"})

        status, receipt, headers = call(base, FINAL_PATH, final)
        assert (status, receipt) == (200, FALSE_RECEIPT) and final_cap(headers)
        assert call(base, FINAL_PATH, dict(reversed(list(final.items()))))[:2] == (
            200, TRUE_RECEIPT,
        )
        assert call(base, FINAL_PATH, {**final, "served_attempt_id": "attempt-hedge"})[:2] == (
            409, {"error": "final_event_conflict"},
        )
        assert call(base, FINAL_PATH, {**final, "final_event_id": "other-final"})[:2] == (
            409, {"error": "request_final_conflict"},
        )
        # Late attempts are individually accepted but cannot alter the winner.
        report_attempt(base, d, primary, "event-late", "attempt-late", "succeeded")
        assert call(base, FINAL_PATH, {**final, "final_event_id": "late-final",
                                      "served_attempt_id": "attempt-late"})[:2] == (
            409, {"error": "request_final_conflict"},
        )
        assert call(base, FINAL_PATH, final)[:2] == (200, TRUE_RECEIPT)
        assert call(base, FINAL_PATH, {**final, "decision_id": "unknown"})[:2] == (
            404, {"error": "decision_not_found"},
        )

        # A gateway can fail to deliver a request despite upstream success.
        d2 = issue(base, "request-failed")
        report_attempt(base, d2, actual_pair(d2), "event-undelivered", "attempt-undelivered", "succeeded")
        failed = final_event(d2, "final-failed", "failed")
        assert call(base, FINAL_PATH, failed)[:2] == (200, FALSE_RECEIPT)
        d3 = issue(base, "request-cancelled")
        cancelled = final_event(d3, "final-cancelled", "cancelled")
        assert call(base, FINAL_PATH, cancelled)[:2] == (200, FALSE_RECEIPT)

        assert state.read_bytes() == before_state
        assert call(base, "/stats")[1] == before_stats

    # Restart cannot recover outcome deduplication or final-served authority.
    with launch(runtime, state, trace, extra=V2) as base:
        assert call(base, FINAL_PATH, final)[:2] == (404, {"error": "decision_not_found"})

    events = [json.loads(line) for line in trace.read_text().splitlines()]
    attempts = [event for event in events if event["event"] == "outcome"]
    finals = [event for event in events if event["event"] == "outcome_final"]
    assert len(attempts) == 5 and len(finals) == 3, events
    delivered = next(event for event in finals if event["final_event_id"] == "final-delivered")
    assert delivered["planned"] == primary and delivered["actual"] == fallback
    assert delivered["served_attempt_id"] == "attempt-winner"
    assert delivered["served_attempt_event_id"] == "event-winner"
    for event in finals:
        assert event["learning_applied"] is False
        assert all(key not in event for key in (
            "usage", "cost_usd", "input_tokens", "output_tokens", "cache_read_tokens",
            "cache_write_tokens", "text", "session_id", "learning_ref", "scope",
        )), event
        if event["outcome"] != "succeeded":
            assert "actual" not in event and "served_attempt_event_id" not in event
    assert SECRET_PROMPT not in trace.read_text()

    # Final results cannot revive expired decision/attempt bindings.
    with launch(runtime, folder / f"{runtime}-final-expiry-state.json",
                folder / f"{runtime}-final-expiry-trace.jsonl",
                extra=V2 + ("--outcomes-ttl-s", ".5")) as base:
        d = issue(base, "expired")
        report_attempt(base, d, actual_pair(d), "event-expired", "attempt-expired", "succeeded")
        time.sleep(.8)
        assert call(base, FINAL_PATH, final_event(
            d, "final-expired", "succeeded", "attempt-expired"))[:2] == (
                404, {"error": "decision_not_found"},
            )


def main():
    with tempfile.TemporaryDirectory(prefix="llmrouter-final-http-") as tmp:
        for runtime in COMMANDS:
            scenario(runtime, Path(tmp))
    print("FINAL V2 HTTP: both real CLI sidecars pass authoritative winner, reordered attempts, replay/conflict, strict JSON, failed/cancelled, late attempts, expiry/restart and no-learning/no-double-usage checks")


if __name__ == "__main__":
    main()
