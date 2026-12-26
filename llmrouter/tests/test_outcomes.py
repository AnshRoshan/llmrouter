"""Cross-runtime outcome contract against the shared v2 wire fixture."""
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Sequence
import copy
import json
from pathlib import Path

import pytest

from llmrouter.outcomes import (
    FeedbackEvent, OutcomeLedger, OutcomeLedgerError, RoutePair,
)


FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "outcomes-v2.json").read_text())
SCOPE = "tenant-a"


def issue(ledger, scope=SCOPE, request_id=None):
    plan = FIXTURE["plan"]
    return ledger.issue(
        scope, request_id=request_id or plan["request_id"],
        planned=RoutePair.from_payload(plan["planned"]),
        authorized_pairs=[RoutePair.from_payload(p) for p in plan["authorized_pairs"]],
        learning_ref=plan["learning_ref"],
    )


def feedback(decision, **overrides):
    return {
        **copy.deepcopy(FIXTURE["feedback"]),
        "request_id": decision.request_id,
        "decision_id": decision.decision_id,
        **overrides,
    }


def reject(status, code, call):
    with pytest.raises(OutcomeLedgerError) as err:
        call()
    assert (err.value.status, err.value.code) == (status, code)


def test_authorized_fallback_and_exact_replay():
    ledger = OutcomeLedger()
    decision = issue(ledger)
    event = feedback(decision)
    failed = ledger.record(SCOPE, feedback(
        decision, event_id="event-1", attempt_id="attempt-1",
        actual=decision.planned.to_payload(), outcome="failed",
    ))
    assert failed.should_forward and not failed.replayed
    receipt = ledger.record(SCOPE, event)
    assert receipt.should_forward and not receipt.replayed
    assert receipt.event.to_payload() == event
    assert receipt.decision.planned != receipt.event.actual
    assert receipt.decision.learning_ref == "session-generation-17"
    # Replay with another key order, same values; typed instance is also valid.
    replayed = ledger.record(SCOPE, FeedbackEvent.from_payload(dict(reversed(list(event.items())))))
    assert replayed.replayed and not replayed.should_forward
    assert replayed.to_payload() == {"replayed": True}
    assert replayed.event == receipt.event


def test_fresh_receipt_is_committed_before_application_and_thread_safe():
    ledger = OutcomeLedger()
    decision = issue(ledger)
    event = feedback(decision)

    def consume(_i):
        r = ledger.record(SCOPE, event)
        # Simulate an external consumer selecting the one fresh receipt.
        return r.should_forward

    with ThreadPoolExecutor(max_workers=8) as pool:
        forwarded = list(pool.map(consume, range(32)))
    assert sum(forwarded) == 1
    # Even if that single external application failed, replays cannot apply
    # it again. This makes application at-most-once, not durable exactly-once.
    assert not ledger.record(SCOPE, event).should_forward


def test_conflicts_and_exact_pair_allowlist():
    ledger = OutcomeLedger()
    decision = issue(ledger)
    event = feedback(decision)
    ledger.record(SCOPE, event)
    reject(409, "event_conflict", lambda: ledger.record(SCOPE, dict(event, latency_ms=73)))
    reject(409, "attempt_conflict", lambda: ledger.record(SCOPE, dict(event, event_id="new-event")))
    reject(409, "request_conflict", lambda: ledger.record(SCOPE, dict(event, request_id="another")))
    # Each component is individually authorized, the cross-product pair is not.
    bad_pair = {"model_id": "model-a", "backend_id": "backend-b"}
    reject(409, "unauthorized_pair",
           lambda: ledger.record(SCOPE, dict(event, actual=bad_pair, event_id="fresh", attempt_id="fresh")))
    other = issue(ledger, request_id="gw-002")
    reject(409, "event_conflict", lambda: ledger.record(SCOPE, feedback(other)))
    # Event IDs are unique only within an authenticated scope, not globally.
    separate = issue(ledger, "tenant-b")
    assert ledger.record("tenant-b", feedback(separate)).should_forward


