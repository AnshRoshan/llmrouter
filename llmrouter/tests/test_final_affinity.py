"""Guarded learning must use a verified final actual attempt, never a guess."""
import copy
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

import pytest

from llmrouter.affinity import SessionPolicy, SessionStore
from llmrouter.final_affinity import FinalAffinityGuard
from llmrouter.outcomes import OutcomeLedger, OutcomeLedgerError, RoutePair
from llmrouter.types import WorkloadClass, WorkloadSource


FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "outcomes-v2.json").read_text())
SCOPE = "tenant-a"
SESSION_KEY = "sid:tenant-owned-opaque-session"
A = RoutePair("model-a", "backend-a")
B = RoutePair("model-b", "backend-b")
SAME_MODEL_OTHER_BACKEND = RoutePair("model-a", "backend-b")


def make_session(store, now, key=SESSION_KEY, pair=A):
    session = SessionPolicy(
        key, WorkloadClass.CHAT, WorkloadSource.EXPLICIT_TAG, .9,
        pair.model_id, pair.backend_id, now,
    )
    session.invalidators_hash = "stable-fingerprint"
    session.prefix_tokens = 2_000
    session.turns_seen = 3
    store.put(session, now)
    return session


def setup(*, know_session=True, pair=A, session_ttl=30, guard_ttl=60, max_generations=4):
    now = [10.0]
    store = SessionStore(idle_ttl_s=session_ttl)
    session = make_session(store, now[0], pair=pair) if know_session else None
    ledger = OutcomeLedger(ttl_s=120, clock=lambda: now[0])
    guard = FinalAffinityGuard(store, SCOPE, ledger, ttl_s=guard_ttl,
                               max_generations=max_generations, clock=lambda: now[0])
    return now, store, session, ledger, guard


def issue(guard, request_id="gw-001", key=SESSION_KEY):
    return guard.issue(
        SCOPE, session_key=key, request_id=request_id, planned=A,
        authorized_pairs=[A, B, SAME_MODEL_OTHER_BACKEND],
    )


def record(ledger, decision, pair=A, event_id="attempt-event", attempt_id="upstream-attempt", **kw):
    event = {
        **copy.deepcopy(FIXTURE["feedback"]),
        "request_id": decision.request_id, "decision_id": decision.decision_id,
        "actual": pair.to_payload(), "event_id": event_id, "attempt_id": attempt_id,
        **kw,
    }
    # Test unknown usage by omitting the whole object, not inventing zero.
    if event["usage"] is None:
        del event["usage"]
    return ledger.record(SCOPE, event)


def final_payload(decision, final_event_id="final-event", served_attempt_id="upstream-attempt",
                  outcome="succeeded"):
    obj = {"request_id": decision.request_id, "decision_id": decision.decision_id,
           "final_event_id": final_event_id, "outcome": outcome}
    if outcome == "succeeded":
        obj["served_attempt_id"] = served_attempt_id
    return obj


def unchanged(session):
    return (session.pinned_model, session.pinned_backend, session.pinned_at,
            session.switched_at, session.expires_at, session.last_seen,
            session.turns_seen, session.prefix_tokens, session.invalidators_hash,
            session.stranded_count, session.workload, session.source, session.confidence)


def all_state(session):
    return (unchanged(session), session.ewma_hits, session.ewma_total, session.observed_cache_hit_rate)


def assert_skipped(result, status, session, before):
    assert result.learning_status == status
    assert not result.learning_applied
    assert all_state(session) == before


def test_fresh_final_selects_actual_winning_attempt_only_with_no_session_touch():
    _now, store, session, ledger, guard = setup()
    before = unchanged(session)
    d = issue(guard)
    assert d.learning_ref and SESSION_KEY not in repr(d)
    # Both upstream attempts succeed; the losing hedge would teach a cold
    # cache, but the final delivered result names the warm actual pinned pair.
    record(ledger, d, B, "hedge-event", "hedge", usage={
        "input_tokens": 2_000, "output_tokens": 100, "cache_read_tokens": 0,
        "cache_write_tokens": 0, "cache_miss_tokens": 2_000,
    })
    selected = record(ledger, d)
    assert session.observed_cache_hit_rate is None
    payload = final_payload(d)
    result = guard.finalize(SCOPE, payload)
    assert result.receipt.served_attempt == selected.event
    assert result.learning_status == "applied" and result.learning_applied
    assert session.observed_cache_hit_rate == pytest.approx(.8)
    assert session.ewma_total == pytest.approx(.3)
    assert unchanged(session) == before
    assert len(store) == 1
    assert result.to_payload() == {"replayed": False, "learning_applied": True, "learning_status": "applied"}
    state = all_state(session)
    assert_skipped(guard.finalize(SCOPE, payload), "replayed", session, state)


def test_actual_fallback_can_learn_only_if_it_is_already_the_pinned_pair():
    _now, _, session, ledger, guard = setup(pair=B)
    d = issue(guard)
    assert d.planned == A  # recommendation is not the cache-learning identity
    record(ledger, d, B)
    assert guard.finalize(SCOPE, final_payload(d)).learning_applied
    assert (session.pinned_model, session.pinned_backend) == (B.model_id, B.backend_id)
    assert session.observed_cache_hit_rate == pytest.approx(.8)


