"""Authoritative final delivered outcome, separate from attempt acceptance."""
from concurrent.futures import ThreadPoolExecutor
import copy
import json
from pathlib import Path

import pytest

from llmrouter.outcomes import FinalOutcome, OutcomeLedger, OutcomeLedgerError, RoutePair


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


def attempt(decision, **overrides):
    return {
        **copy.deepcopy(FIXTURE["feedback"]),
        "request_id": decision.request_id, "decision_id": decision.decision_id,
        **overrides,
    }


def final(decision, **overrides):
    return {
        **copy.deepcopy(FIXTURE["finalization"]),
        "request_id": decision.request_id, "decision_id": decision.decision_id,
        **overrides,
    }


def reject(status, code, call):
    with pytest.raises(OutcomeLedgerError) as err:
        call()
    assert (err.value.status, err.value.code) == (status, code)


def test_authoritative_hedge_winner_references_actual_usage_and_late_reports():
    ledger = OutcomeLedger()
    d = issue(ledger)
    a = ledger.record(SCOPE, attempt(
        d, event_id="primary-event", attempt_id="primary-attempt",
        actual=d.planned.to_payload(), outcome="succeeded",
    ))
    b = ledger.record(SCOPE, attempt(d))
    assert a.should_forward and b.should_forward
    event = final(d)
    receipt = ledger.finalize(SCOPE, event)
    assert receipt.should_forward and not receipt.replayed
    assert receipt.final.to_payload() == event
    assert receipt.served_attempt == b.event
    assert receipt.served_attempt.actual != receipt.decision.planned
    assert receipt.served_attempt.usage.cache_read_tokens == 8_000
    assert receipt.decision.learning_ref == d.learning_ref
    # Another authorized terminal report remains valid for attempt accounting;
    # it may not retroactively change the final request result.
    assert ledger.record(SCOPE, attempt(
        d, event_id="late-event", attempt_id="late-attempt",
        actual=d.planned.to_payload(), outcome="succeeded",
    )).should_forward
    replay = ledger.finalize(SCOPE, FinalOutcome.from_payload(dict(reversed(list(event.items())))))
    assert replay.replayed and not replay.should_forward
    assert replay.to_payload() == {"replayed": True}
    assert replay.served_attempt == b.event
    reject(409, "final_event_conflict", lambda: ledger.finalize(
        SCOPE, dict(event, served_attempt_id="primary-attempt")))
    reject(409, "request_final_conflict", lambda: ledger.finalize(
        SCOPE, dict(event, final_event_id="another-final")))


def test_reordered_missing_or_unsuccessful_attempt_does_not_reserve_finalization():
    ledger = OutcomeLedger()
    d = issue(ledger)
    event = final(d)
    reject(409, "served_attempt_not_found", lambda: ledger.finalize(SCOPE, event))
    ledger.record(SCOPE, attempt(d, event_id="failed-event", attempt_id="failed-attempt",
                                 outcome="failed"))
    reject(409, "served_attempt_not_successful", lambda: ledger.finalize(
        SCOPE, dict(event, served_attempt_id="failed-attempt")))
    sibling = issue(ledger)
    ledger.record(SCOPE, attempt(sibling, event_id="sibling-event", attempt_id="sibling-attempt"))
    reject(409, "served_attempt_not_found", lambda: ledger.finalize(
        SCOPE, dict(event, served_attempt_id="sibling-attempt")))
    ledger.record(SCOPE, attempt(d))
    assert ledger.finalize(SCOPE, event).should_forward


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_no_winner_when_delivery_failed_or_cancelled_even_if_upstream_succeeded(outcome):
    ledger = OutcomeLedger()
    d = issue(ledger)
    ledger.record(SCOPE, attempt(d))
    event = final(d, outcome=outcome)
    reject(400, "invalid_finalization", lambda: ledger.finalize(SCOPE, event))
    del event["served_attempt_id"]
    receipt = ledger.finalize(SCOPE, event)
    assert receipt.should_forward and receipt.served_attempt is None
    assert receipt.final.to_payload() == event
    assert ledger.finalize(SCOPE, event).replayed
    reject(409, "final_event_conflict", lambda: ledger.finalize(SCOPE, final(d)))


def test_final_id_unique_within_scope_and_exact_request_binding():
    ledger = OutcomeLedger()
    d = issue(ledger)
    d2 = issue(ledger, request_id="gw-002")
    ledger.record(SCOPE, attempt(d))
    ledger.record(SCOPE, attempt(d2, event_id="event-gw2"))
    event = final(d)
    reject(409, "request_conflict", lambda: ledger.finalize(
        SCOPE, dict(event, request_id="not-gw-001")))
    reject(404, "decision_not_found", lambda: ledger.finalize("tenant-b", event))
    reject(404, "decision_not_found", lambda: ledger.finalize(
        SCOPE, dict(event, decision_id="unknown")))
    ledger.finalize(SCOPE, event)
    reject(409, "final_event_conflict", lambda: ledger.finalize(SCOPE, final(d2)))
    # The namespace is per authenticated scope, not globally shared.
    other = issue(ledger, "tenant-b")
    ledger.record("tenant-b", attempt(other))
    assert ledger.finalize("tenant-b", final(other)).should_forward
    # Attempt IDs and final event IDs are separate event namespaces.
    assert ledger.finalize(SCOPE, final(d2, final_event_id="event-gw2")).should_forward


