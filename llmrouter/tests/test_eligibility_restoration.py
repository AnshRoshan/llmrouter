"""Decision contract when a caller removes and restores exact eligible pairs."""

from datetime import datetime, timezone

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
