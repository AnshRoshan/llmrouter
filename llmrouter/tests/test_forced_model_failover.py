"""Forced cross-model failover preserves the ranked eligible pair."""
from dataclasses import replace
from pathlib import Path
import json

import pytest

from llmrouter import BackendRegistry, BackendSpec, PriceRegistry, Router, RoutingRequest
from llmrouter.adapters import Usage
from llmrouter.affinity_outcomes import AffinityOutcomeCoordinator, AffinityPlan
from llmrouter.canonical_identity import IdentityConfig
from llmrouter.outcomes import RoutePair

FIXTURE = json.loads((Path(__file__).parent / "fixtures/forced-model-failover.json").read_text())
OLD, TARGET = FIXTURE["old_model"], FIXTURE["target_model"]
SHARED, CHEAP = FIXTURE["shared_backend"], FIXTURE["cheap_backend"]
IDENTITIES = (IdentityConfig(), IdentityConfig("canonical-v2", "forced-failover-fixture"))


def router(identity):
    return Router(PriceRegistry(), BackendRegistry([
        BackendSpec(SHARED, models=(OLD, TARGET)),
        BackendSpec(CHEAP, models=(TARGET,), cost_factor=FIXTURE["cheap_factor"]),
    ]), identity=identity)


def request(identity, sid, pairs, *, cap=None, target_model_only=False, models=None):
    constraints = {"allowed_models": [TARGET] if target_model_only else (models or []),
                   "max_cost_usd": cap}
    if pairs is not None:
        constraints["allowed_pairs"] = [{"model_id": m, "backend_id": b} for m, b in pairs]
    return RoutingRequest.from_payload({
        "messages": [{"role": "system", "content": "s" * FIXTURE["system_chars"]},
                     {"role": "user", "content": FIXTURE["user_text"]}],
        "workload": "chat", "session_id": sid, "expected_gap_s": FIXTURE["gap_s"],
        "expected_turns": FIXTURE["turns"],
        "constraints": constraints,
    }, identity=identity)


def assert_ranked(decision, backends):
    assert [(c.model_id, c.backend_id) for c in decision.candidates] == [
        (TARGET, b) for b in backends]
    for c in decision.candidates:
        assert c.cost_usd == pytest.approx(FIXTURE["target_costs_usd"][c.backend_id], abs=1e-12)


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda x: x.scheme)
@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda x: x["id"])
def test_ordinary_valid_recorded_pin(identity, case):
    r = router(identity)
    first = request(identity, "stable", [(OLD if case["initial_model"] == "old" else TARGET, SHARED)])
    initial = r.decide(first)
    r.note_decision(first, initial)
    r.note_usage(first, Usage(cache_read_tokens=90, cache_write_tokens=10))
    s = r.sessions.peek(first.sticky_key())
    # A valid previous migration lock must not block a forced model move.
    s.switched_at = s.last_seen
    pairs = [(TARGET, b) for b in case["target"]]
    if case.get("old_pair_allowed"):
        pairs.append((OLD, SHARED))
    next_request = request(identity, "stable", pairs, cap=case.get("cap"),
                           target_model_only=case.get("target_model_only", False))
    before = (s.pinned_model, s.pinned_backend, s.turns_seen, s.expires_at)
    learned = (s.ewma_hits, s.ewma_total, s.observed_cache_hit_rate)
    assert learned == pytest.approx((.27, .3, .9))
    d = r.decide(next_request)
    assert_ranked(d, case.get("ranked", case["target"]))
    assert d.reused_session and not d.stranded
    assert (d.model_id, d.backend_id, d.switched) == (TARGET, case["chosen"], case["switched"])
    assert (s.pinned_model, s.pinned_backend, s.turns_seen, s.expires_at) == before
    assert (s.ewma_hits, s.ewma_total, s.observed_cache_hit_rate) == learned
    r.note_decision(next_request, d)
    after = r.sessions.peek(next_request.sticky_key())
    assert (after.pinned_model, after.pinned_backend, after.turns_seen) == (
        TARGET, case["chosen"], before[2] + 1)
    expected = learned if before[:2] == (TARGET, case["chosen"]) else (0, 0, None)
    assert (after.ewma_hits, after.ewma_total, after.observed_cache_hit_rate) == expected


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda x: x.scheme)
def test_eligible_old_model_with_lock_still_uses_viable_stay_pair(identity):
    r = router(identity)
    first = request(identity, "locked", [(OLD, SHARED)])
    r.note_decision(first, r.decide(first))
    s = r.sessions.peek(first.sticky_key())
    s.switched_at = s.last_seen
    r.backends.health(SHARED).ewma_latency_ms = 10_000
    d = r.decide(request(identity, "locked", [(OLD, SHARED), (TARGET, CHEAP), (TARGET, SHARED)]))
    assert (d.candidates[0].model_id, d.candidates[0].backend_id) == (TARGET, CHEAP)
    assert (d.model_id, d.backend_id, d.switched, d.stranded) == (OLD, SHARED, False, False)
    assert any("no-oscillation" in reason for reason in d.reasons)


