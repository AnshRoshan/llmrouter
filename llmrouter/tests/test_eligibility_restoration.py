"""Decision contract when a caller removes and restores exact eligible pairs."""

from datetime import datetime, timezone
from pathlib import Path

from llmrouter.fleet_config import load_fleet

from llmrouter import (
    BackendRegistry, BackendSpec, Constraints, Message, PriceCard,
    PriceRegistry, Router, RoutingRequest, WorkloadClass,
)


A = ("fixture-model-a", "fixture-backend-a")
B = ("fixture-model-b", "fixture-backend-b")
BOTH = frozenset((A, B))
ONLY_B = frozenset((B,))
ELIGIBILITY = (BOTH, BOTH, BOTH, ONLY_B, BOTH)


def _router():
    # Invented tariffs (USD per million tokens), equal quality priors and
    # latency; a short prompt below either card's default cache minimum.
    # These inputs make A preferable when it is eligible and unpinned.
    cards = {
        model: PriceCard(
            model, price, price,
            quality_prior={"chat": .8}, p50_latency_ms=100,
        )
        for (model, _), price in ((A, 0.), (B, 4.))
    }
    return Router(
        PriceRegistry(cards),
        BackendRegistry([
            BackendSpec(backend, models=(model,), base_url="https://fixture.invalid")
            for model, backend in (A, B)
        ]),
    )


def _decisions(eligibility, *, record_predictions=False):
    router = _router()
    decisions = []
    for turn, allowed in enumerate(eligibility, 1):
        request = RoutingRequest(
            (Message("user", "test"),),
            workload=WorkloadClass.CHAT,
            session_id="fixture-session",
            expected_turns=5,
            constraints=Constraints(allowed_pairs=allowed),
        )
        decision = router.decide(
            request, at_utc=datetime(2026, 1, 1, 0, turn, tzinfo=timezone.utc),
        )
        assert {(c.model_id, c.backend_id) for c in decision.candidates} == allowed
        assert (decision.model_id, decision.backend_id) in allowed
        if record_predictions:
            # Legacy prediction pins count turns; this is not usage feedback
            # or proof that the recommended model actually served a request.
            router.note_decision(request, decision)
        else:
            assert router.sessions.peek(request.sticky_key()) is None
        decisions.append(decision)
    return decisions


def _routes(decisions):
    return [(d.model_id, d.backend_id) for d in decisions]


def test_unrecorded_decisions_follow_updated_exact_eligibility():
    decisions = _decisions(ELIGIBILITY)

    assert _routes(decisions) == [A, A, A, B, A]
    assert not any(d.reused_session or d.switched for d in decisions)


def test_legacy_prediction_pins_keep_model_after_exact_eligibility_is_restored():
    decisions = _decisions(ELIGIBILITY, record_predictions=True)

    assert _routes(decisions) == [A, A, A, B, B]
    assert [d.reused_session for d in decisions] == [False, True, True, True, True]
    assert [d.switched for d in decisions] == [False, False, False, True, False]
    assert any("forced failover" in reason for reason in decisions[3].reasons)
    assert any("no-oscillation lock" in reason for reason in decisions[4].reasons)


def test_unrecorded_decisions_without_eligibility_update_do_not_change_route():
    # Same synthetic requests, no eligibility change and no feedback.
    # The caller has supplied no reason to remove A or try a different pair.
    decisions = _decisions((BOTH,) * 5)

    assert _routes(decisions) == [A] * 5