def test_request_final_reservation_survives_earlier_decision_expiry():
    now = [0.0]
    ledger = OutcomeLedger(ttl_s=5, clock=lambda: now[0])
    first = issue(ledger)
    ledger.record(SCOPE, attempt(first))
    first_event = final(first)
    ledger.finalize(SCOPE, first_event)
    now[0] = 4
    sibling = issue(ledger)  # e.g. a repeated /decide for same request
    ledger.record(SCOPE, attempt(sibling, event_id="event-sibling"))
    reject(409, "request_final_conflict", lambda: ledger.finalize(
        SCOPE, final(sibling, final_event_id="new-id")))
    now[0] = 5
    reject(404, "decision_not_found", lambda: ledger.finalize(SCOPE, first_event))
    assert first.decision_id not in ledger._entries
    reject(409, "request_final_conflict", lambda: ledger.finalize(
        SCOPE, final(sibling, final_event_id="new-id")))
    other = issue(ledger, request_id="gw-002")
    ledger.record(SCOPE, attempt(other, event_id="event-other"))
    reject(409, "final_event_conflict", lambda: ledger.finalize(SCOPE, final(other)))
    now[0] = 9  # the last associated decision expired; dedupe reservation ends
    assert ledger.finalize(SCOPE, final(other)).should_forward
    reject(404, "decision_not_found", lambda: OutcomeLedger().finalize(SCOPE, first_event))
    assert len(ledger._requests) <= len(ledger._entries)
    assert len(ledger._final_event_index) <= len(ledger._requests)
    now[0] = 11
    reject(404, "decision_not_found", lambda: ledger.finalize(SCOPE, final(other)))
    assert not ledger._requests and not ledger._final_event_index


def test_final_replay_is_committed_before_application_and_thread_safe():
    ledger = OutcomeLedger()
    d = issue(ledger)
    ledger.record(SCOPE, attempt(d))
    event = final(d)

    with ThreadPoolExecutor(max_workers=8) as pool:
        forwarded = list(pool.map(lambda _: ledger.finalize(SCOPE, event).should_forward, range(32)))
    assert sum(forwarded) == 1
    assert not ledger.finalize(SCOPE, event).should_forward


@pytest.mark.parametrize("override", [
    {"outcome": "unknown"}, {"outcome": "failed"}, {"outcome": "cancelled"},
    {"served_attempt_id": None}, {"served_attempt_id": 12},
    {"final_event_id": "x" * 129}, {"decision_id": None}, {"request_id": "bad id"},
    {"actual": {"model_id": "x", "backend_id": "y"}}, {"usage": {}},
    {"prompt": "private"},
])
def test_finalization_rejects_unknown_fields_or_invalid_winner_shape(override):
    ledger = OutcomeLedger()
    d = issue(ledger)
    ledger.record(SCOPE, attempt(d))
    reject(400, "invalid_finalization", lambda: ledger.finalize(SCOPE, final(d, **override)))
    assert ledger.finalize(SCOPE, final(d)).should_forward


def test_success_requires_served_attempt_id():
    ledger = OutcomeLedger()
    d = issue(ledger)
    event = final(d)
    del event["served_attempt_id"]
    reject(400, "invalid_finalization", lambda: ledger.finalize(SCOPE, event))


def test_finalization_does_not_evict_live_decision_or_reopen_capacity():
    ledger = OutcomeLedger(max_decisions=1)
    d = issue(ledger)
    ledger.record(SCOPE, attempt(d))
    ledger.finalize(SCOPE, final(d))
    reject(503, "ledger_capacity", lambda: issue(ledger))
    assert ledger.finalize(SCOPE, final(d)).replayed


def test_finalization_fails_closed_on_invalid_clock_without_reserving_result():
    now = [10.0]
    ledger = OutcomeLedger(clock=lambda: now[0], ttl_s=5)
    d = issue(ledger)
    ledger.record(SCOPE, attempt(d))
    event = final(d)
    now[0] = float("nan")
    reject(503, "ledger_clock_invalid", lambda: ledger.finalize(SCOPE, event))
    now[0] = 11.0
    assert ledger.finalize(SCOPE, event).should_forward
    now[0] = 10.5
    reject(503, "ledger_clock_invalid", lambda: ledger.finalize(SCOPE, event))
    now[0] = 12.0
    assert ledger.finalize(SCOPE, event).replayed
