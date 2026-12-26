"""The coordinator's actual delivered observations affect a later read-only plan."""
from __future__ import annotations

from dataclasses import replace

import pytest

from llmrouter import Constraints, Message, Router, RoutingRequest, WorkloadClass, WorkloadSource
from llmrouter.affinity_outcomes import AffinityOutcomeCoordinator, AffinityPlan
from llmrouter.canonical_identity import IdentityConfig
from llmrouter.outcomes import RoutePair
from llmrouter.signals import WorkloadSignal
from llmrouter.store import take_snapshot

IDENTITY = IdentityConfig("canonical-v2", "trusted-fixture")
SCOPE = "trusted-scope"
REF = "a" * 64
SID = "aff2:" + "b" * 64
PAIR = RoutePair("gpt-mini-class", "openai")


def req(session_id=SID, *, workload=WorkloadClass.CHAT, role="system",
        content="s" * 8000, pairs=((PAIR.model_id, PAIR.backend_id),), identity=IDENTITY):
    return RoutingRequest(
        (Message(role, content), Message("user", "hello fixture")),
        workload=workload, session_id=session_id, expected_gap_s=5, expected_turns=10,
        constraints=Constraints(allowed_pairs=pairs), identity=identity,
    )


def use_snapshot(router, cursor, context):
    request = req(context.session_key.removeprefix("sid:"))
    return request, router.engine.decide_detached(request, context.session, now=cursor[0])


def actual_flow(router, coordinator, cursor):
    template = req("stable-reference")
    decisions = []

    def issue(rid):
        def select(ctx):
            r, d = use_snapshot(router, cursor, ctx)
            decisions.append((r, d, ctx.session))
            return AffinityPlan(RoutePair(d.model_id, d.backend_id),
                                [RoutePair(c.model_id, c.backend_id) for c in d.candidates],
                                d.workload, d.workload_source, d.workload_confidence,
                                router.engine.estimate_prefix_tokens(r))
        return coordinator.issue(
            SCOPE, session_ref=REF, request_id=rid,
            prompt_fingerprint=template.prompt_fingerprint(),
            invalidators_hash=template.invalidators_fingerprint(), select=select,
        ).decision

    def finish(d, *, succeed=True):
        # Synthetic authoritative delivery of known actual pair and normalized
        # explicit misses. Two samples cross SessionPolicy's EWMA threshold.
        rid = d.request_id
        coordinator.record(SCOPE, {
            "request_id": rid, "decision_id": d.decision_id, "event_id": rid + "-event",
            "attempt_id": rid + "-attempt", "actual": PAIR.to_payload(), "outcome": "succeeded",
            "usage": {"input_tokens": 1200, "output_tokens": 10, "cache_read_tokens": 800,
                      "cache_write_tokens": 0, "cache_miss_tokens": 1200},
        })
        final = {"request_id": rid, "decision_id": d.decision_id, "final_event_id": rid + "-final",
                 "outcome": "succeeded" if succeed else "failed"}
        if succeed:
            final["served_attempt_id"] = rid + "-attempt"
        return coordinator.finalize(SCOPE, final)

    return issue, finish, decisions


def strip_clock(snap):
    # Compare durable engine/health/counter fields; no session state is added.
    result = dict(snap)
    result.pop("saved_wall", None)
    # Existing backend timestamp ages may be relative to wall; zero health
    # values in this test are stable independent of time.
    return result


def test_authoritative_samples_change_next_detached_candidate_without_touching_router():
    router = Router.pure(identity=IDENTITY)
    cursor = [100.0]
    c = AffinityOutcomeCoordinator(SCOPE, clock=lambda: cursor[0])
    issue, finish, decisions = actual_flow(router, c, cursor)
    before = strip_clock(take_snapshot(router))

    d1 = issue("one")
    r1, cold, snapshot0 = decisions[-1]
    assert snapshot0 is None and not cold.reused_session
    assert cold.candidates[0].affinity == 0
    assert cold.candidates[0].cost_usd == pytest.approx(.001731225, abs=1e-12)
    assert c.snapshot(SCOPE, REF) is None
    assert finish(d1).session_created
    cursor[0] += 1
    d2 = issue("two")
    assert decisions[-1][1].reused_session
    assert finish(d2).learning_applied
    cursor[0] += 1
    state = c.snapshot(SCOPE, REF)
    assert state.turns_seen == 2 and state.ewma_total == pytest.approx(.51)
    assert state.observed_cache_hit_rate == pytest.approx(.4)
    d3 = issue("three")
    request, warm, snapshot = decisions[-1]
    candidate = warm.candidates[0]
    assert warm.reused_session and candidate.affinity == pytest.approx(.4)
    assert candidate.cost_usd > cold.candidates[0].cost_usd
    assert candidate.cost_usd == pytest.approx(.002462925, abs=1e-12)
    prefix = router.engine.estimate_prefix_tokens(request)
    total = router.engine.estimate_total_tokens(request)
    expected = router.engine.estimate_turn_cost(
        router.prices.require(PAIR.model_id), prefix, state.observed_cache_hit_rate, total_tokens=total,
    )
    assert candidate.cost_usd == pytest.approx(expected)
    assert snapshot == state == c.snapshot(SCOPE, REF)
    for _ in range(4):
        repeat = router.engine.decide_detached(request, snapshot, now=cursor[0])
        assert repeat.candidates == warm.candidates
        assert snapshot == state
    # No plan or attempt side effects; failed final does not record a turn.
    assert not finish(d3, succeed=False).turn_recorded
    assert c.snapshot(SCOPE, REF) == state
    assert strip_clock(take_snapshot(router)) == before
    assert router.last_decision is None and router.stats()["decisions"] == 0
    assert len(router.sessions) == 0