@pytest.mark.parametrize("scheme", FIXTURE["legacy_outage_sessions"])
def test_legacy_omitted_pairs_forced_health_outage_uses_ranked_target(scheme):
    identity = IdentityConfig() if scheme == "legacy-v1" else IdentityConfig(
        scheme, FIXTURE["legacy_outage_namespace"])
    r = Router(PriceRegistry(), BackendRegistry([
        BackendSpec("old-only", models=(OLD,)),
        BackendSpec(CHEAP, models=(TARGET,), cost_factor=FIXTURE["cheap_factor"]),
        BackendSpec("expensive", models=(TARGET,)),
    ]), identity=identity)
    sid = FIXTURE["legacy_outage_sessions"][scheme]
    first = request(identity, sid, None, models=[OLD])
    r.note_decision(first, r.decide(first))
    s = r.sessions.peek(first.sticky_key())
    assert (s.pinned_model, s.pinned_backend) == (OLD, "old-only")
    s.switched_at = s.last_seen
    r.backends.health("old-only").record_failure("synthetic outage", retry_after_s=60)
    next_request = request(identity, sid, None)
    assert next_request.constraints.allowed_pairs is None
    d = r.decide(next_request)
    assert [(v.model_id, v.backend_id) for v in d.candidates] == [
        (TARGET, CHEAP), (TARGET, "expensive")]
    assert d.candidates[0].cost_usd == pytest.approx(FIXTURE["target_costs_usd"][CHEAP])
    assert d.candidates[1].cost_usd == pytest.approx(FIXTURE["target_costs_usd"][SHARED])
    assert (d.model_id, d.backend_id, d.switched, d.stranded) == (TARGET, CHEAP, True, False)
    r.note_decision(next_request, d)
    assert (s.pinned_model, s.pinned_backend) == (TARGET, CHEAP)


def test_actual_coordinator_final_then_detached_forced_model_plan():
    identity = IDENTITIES[1]
    r = router(identity)
    scope, ref = "trusted-scope", "a" * 64
    now = [100.0]
    c = AffinityOutcomeCoordinator(scope, clock=lambda: now[0])
    template = request(identity, "stable-reference", [(OLD, SHARED)])
    decisions = []

    def issue(rid, pairs):
        def select(ctx):
            req = request(identity, ctx.session_key.removeprefix("sid:"), pairs)
            d = r.engine.decide_detached(req, ctx.session, now=now[0])
            decisions.append((req, d, ctx.session))
            return AffinityPlan(RoutePair(d.model_id, d.backend_id),
                                [RoutePair(v.model_id, v.backend_id) for v in d.candidates],
                                d.workload, d.workload_source, d.workload_confidence,
                                r.engine.estimate_prefix_tokens(req))
        return c.issue(scope, session_ref=ref, request_id=rid,
                       prompt_fingerprint=template.prompt_fingerprint(),
                       invalidators_hash=template.invalidators_fingerprint(), select=select).decision

    old = issue("first", [(OLD, SHARED)])
    c.record(scope, {
        "request_id": "first", "decision_id": old.decision_id, "event_id": "first-event",
        "attempt_id": "first-attempt", "actual": RoutePair(OLD, SHARED).to_payload(),
        "outcome": "succeeded", "usage": {"input_tokens": 1200, "output_tokens": 10,
        "cache_read_tokens": 800, "cache_write_tokens": 0, "cache_miss_tokens": 1200},
    })
    final = c.finalize(scope, {
        "request_id": "first", "decision_id": old.decision_id, "final_event_id": "first-final",
        "outcome": "succeeded", "served_attempt_id": "first-attempt",
    })
    assert final.session_created and final.turn_recorded
    now[0] += 1
    saved = c.snapshot(scope, ref)
    before = replace(saved)
    plan = issue("second", [(TARGET, CHEAP), (TARGET, SHARED)])
    req, d, snapshot = decisions[-1]
    assert_ranked(d, [CHEAP, SHARED])
    assert all(v.affinity == 0 for v in d.candidates)
    assert d.reused_session and d.switched and not d.stranded
    assert (d.model_id, d.backend_id) == (TARGET, CHEAP)
    assert plan.planned == RoutePair(TARGET, CHEAP)
    assert set(plan.authorized_pairs) == {RoutePair(TARGET, CHEAP), RoutePair(TARGET, SHARED)}
    cold = r.engine.decide_detached(req, None, now=now[0])
    assert cold.backend_id == CHEAP and not cold.reused_session
    assert snapshot == saved == before == c.snapshot(scope, ref)
    assert len(r.sessions) == 0