@pytest.mark.parametrize("actual", [B, SAME_MODEL_OTHER_BACKEND])
def test_authorized_different_model_or_backend_does_not_repin_or_pollute_ewma(actual):
    _now, _, session, ledger, guard = setup()
    session.record_usage(9, 1)
    before = all_state(session)
    d = issue(guard)
    record(ledger, d, actual)
    assert_skipped(guard.finalize(SCOPE, final_payload(d)), "route_mismatch", session, before)


def test_latest_generation_wins_even_if_older_request_final_arrives_first():
    _now, _, session, ledger, guard = setup()
    first = issue(guard, "gw-001")
    second = issue(guard, "gw-002")
    assert first.learning_ref != second.learning_ref
    record(ledger, first, event_id="first")
    record(ledger, second, event_id="second")
    before = all_state(session)
    assert_skipped(guard.finalize(SCOPE, final_payload(first, "first-final")),
                   "stale_generation", session, before)
    assert guard.finalize(SCOPE, final_payload(second, "second-final")).learning_applied
    assert session.ewma_total == pytest.approx(.3)


def test_distinct_issued_decision_cannot_reuse_another_generation_token():
    _now, _, session, ledger, guard = setup()
    d = issue(guard)
    # A trusted program accidentally copied a ref into a direct ledger issue.
    other = ledger.issue(SCOPE, request_id="gw-002", planned=A, authorized_pairs=[A],
                        learning_ref=d.learning_ref)
    record(ledger, other, event_id="other")
    before = all_state(session)
    assert_skipped(guard.finalize(SCOPE, final_payload(other, "other-final")),
                   "decision_mismatch", session, before)
    record(ledger, d, event_id="correct")
    assert guard.finalize(SCOPE, final_payload(d, "correct-final")).learning_applied


@pytest.mark.parametrize("field,value", [
    ("invalidators_hash", "new-fingerprint"), ("turns_seen", 4), ("prefix_tokens", 3_000),
    ("pinned_backend", "backend-c"), ("pinned_at", 11), ("switched_at", 11),
])
def test_untracked_session_mutation_makes_generation_unsafe(field, value):
    _now, _, session, ledger, guard = setup()
    d = issue(guard)
    record(ledger, d)
    setattr(session, field, value)
    before = all_state(session)
    assert_skipped(guard.finalize(SCOPE, final_payload(d)), "session_changed", session, before)


def test_other_learning_on_session_makes_generation_unsafe():
    _now, _, session, ledger, guard = setup()
    d = issue(guard)
    record(ledger, d)
    session.record_usage(1, 9)
    before = all_state(session)
    assert_skipped(guard.finalize(SCOPE, final_payload(d)), "session_changed", session, before)


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_failed_cancelled_final_does_not_learn_even_if_upstream_succeeded(outcome):
    _now, _, session, ledger, guard = setup()
    d = issue(guard)
    record(ledger, d)
    before = all_state(session)
    assert_skipped(guard.finalize(SCOPE, final_payload(d, outcome=outcome)),
                   "not_succeeded", session, before)


def test_expired_session_is_not_refreshed():
    now, store, session, ledger, guard = setup(session_ttl=2)
    d = issue(guard)
    record(ledger, d)
    now[0] = 13
    before = all_state(session)
    assert_skipped(guard.finalize(SCOPE, final_payload(d)), "expired_session", session, before)
    assert store.peek(SESSION_KEY) is session  # no get/evict/put side effects
    assert session.expires_at == 12


def test_recreated_or_evicted_session_with_same_key_is_not_updated():
    now, store, original, ledger, guard = setup()
    d = issue(guard)
    record(ledger, d)
    store.evict(SESSION_KEY)
    recreated = make_session(store, now[0])
    before = all_state(recreated)
    old = all_state(original)
    assert_skipped(guard.finalize(SCOPE, final_payload(d)), "unknown_session", recreated, before)
    assert all_state(original) == old


def test_unknown_or_expired_before_issue_is_not_created_or_rebound():
    now, store, _, ledger, guard = setup(know_session=False)
    d = issue(guard)
    assert d.learning_ref is None and len(store) == 0
    record(ledger, d)
    assert guard.finalize(SCOPE, final_payload(d)).learning_status == "no_generation"
    assert len(store) == 0
    old = make_session(store, now[0])
    now[0] = old.expires_at + 1
    d2 = issue(guard, "gw-002")
    assert d2.learning_ref is None
    record(ledger, d2, event_id="second")
    before = all_state(old)
    assert_skipped(guard.finalize(SCOPE, final_payload(d2, "second-final")),
                   "no_generation", old, before)