def test_detached_uses_no_classifier_fingerprints_or_lazy_health(monkeypatch):
    class Classifier:
        calls = 0
        def classify(self, _req):
            self.calls += 1
            return WorkloadSignal(WorkloadClass.CHAT, WorkloadSource.CLASSIFIER, .8, "fixture")

    classifier = Classifier()
    router = Router.pure(identity=IDENTITY, classifier=classifier)
    e = router.engine
    health = router.backends.health("openai")
    health.open_until = 100  # eligible HALF_OPEN at now=101; preview doesn't claim
    before = replace(health)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("unexpected live mutation/access")
    monkeypatch.setattr(router.resolver, "resolve", forbidden)  # no custom resolver callback either
    for attr in ("get", "put", "observe"):
        monkeypatch.setattr(router.resolver.fingerprints, attr, forbidden)
    monkeypatch.setattr(router.backends, "health", forbidden)
    for attr in ("get", "touch", "put", "peek"):
        monkeypatch.setattr(router.sessions, attr, forbidden)
    # First-turn abstention would normally call custom classifier. Detached
    # mode disables it entirely, while static declared profiles remain usable.
    request = req(workload=None, content="a" * 8000)
    decision = e.decide_detached(request, None, now=101)
    assert decision.backend_id == "openai"
    assert classifier.calls == 0 and health == before
    assert len(router.resolver.fingerprints) == 0
    assert health.half_open_probes == 0 and health.in_flight == 0
    health.half_open_probes = 1
    with pytest.raises(RuntimeError, match="every candidate"):
        e.decide_detached(request, None, now=101)
    assert health.half_open_probes == 1
    # Simulate a registered spec with absent health: detached fails closed,
    # never falls back to the lazy health() path.
    router.backends._health.pop("openai")
    with pytest.raises(RuntimeError, match="every candidate"):
        e.decide_detached(request, None, now=101)
    assert router.backends.peek_health("openai") is None


def test_detached_rejects_wrong_key_roles_identity_and_invalid_snapshot():
    router = Router.pure(identity=IDENTITY)
    cursor = [100.]
    c = AffinityOutcomeCoordinator(SCOPE, clock=lambda: cursor[0])
    issue, finish, decisions = actual_flow(router, c, cursor)
    finish(issue("one"))
    r = decisions[-1][0]
    s = c.snapshot(SCOPE, REF)
    e = router.engine
    assert e.decide_detached(r, s, now=100).reused_session
    for bad in (
        req("raw-customer-id"), req(SID, pairs=None), req(SID, pairs=()),
        req(r.session_id, role="developer"), req(r.session_id, content="drift"),
        req(r.session_id, identity=IdentityConfig("canonical-v2", "other")),
    ):
        with pytest.raises(ValueError, match="detached"):
            e.decide_detached(bad, s, now=100)
    for bad in (
        replace(s, session_key="sid:" + SID),
        replace(s, turns_seen_semantics="legacy_lookup_baseline"),
        replace(s, turns_seen=0), replace(s, expires_at=100),
        replace(s, last_seen=101), replace(s, ewma_total=2),
        replace(s, observed_cache_hit_rate=None),
    ):
        with pytest.raises(ValueError, match="detached"):
            e.decide_detached(r, bad, now=100)
    with pytest.raises(ValueError, match="detached"):
        Router.pure().engine.decide_detached(r, None, now=100)
    assert c.snapshot(SCOPE, REF) == s and len(router.sessions) == 0


def test_legacy_stateless_classifier_behavior_not_changed():
    class Classifier:
        calls = 0
        def classify(self, _req):
            self.calls += 1
            return WorkloadSignal(WorkloadClass.CHAT, WorkloadSource.CLASSIFIER, .8, "fixture")

    clf = Classifier()
    e = Router.pure(identity=IDENTITY, classifier=clf).engine
    r = req(workload=None, content="a" * 8000)
    old = e.decide(r, None, now=100, stateless=True)
    assert clf.calls == 1 and old.workload_source == WorkloadSource.CLASSIFIER
    detached = e.decide_detached(r, None, now=100)
    assert clf.calls == 1 and detached.workload_source == WorkloadSource.DEFAULT

def test_forced_migration_mutates_only_scratch_copy():
    router = Router.pure(identity=IDENTITY)
    cursor = [100.]
    c = AffinityOutcomeCoordinator(SCOPE, clock=lambda: cursor[0])
    issue, finish, decisions = actual_flow(router, c, cursor)
    finish(issue("one"))
    snapshot = c.snapshot(SCOPE, REF)
    r = req(decisions[-1][0].session_id, pairs=(("claude-haiku-class", "anthropic"),))
    old = replace(snapshot)
    for _ in range(2):
        choice = router.engine.decide_detached(r, snapshot, now=101)
        assert choice.switched and choice.backend_id == "anthropic"
        assert snapshot == old
    assert c.snapshot(SCOPE, REF) == old