def test_unknown_expired_scope_and_restart():
    now = [10.0]
    ledger = OutcomeLedger(ttl_s=5, clock=lambda: now[0])
    decision = issue(ledger)
    event = feedback(decision)
    reject(404, "decision_not_found", lambda: ledger.record("tenant-b", event))
    reject(404, "decision_not_found", lambda: ledger.record(SCOPE, dict(event, decision_id="unknown")))
    assert not any("tenant-a" in repr(entry) for entry in ledger._entries.values())
    assert ledger.record(SCOPE, event).should_forward
    now[0] = 14.999
    assert ledger.record(SCOPE, event).replayed
    now[0] = 15
    reject(404, "decision_not_found", lambda: ledger.record(SCOPE, event))
    assert not ledger._entries and not ledger._event_index
    # Restarts never silently accept an event for a forgotten decision.
    reject(404, "decision_not_found", lambda: OutcomeLedger().record(SCOPE, event))


def test_capacity_refuses_live_eviction_and_limits_attempts():
    now = [0.0]
    ledger = OutcomeLedger(ttl_s=2, clock=lambda: now[0], max_decisions=1, max_attempts=1)
    decision = issue(ledger)
    event = feedback(decision)
    ledger.record(SCOPE, event)
    reject(503, "ledger_capacity", lambda: issue(ledger, request_id="gw-002"))
    reject(409, "attempt_capacity", lambda: ledger.record(SCOPE, dict(event, event_id="other",
                                                                    attempt_id="other")))
    assert ledger.record(SCOPE, event).replayed  # protection survives capacity
    now[0] = 3
    replacement = issue(ledger)
    assert replacement.decision_id != decision.decision_id
    assert ledger.record(SCOPE, feedback(replacement)).should_forward


def test_plan_requires_exact_authorized_primary_and_bounded_pairs():
    ledger = OutcomeLedger(max_pairs=1)
    reject(400, "invalid_plan", lambda: issue(ledger))
    pair = RoutePair("model-a", "backend-a")
    reject(400, "invalid_plan", lambda: ledger.issue(SCOPE, request_id="r", planned=pair,
           authorized_pairs=[RoutePair("model-b", "backend-b")]))
    got = ledger.issue(SCOPE, request_id="r", planned=pair, authorized_pairs=[pair])
    assert got.planned == pair and len(got.authorized_pairs) == 1


@pytest.mark.parametrize("override", FIXTURE["invalid_usage_overrides"])
def test_invalid_usage_does_not_poison_event_id(override):
    ledger = OutcomeLedger()
    decision = issue(ledger)
    event = feedback(decision)
    usage = dict(event["usage"], **override)
    reject(400, "invalid_feedback", lambda: ledger.record(SCOPE, dict(event, usage=usage)))
    assert ledger.record(SCOPE, event).should_forward


@pytest.mark.parametrize("override", [
    {"event_id": "not opaque\n"}, {"attempt_id": "x" * 129}, {"outcome": "partial"},
    {"latency_ms": float("nan")}, {"latency_ms": float("inf")}, {"latency_ms": -1},
    {"actual": {"model_id": "model-a", "backend_id": "backend-a", "key": "secret"}},
    {"usage": {"input_tokens": 1}}, {"usage": None}, {"prompt": "secret"},
    {"provider_error": "secret"}, {"actual": {"model_id": "m", "backend_id": "\ud800"}},
])
def test_reject_malformed_or_sensitive_extra_fields(override):
    ledger = OutcomeLedger()
    decision = issue(ledger)
    reject(400, "invalid_feedback", lambda: ledger.record(SCOPE, feedback(decision, **override)))


def test_cancelled_terminal_attempt_with_optional_fields_absent():
    ledger = OutcomeLedger()
    decision = issue(ledger)
    event = feedback(decision, outcome="cancelled")
    del event["usage"], event["latency_ms"]
    r = ledger.record(SCOPE, event)
    assert r.event.usage is None and r.event.latency_ms is None
    assert r.event.to_payload() == event
    assert ledger.record(SCOPE, event).replayed