@pytest.mark.parametrize("usage,status,rate", [
    (None, "missing_usage", None),
    ({"input_tokens": 100, "output_tokens": 0, "cache_read_tokens": 0,
      "cache_write_tokens": 0}, "no_cache_observation", None),
    ({"input_tokens": 100, "output_tokens": 0, "cache_read_tokens": 0,
      "cache_write_tokens": 0, "cache_miss_tokens": 0}, "no_cache_observation", None),
    ({"input_tokens": 100, "output_tokens": 0, "cache_read_tokens": 0,
      "cache_write_tokens": 0, "cache_miss_tokens": 100}, "applied", 0),
    ({"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
      "cache_write_tokens": 100}, "applied", 0),
    ({"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 100,
      "cache_write_tokens": 0, "cache_miss_tokens": 0}, "applied", 1),
])
def test_distinguish_absent_usage_from_real_zero_and_full_hits(usage, status, rate):
    _now, _, session, ledger, guard = setup()
    d = issue(guard)
    record(ledger, d, usage=usage)
    before = unchanged(session)
    result = guard.finalize(SCOPE, final_payload(d))
    assert result.learning_status == status
    assert result.learning_applied == (status == "applied")
    assert session.observed_cache_hit_rate == rate
    assert session.ewma_total == pytest.approx(.3 if rate is not None else 0)
    assert unchanged(session) == before


def test_ledger_finalization_owner_cannot_reapply_replayed_or_fabricated_receipt():
    _now, _, session, ledger, guard = setup()
    d = issue(guard)
    record(ledger, d)
    payload = final_payload(d)
    receipt = ledger.finalize(SCOPE, payload)
    before = all_state(session)
    with pytest.raises(OutcomeLedgerError) as error:
        guard.finalize(SCOPE, {"receipt": receipt, "learning_applied": True})
    assert error.value.code == "invalid_finalization"
    assert_skipped(guard.finalize(SCOPE, payload), "replayed", session, before)


def test_wrong_scope_fails_before_any_session_learning():
    _now, _, session, ledger, guard = setup()
    d = issue(guard)
    record(ledger, d)
    before = all_state(session)
    with pytest.raises(OutcomeLedgerError) as error:
        guard.finalize("tenant-b", final_payload(d))
    assert (error.value.status, error.value.code) == (404, "decision_not_found")
    assert all_state(session) == before
    assert guard.finalize(SCOPE, final_payload(d)).learning_applied


def test_guard_capacity_unbound_decision_and_ttl_without_live_eviction():
    now, store, session, ledger, guard = setup(max_generations=1, guard_ttl=2)
    first = issue(guard)
    second_session = make_session(store, now[0], "sid:another")
    second = issue(guard, "gw-002", "sid:another")
    assert second.learning_ref is None
    record(ledger, first, event_id="first")
    record(ledger, second, event_id="second")
    assert guard.finalize(SCOPE, final_payload(first, "first-final")).learning_applied
    before = all_state(second_session)
    assert_skipped(guard.finalize(SCOPE, final_payload(second, "second-final")),
                   "no_generation", second_session, before)
    now[0] = 13
    third = issue(guard, "gw-003", "sid:another")
    assert third.learning_ref is not None
    record(ledger, third, event_id="third")
    now[0] = 16
    before = all_state(second_session)
    assert_skipped(guard.finalize(SCOPE, final_payload(third, "third-final")),
                   "stale_generation", second_session, before)
    assert session.observed_cache_hit_rate == pytest.approx(.8)


def test_explicit_invalidate_before_non_guarded_session_use():
    _now, _, session, ledger, guard = setup()
    d = issue(guard)
    guard.invalidate(SCOPE, SESSION_KEY)
    record(ledger, d)
    before = all_state(session)
    assert_skipped(guard.finalize(SCOPE, final_payload(d)), "stale_generation", session, before)


def test_concurrent_final_replays_update_ewma_once():
    _now, _, session, ledger, guard = setup()
    d = issue(guard)
    record(ledger, d)
    payload = final_payload(d)
    before = unchanged(session)
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda _: guard.finalize(SCOPE, payload), range(32)))
    assert sum(r.learning_applied for r in results) == 1
    assert session.ewma_total == pytest.approx(.3)
    assert unchanged(session) == before


def test_invalid_guard_clock_after_verified_acceptance_is_not_relearned():
    now = [10.0]
    store = SessionStore(idle_ttl_s=30)
    session = make_session(store, 10)
    ledger = OutcomeLedger(ttl_s=120, clock=lambda: 10)
    guard = FinalAffinityGuard(store, SCOPE, ledger, clock=lambda: now[0])
    d = issue(guard)
    record(ledger, d)
    before = all_state(session)
    now[0] = float("nan")
    assert_skipped(guard.finalize(SCOPE, final_payload(d)), "clock_invalid", session, before)
    now[0] = 11
    assert_skipped(guard.finalize(SCOPE, final_payload(d)), "replayed", session, before)


def test_corrupted_existing_session_key_is_not_learned():
    _now, _, session, ledger, guard = setup()
    d = issue(guard)
    record(ledger, d)
    session.session_key = []  # malformed internal replacement, not a new prompt/ID
    before = all_state(session)
    assert_skipped(guard.finalize(SCOPE, final_payload(d)), "unknown_session", session, before)
