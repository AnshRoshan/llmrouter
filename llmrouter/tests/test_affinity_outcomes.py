"""Authoritative final-only session bootstrap, bounded private generations."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from llmrouter.affinity import SessionPolicy
from llmrouter.affinity_outcomes import AffinityOutcomeCoordinator, AffinityPlan
from llmrouter.outcomes import OutcomeLedgerError, RoutePair
from llmrouter.types import WorkloadClass, WorkloadSource

SCOPE = "authenticated-tenant"
REF = "a" * 64
REF2 = "b" * 64
PF = "pf2:" + "c" * 32
IV = "iv2:" + "d" * 32
A = RoutePair("model-a", "backend-a")
B = RoutePair("model-b", "backend-b")
USAGE = dict(input_tokens=20, output_tokens=2, cache_read_tokens=80,
             cache_write_tokens=0, cache_miss_tokens=20)


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def make(**kwargs):
    clock = Clock()
    options = dict(clock=clock)
    options.update(kwargs)
    return AffinityOutcomeCoordinator(SCOPE, **options), clock


def selection(_):
    return AffinityPlan(A, [A, B], WorkloadClass.CHAT, WorkloadSource.EXPLICIT_TAG, .9, 100)


def issue(c, rid, ref=REF, *, pf=PF, iv=IV, select=selection, scope=SCOPE):
    return c.issue(scope, session_ref=ref, request_id=rid, prompt_fingerprint=pf,
                   invalidators_hash=iv, select=select)


def attempt(d, actual=A, usage=USAGE, *, ident="1", outcome="succeeded"):
    result = dict(request_id=d.decision.request_id, decision_id=d.decision.decision_id,
                  event_id=d.decision.request_id + "-event-" + ident,
                  attempt_id=d.decision.request_id + "-attempt-" + ident,
                  actual=actual.to_payload(), outcome=outcome)
    if usage is not None:
        result["usage"] = usage
    return result


def final(d, ident="1", outcome="succeeded"):
    result = dict(request_id=d.decision.request_id, decision_id=d.decision.decision_id,
                  final_event_id=d.decision.request_id + "-final", outcome=outcome)
    if outcome == "succeeded":
        result["served_attempt_id"] = d.decision.request_id + "-attempt-" + ident
    return result


def delivered(c, d, actual=A, usage=USAGE, *, ident="1"):
    c.record(SCOPE, attempt(d, actual, usage, ident=ident))
    return c.finalize(SCOPE, final(d, ident=ident))


def rejected(code, fn, status=None):
    with pytest.raises(OutcomeLedgerError) as caught:
        fn()
    assert caught.value.code == code
    if status is not None:
        assert caught.value.status == status


def test_bootstrap_actual_winner_only_and_detached_known_session():
    c, clock = make(session_ttl_s=20)
    seen = []

    def select(ctx):
        seen.append(ctx.session_key)
        assert ctx.session is None
        return selection(ctx)

    d = issue(c, "r1", select=select)
    assert not d.reused_session and c.snapshot(SCOPE, REF) is None
    assert seen[0].startswith("sid:aff2:") and REF not in seen[0]
    # Both hedges may succeed; only authoritative final B builds the pin.
    c.record(SCOPE, attempt(d, A))
    c.record(SCOPE, attempt(d, B, ident="2"))
    assert c.snapshot(SCOPE, REF) is None
    f = c.finalize(SCOPE, final(d, ident="2"))
    assert f.to_payload() == dict(replayed=False, status="bootstrapped",
                                  turn_recorded=True, session_created=True,
                                  learning_status="applied", learning_applied=True)
    s = c.snapshot(SCOPE, REF)
    assert (s.pinned_model, s.pinned_backend) == (B.model_id, B.backend_id)
    assert s.turns_seen == 1 and s.turns_seen_semantics == "recorded"
    assert s.observed_cache_hit_rate == pytest.approx(.8)
    assert s.invalidators_hash == IV and s.expires_at == 120
    assert d.decision.planned == A
    assert c.finalize(SCOPE, final(d, ident="2")).status == "replayed"
    assert c.snapshot(SCOPE, REF) == s
    rejected("final_event_conflict", lambda: c.finalize(SCOPE, final(d, ident="1")), 409)
    assert c.snapshot(SCOPE, REF) == s

    def select_known(ctx):
        assert ctx.session == s and ctx.session is not s
        assert ctx.session.session_key == ctx.session_key == seen[0]
        # The scorer can mutate a scratch session; no live state changes.
        ctx.session.pinned_model = "not-the-pin"
        ctx.session.turns_seen = 999
        ctx.session.record_usage(0, 999)
        return replace(selection(ctx), planned=B)

    clock.now += 5
    d2 = issue(c, "r2", select=select_known)
    assert d2.reused_session and c.snapshot(SCOPE, REF) == s
    zero_hit = dict(input_tokens=100, output_tokens=1, cache_read_tokens=0,
                    cache_write_tokens=0, cache_miss_tokens=100)
    f2 = delivered(c, d2, B, zero_hit)
    s2 = c.snapshot(SCOPE, REF)
    assert f2.status == "recorded" and f2.learning_applied and not f2.session_created
    assert s2.turns_seen == 2 and s2.expires_at == 125
    assert s2.observed_cache_hit_rate == pytest.approx(.168 / .51)
    assert c.finalize(SCOPE, final(d2)).status == "replayed"
    assert c.snapshot(SCOPE, REF) == s2
    # Detached inspection is safe too.
    s2.turns_seen = 77
    assert c.snapshot(SCOPE, REF).turns_seen == 2


@pytest.mark.parametrize("method", ["record_usage", "record_turn"])
def test_failed_warm_derivation_does_not_partially_update_session(monkeypatch, method):
    c, clock = make(session_ttl_s=20)
    delivered(c, issue(c, "boot"), B)
    before = c.snapshot(SCOPE, REF)
    clock.now = 105
    d = issue(c, "fault")
    zero_hit = dict(input_tokens=100, output_tokens=1, cache_read_tokens=0,
                    cache_write_tokens=0, cache_miss_tokens=100)
    c.record(SCOPE, attempt(d, B, zero_hit))
    original = getattr(SessionPolicy, method)
    calls = []

    def fail_after_mutation(self, *args, **kwargs):
        original(self, *args, **kwargs)
        calls.append((self.ewma_total, self.turns_seen))
        raise RuntimeError("synthetic warm update failure")

    with monkeypatch.context() as m:
        m.setattr(SessionPolicy, method, fail_after_mutation)
        with pytest.raises(RuntimeError, match="synthetic warm update failure"):
            c.finalize(SCOPE, final(d))

    assert calls == [(pytest.approx(.51), 2 if method == "record_turn" else 1)]
    # The injected exception occurred after the intended mutation.
    assert c.snapshot(SCOPE, REF) == before  # all stored policy fields
    assert c.finalize(SCOPE, final(d)).to_payload() == dict(
        replayed=True, status="replayed", turn_recorded=False,
        session_created=False, learning_status="not_applied", learning_applied=False)
    assert c.snapshot(SCOPE, REF) == before

    # The accepted final is consumed, not reapplied. The next distinct request
    # can record normally and learns once from the original warm state.
    clock.now = 107
    fresh = issue(c, "after-fault")
    assert fresh.reused_session
    assert delivered(c, fresh, B, zero_hit).to_payload() == dict(
        replayed=False, status="recorded", turn_recorded=True,
        session_created=False, learning_status="applied", learning_applied=True)
    hits = .7 * before.ewma_hits
    total = .7 * before.ewma_total + .3
    assert c.snapshot(SCOPE, REF) == replace(
        before, turns_seen=2, last_seen=107, expires_at=127,
        ewma_hits=hits, ewma_total=total, observed_cache_hit_rate=hits / total)


@pytest.mark.parametrize("usage,expected,hit", [
    (None, "missing_usage", None),
    (dict(input_tokens=20, output_tokens=2, cache_read_tokens=80, cache_write_tokens=0),
     "missing_cache_misses", None),
    (dict(input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
          cache_miss_tokens=0), "no_cache_observation", None),
    (dict(input_tokens=0, output_tokens=0, cache_read_tokens=100, cache_write_tokens=0,
          cache_miss_tokens=0), "applied", 1.0),
    (dict(input_tokens=100, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
          cache_miss_tokens=100), "applied", 0.0),
    (dict(input_tokens=1, output_tokens=0, cache_read_tokens=80, cache_write_tokens=20),
     "applied", .8),
])
def test_cache_evidence_missing_vs_known_zero(usage, expected, hit):
    c, _ = make()
    d = issue(c, "r")
    f = delivered(c, d, usage=usage)
    s = c.snapshot(SCOPE, REF)
    assert f.turn_recorded and f.learning_status == expected
    assert f.learning_applied is (expected == "applied")
    assert s.turns_seen == 1
    assert s.observed_cache_hit_rate == (None if hit is None else pytest.approx(hit))

    # The same evidence classes on a warm pin preserve all other policy fields.
    c, clock = make(session_ttl_s=20)
    delivered(c, issue(c, "warm"))
    before = c.snapshot(SCOPE, REF)
    clock.now = 105
    f = delivered(c, issue(c, "next"), usage=usage)
    assert f.status == "recorded" and f.turn_recorded and f.learning_status == expected
    expected_policy = replace(before, turns_seen=2, last_seen=105, expires_at=125)
    if hit is not None:
        hits = .7 * before.ewma_hits + .3 * hit
        total = .7 * before.ewma_total + .3
        expected_policy = replace(expected_policy, ewma_hits=hits, ewma_total=total,
                                  observed_cache_hit_rate=hits / total)
    assert c.snapshot(SCOPE, REF) == expected_policy


def test_failure_cancel_and_known_route_mismatch_never_mutate():
    c, clock = make()
    for outcome in ("failed", "cancelled"):
        d = issue(c, outcome)
        c.record(SCOPE, attempt(d, B))  # successful upstream not delivered
        f = c.finalize(SCOPE, final(d, outcome=outcome))
        assert f.status == "not_succeeded" and not f.turn_recorded
        assert c.snapshot(SCOPE, REF) is None
    delivered(c, issue(c, "boot"), A)
    s = c.snapshot(SCOPE, REF)
    clock.now += 1
    f = delivered(c, issue(c, "different"), B)
    assert f.status == "route_mismatch" and not f.turn_recorded and not f.learning_applied
    assert c.snapshot(SCOPE, REF) == s
    rejected("session_identity_mismatch", lambda: issue(c, "drift", iv="iv2:" + "e" * 32), 409)
    rejected("session_identity_mismatch", lambda: issue(c, "drift", pf="pf2:" + "e" * 32), 409)
    assert c.snapshot(SCOPE, REF) == s


def test_one_pending_request_and_exact_pair_ledger_validation():
    c, _ = make()
    d = issue(c, "r1")
    rejected("request_already_issued", lambda: issue(c, "r1"), 409)
    rejected("request_already_issued", lambda: issue(c, "r1", REF2), 409)
    rejected("session_busy", lambda: issue(c, "r2"), 409)
    unknown = attempt(d, RoutePair("other", "other"))
    rejected("unauthorized_pair", lambda: c.record(SCOPE, unknown), 409)
    with pytest.raises(OutcomeLedgerError):
        c.finalize(SCOPE, final(d))  # no successful attempt yet
    rejected("session_busy", lambda: issue(c, "r2"), 409)
    assert delivered(c, d).turn_recorded
    rejected("request_already_issued", lambda: issue(c, "r1"), 409)
    assert issue(c, "r2").reused_session


def test_simultaneous_plans_only_one_issued():
    c, _ = make()
    barrier = Barrier(2)

    def run(rid):
        barrier.wait()
        try:
            return issue(c, rid)
        except OutcomeLedgerError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(run, ("parallel-1", "parallel-2")))
    assert sum(r == "session_busy" for r in rows) == 1
    assert sum(not isinstance(r, str) for r in rows) == 1


def test_pending_expiration_late_final_cannot_mutate_new_generation():
    c, clock = make(pending_ttl_s=2, decision_ttl_s=10)
    old = issue(c, "old")
    clock.now += 3
    new = issue(c, "new")
    stale = delivered(c, old, B)
    assert stale.status == "stale_generation" and not stale.turn_recorded
    assert c.snapshot(SCOPE, REF) is None
    assert delivered(c, new, A).session_created
    s = c.snapshot(SCOPE, REF)
    assert c.finalize(SCOPE, final(old)).status == "replayed"
    assert c.snapshot(SCOPE, REF) == s
    clock.now += 10
    rejected("decision_not_found", lambda: c.finalize(SCOPE, final(old)), 404)
    assert issue(c, "old").reused_session  # live reservation ended with ledger TTL


def test_known_session_expired_before_final_cannot_bootstrap():
    c, clock = make(session_ttl_s=3, pending_ttl_s=5, decision_ttl_s=10)
    delivered(c, issue(c, "boot"))
    clock.now += 1
    d = issue(c, "known")
    clock.now += 3
    f = delivered(c, d)
    assert f.status == "expired_session" and not f.turn_recorded
    assert c.snapshot(SCOPE, REF) is None


@pytest.mark.parametrize("bound, expected", [
    ("max_sessions", "affinity_session_capacity"),
    ("max_pending", "affinity_pending_capacity"),
    ("max_decisions", "ledger_capacity"),
])
def test_capacity_rejects_without_live_eviction(bound, expected):
    c, clock = make(**{bound: 1}, session_ttl_s=3, pending_ttl_s=5, decision_ttl_s=10)
    d = issue(c, "first")
    rejected(expected, lambda: issue(c, "other", REF2), 503)
    assert delivered(c, d).session_created
    if bound != "max_pending":
        rejected(expected, lambda: issue(c, "other", REF2), 503)
    assert c.snapshot(SCOPE, REF).turns_seen == 1
    clock.now += 11
    assert not issue(c, "other", REF2).reused_session
    assert c.snapshot(SCOPE, REF) is None


def test_selector_error_detached_reentrant_and_rejected_plan_no_binding():
    c, clock = make()
    delivered(c, issue(c, "boot"))
    s = c.snapshot(SCOPE, REF)

    def boom(ctx):
        ctx.session.turns_seen = 99
        raise RuntimeError("fixture")

    with pytest.raises(RuntimeError, match="fixture"):
        issue(c, "retry", select=boom)
    assert c.snapshot(SCOPE, REF) == s
    rejected("affinity_reentrant_selection",
             lambda: issue(c, "retry", select=lambda ctx: c.snapshot(SCOPE, REF)), 409)
    rejected("invalid_plan", lambda: issue(
        c, "retry", select=lambda ctx: replace(selection(ctx), authorized_pairs=[B])), 400)
    assert c.snapshot(SCOPE, REF) == s
    assert issue(c, "retry").reused_session
    clock.now = float("nan")
    rejected("affinity_clock_invalid", lambda: c.snapshot(SCOPE, REF), 503)
    clock.now = 99
    rejected("affinity_clock_invalid", lambda: c.snapshot(SCOPE, REF), 503)
    clock.now = 101
    assert c.snapshot(SCOPE, REF) == s


def test_scope_and_opaque_identity_validation():
    c, _ = make()
    rejected("decision_not_found", lambda: issue(c, "r", scope="other"), 404)
    rejected("invalid_session_reference", lambda: issue(c, "r", "raw-customer-id"), 400)
    rejected("invalid_affinity_plan", lambda: issue(c, "r", pf="legacy-hash"), 400)
    # Same opaque ref under another tenant/coordinator never sees our state.
    delivered(c, issue(c, "r"))
    c2 = AffinityOutcomeCoordinator("other")
    assert c2.snapshot("other", REF) is None
    rejected("decision_not_found", lambda: c.snapshot("other", REF), 404)

def test_selector_pair_collection_snapshotted_and_replay_attempt_is_not_learning():
    c, _ = make()
    choices = [A, B]
    d = issue(c, "r", select=lambda ctx: replace(selection(ctx), authorized_pairs=choices))
    choices.clear()
    choices.append(RoutePair("other", "other"))
    x = attempt(d, B)
    assert c.record(SCOPE, x).should_forward
    assert c.record(SCOPE, x).replayed
    assert c.snapshot(SCOPE, REF) is None
    assert c.finalize(SCOPE, final(d)).session_created
    assert c.snapshot(SCOPE, REF).pinned_model == B.model_id