def test_two_successful_hedged_attempts_have_no_authoritative_winner():
    ledger = OutcomeLedger()
    decision = issue(ledger)
    first = ledger.record(SCOPE, feedback(
        decision, event_id="primary-event", attempt_id="primary-attempt",
        actual=decision.planned.to_payload(), outcome="succeeded",
    ))
    second = ledger.record(SCOPE, feedback(
        decision, event_id="hedge-event", attempt_id="hedge-attempt",
        outcome="succeeded",
    ))
    assert first.should_forward and second.should_forward
    assert first.event.actual != second.event.actual
    assert first.event.outcome == second.event.outcome == "succeeded"
    # The planned pair remains a recommendation, not the served result.
    assert first.decision == second.decision == decision
    for receipt in (first, second):
        assert "served" not in receipt.event.to_payload()
        assert "winner" not in receipt.event.to_payload()
        assert ledger.record(SCOPE, receipt.event).replayed


def test_bounded_plan_snapshot_is_single_pass_and_copies_pairs():
    ledger = OutcomeLedger(max_pairs=1)
    primary = RoutePair("model-a", "backend-a")
    unauthorized = RoutePair("model-b", "backend-b")

    class Flapping(Sequence):
        calls = 0

        def __len__(self):
            return 1

        def __getitem__(self, index):
            return (primary,)[index]

        def __iter__(self):
            self.calls += 1
            return iter([primary] if self.calls == 1 else [primary, unauthorized])

    supplied = Flapping()
    d = ledger.issue(SCOPE, request_id="r", planned=primary, authorized_pairs=supplied)
    assert supplied.calls == 1
    assert d.authorized_pairs == (primary,)
    assert d.authorized_pairs[0] is not primary
    assert d.planned is not primary
    reject(409, "unauthorized_pair", lambda: ledger.record(SCOPE, feedback(d)))
    # Source mutable list changes do not mutate the stored plan.
    values = [primary]
    d2 = ledger.issue(SCOPE, request_id="r2", planned=primary, authorized_pairs=values)
    values[0] = unauthorized
    assert d2.authorized_pairs == (primary,)


def test_bad_clock_fails_closed_preserving_live_replay_protection():
    now = [10.0]

    def clock():
        if now[0] == "throw":
            raise RuntimeError("clock broken")
        return now[0]

    ledger = OutcomeLedger(clock=clock, ttl_s=5)
    d = issue(ledger)
    event = feedback(d)
    assert ledger.record(SCOPE, event).should_forward
    for bad_clock in (float("nan"), float("inf"), float("-inf"), 9.0, 1e308, "throw", True):
        now[0] = bad_clock
        reject(503, "ledger_clock_invalid", lambda: ledger.record(SCOPE, event))
        reject(503, "ledger_clock_invalid", lambda: issue(ledger, request_id="gw-002"))
        assert len(ledger._entries) == len(ledger._event_index) == 1
    now[0] = 11.0
    assert ledger.record(SCOPE, event).replayed
    assert issue(ledger, request_id="gw-002").decision_id != d.decision_id


def test_duplicate_issuance_is_not_request_level_attempt_dedupe():
    ledger = OutcomeLedger()
    first, second = issue(ledger), issue(ledger)
    assert first.request_id == second.request_id
    assert first.decision_id != second.decision_id
    assert ledger.record(SCOPE, feedback(first)).should_forward
    reject(409, "event_conflict", lambda: ledger.record(SCOPE, feedback(second)))
    # The gateway must retain the original decision ID; changing IDs and event
    # IDs can otherwise count a single actual upstream call twice.
    fresh = ledger.record(SCOPE, feedback(second, event_id="other-event"))
    assert fresh.should_forward and fresh.event.attempt_id == feedback(first)["attempt_id"]


def test_malformed_library_objects_are_rejected_safely():
    ledger = OutcomeLedger()
    d = issue(ledger)
    malformed = FeedbackEvent(d.request_id, d.decision_id, "e", "a", {}, "succeeded")
    reject(400, "invalid_feedback", lambda: ledger.record(SCOPE, malformed))