# The same-model arm uses the existing LiteLLM loopback fixture's invented
# fleet and stable prefix; the cross-model arm uses the cold price control
# above. Status/served outcomes below belong to the synthetic schedule, not
# HTTP attempts or provider results.
def _quota_episode(*, same_model, restore_on, record_predictions, force_a=False):
    if same_model:
        prices, backends = load_fleet(
            Path(__file__).resolve().parents[2]
            / "integrations/litellm/tests/fixtures/local-fleet.json"
        )
        router = Router(prices, backends)
        a = ("fixture-chat", "local-primary")
        b = ("fixture-chat", "local-alternate")
        history = [Message("system", "synthetic stable system prefix " * 400)]
    else:
        router = _router()
        a, b = A, B
        history = []
    both = frozenset((a, b))
    only_b = frozenset((b,))
    labels = {a: "A", b: "B"}
    simulated_successful_picks = []
    attempts = []
    counts = 0

    def make_request(allowed):
        return RoutingRequest(
            tuple(history),
            workload=WorkloadClass.CHAT,
            session_id="fixture-quota-session",
            expected_turns=8,
            expected_gap_s=5,
            constraints=Constraints(allowed_pairs=allowed),
        )

    def select(turn, allowed, *, rejected=False):
        nonlocal counts
        request = make_request(allowed)
        d = router.decide(request, at_utc=datetime(2026, 1, 1, 0, turn, tzinfo=timezone.utc))
        pair = (d.model_id, d.backend_id)
        assert {(c.model_id, c.backend_id) for c in d.candidates} == allowed
        assert pair in allowed
        if rejected:
            assert pair == a
        if record_predictions:
            router.note_decision(request, d)
            counts += 1
            session = router.sessions.peek(request.sticky_key())
            assert session.turns_seen == counts
            assert (session.pinned_model, session.pinned_backend) == pair
        else:
            assert router.sessions.peek(request.sticky_key()) is None
        attempts.append((turn, labels[pair], rejected, d))
        if not rejected:
            simulated_successful_picks.append(labels[pair])
            history.append(Message("assistant", "fixture reply " + labels[pair]))
        return d

    for turn in range(1, 7):
        history.append(Message("user", f"synthetic quota turn {turn}"))
        if turn == 3:
            # The v1 sidecar records recommendations including the synthetic
            # rejected one, then the host separately authorizes B-only retry.
            assert select(turn, both, rejected=True).switched is False
            fallback = select(turn, only_b)
            assert fallback.switched == (record_predictions and not same_model)
            denied = make_request(frozenset())
            previous = router.sessions.peek(denied.sticky_key())
            snapshot = vars(previous).copy() if previous else None
            previous_count = router.stats()["decisions"]
            try:
                router.decide(denied)
            except RuntimeError as exc:
                assert "allowed_pairs explicitly empty" in str(exc)
            else:
                raise AssertionError("empty host grant unexpectedly returned a route")
            assert router.sessions.peek(denied.sticky_key()) is previous
            assert (vars(previous) if previous else None) == snapshot
            assert router.stats()["decisions"] == previous_count
        else:
            # restore_on=None deliberately never grants A after quota failure.
            eligible = (only_b if turn >= 4 and
                        (restore_on is None or turn < restore_on) else both)
            if force_a and turn == restore_on:
                eligible = frozenset((a,))
            d = select(turn, eligible)
            if force_a and turn == restore_on:
                assert d.switched == (record_predictions and not same_model)
            if (record_predictions and not same_model and not force_a
                    and restore_on is not None and turn >= restore_on):
                assert any("no-oscillation lock" in reason for reason in d.reasons)

    assert len(attempts) == 7
    assert [(turn, name) for turn, name, rejected, _ in attempts if rejected] == [(3, "A")]
    assert router.stats()["decisions"] == (7 if record_predictions else 0)
    return "".join(simulated_successful_picks)


def test_quota_reset_timing_retains_v1_model_and_backend_prediction_pins():
    for same_model in (False, True):
        for restore_on, restored_pick_path in (
            (4, "AABAAA"), (5, "AABBAA"), (6, "AABBBA"), (None, "AABBBB"),
        ):
            assert _quota_episode(
                same_model=same_model, restore_on=restore_on, record_predictions=True
            ) == "AABBBB"
            assert _quota_episode(
                same_model=same_model, restore_on=restore_on, record_predictions=False
            ) == restored_pick_path


def test_explicit_a_only_grant_forces_reentry_and_then_retains_a():
    for same_model in (False, True):
        for restore_on, expected in ((4, "AABAAA"), (5, "AABBAA"), (6, "AABBBA")):
            assert _quota_episode(
                same_model=same_model, restore_on=restore_on,
                record_predictions=True, force_a=True,
            ) == expected
