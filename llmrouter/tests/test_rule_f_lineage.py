"""A known Rule F invalidation retires incompatible measured cache history."""
import json
from pathlib import Path

import pytest

from llmrouter import Router, RoutingRequest
from llmrouter.adapters import Usage
from llmrouter.canonical_identity import IdentityConfig
from llmrouter.fleet_config import parse_fleet

FIXTURE = json.loads((Path(__file__).parent / "fixtures/rule-f-lineage.json").read_text())
IDENTITIES = (IdentityConfig(), IdentityConfig("canonical-v2", "rule-f-fixture"))
HIT, MISS = (Usage(**FIXTURE[name]) for name in ("hit", "miss"))
EXPECTED = FIXTURE["expected"]


def make(identity):
    return Router(*parse_fleet(FIXTURE["fleet"]), identity=identity)


def request(identity, sid="case", *, changed=False, backend="b"):
    return RoutingRequest.from_payload({
        "messages": [{"role": "system", "content": "s" * FIXTURE["system_chars"]},
                     {"role": "user", "content": FIXTURE["user_text"]}],
        "workload": "chat", "session_id": sid, "expected_gap_s": FIXTURE["gap_s"],
        "tools": FIXTURE["new_tools" if changed else "old_tools"],
        "constraints": {"require_tools": True,
                        "allowed_pairs": [{"model_id": "fixture", "backend_id": backend}]},
    }, identity=identity)


def image(router, req):
    s = router.sessions.peek(req.sticky_key())
    return (s.ewma_hits, s.ewma_total, s.observed_cache_hit_rate)


def complete(router, req, decision, usage):
    router.note_decision(req, decision)
    router.note_usage(req, usage)


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda x: x.scheme)
def test_known_rule_f_drift_discards_only_incompatible_measured_cache_history(identity):
    router = make(identity)
    old, new = request(identity), request(identity, changed=True)
    control = request(identity, "control", changed=True)
    assert old.sticky_key() == new.sticky_key()
    assert old.invalidators_fingerprint() != new.invalidators_fingerprint()
    for _ in range(2):
        complete(router, old, router.decide(old), HIT)
    assert router.decide(old).candidates[0].affinity == 1
    assert image(router, old) == pytest.approx((.51, .51, 1))
    s = router.sessions.peek(old.sticky_key())
    before = (s.session_key, s.pinned_model, s.pinned_backend, s.pinned_at,
              s.switched_at, s.expires_at, s.turns_seen, s.stranded_count)
    drift = router.decide(new)
    assert any("Rule F" in reason for reason in drift.reasons)
    assert (drift.model_id, drift.backend_id) == ("fixture", "b")
    assert drift.candidates[0].affinity == 0
    assert drift.candidates[0].cost_usd == pytest.approx(EXPECTED["new_cold_cost_usd"])
    assert image(router, new) == (0, 0, None)
    assert s.invalidators_hash == new.invalidators_fingerprint()
    assert (s.session_key, s.pinned_model, s.pinned_backend, s.pinned_at,
            s.switched_at, s.expires_at, s.turns_seen, s.stranded_count) == before

    # A lookup with no recorded turn or usage must not resurrect the
    # old measured rate; this legacy heuristic still uses the ordinary prior.
    preview = router.decide(new)
    assert not any("Rule F" in reason for reason in preview.reasons)
    assert preview.candidates[0].affinity == EXPECTED["prior"]
    assert preview.candidates[0].cost_usd == pytest.approx(EXPECTED["new_prior_cost_usd"])
    assert image(router, new) == (0, 0, None)
    assert s.turns_seen == before[-2] and s.expires_at == before[-3]

    # The original changed-schema turn and the following turn have two
    # synthetic, known-pair zero-hit completed usage reports. This is ordinary
    # legacy feedback, not an authenticated v2 final receipt.
    complete(router, new, drift, MISS)
    assert image(router, new) == pytest.approx((0, .3, 0))
    next_decision = router.decide(new)
    assert next_decision.candidates[0].affinity == EXPECTED["prior"]
    complete(router, new, next_decision, MISS)
    learned = router.decide(new)
    assert image(router, new) == pytest.approx((0, .51, 0))
    assert learned.candidates[0].affinity == 0
    assert s.turns_seen == 4

    for _ in range(2):
        complete(router, control, router.decide(control), MISS)
    fresh = router.decide(control)
    assert image(router, control) == pytest.approx((0, .51, 0))
    assert learned.candidates[0].cost_usd == fresh.candidates[0].cost_usd
    assert learned.candidates[0].cost_usd == pytest.approx(EXPECTED["new_cold_cost_usd"])


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda x: x.scheme)
def test_rule_f_keeps_unknown_baseline_and_unlearned_prior_contract(identity):
    router = make(identity)
    old = request(identity, "unknown")
    new = request(identity, "unknown", changed=True)
    for _ in range(2):
        complete(router, old, router.decide(old), HIT)
    s = router.sessions.peek(old.sticky_key())
    # Old snapshots without an invalidator hash retain historical adoption
    # semantics; absence cannot prove a known mismatch.
    s.invalidators_hash = None
    adopted = router.decide(new)
    assert not any("Rule F" in reason for reason in adopted.reasons)
    assert s.invalidators_hash == new.invalidators_fingerprint()
    assert adopted.candidates[0].affinity == 1
    assert image(router, new) == pytest.approx((.51, .51, 1))

    old = request(identity, "unlearned")
    new = request(identity, "unlearned", changed=True)
    router.note_decision(old, router.decide(old))
    assert image(router, old) == (0, 0, None)
    drift = router.decide(new)
    assert any("Rule F" in reason for reason in drift.reasons)
    assert drift.candidates[0].affinity == 0
    assert router.decide(new).candidates[0].affinity == EXPECTED["prior"]
    assert image(router, new) == (0, 0, None)


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda x: x.scheme)
def test_rule_f_discards_old_identity_before_strict_pair_change_records(identity):
    router = make(identity)
    old = request(identity)
    new = request(identity, changed=True, backend="c")
    for _ in range(2):
        complete(router, old, router.decide(old), HIT)
    decision = router.decide(new)
    assert any("Rule F" in reason for reason in decision.reasons)
    assert [(c.model_id, c.backend_id, c.affinity, c.switch_cost_usd)
            for c in decision.candidates] == [("fixture", "c", 0, 0)]
    s = router.sessions.peek(old.sticky_key())
    assert s.pinned_backend == "b" and s.turns_seen == 2
    assert image(router, new) == (0, 0, None)
    router.note_decision(new, decision)
    assert s.pinned_backend == "c" and s.turns_seen == 3
    assert image(router, new) == (0, 0, None)
