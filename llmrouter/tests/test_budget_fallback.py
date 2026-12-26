"""The per-turn cheapest-violator promise must survive stateful routing."""
import pytest

from llmrouter import (
    BackendRegistry, BackendSpec, Constraints, Message, PriceRegistry, Router,
    RoutingRequest, WorkloadClass,
)


def request(constraints, *, long_prefix=False):
    return RoutingRequest(
        messages=(Message("system", "A " * (6000 if long_prefix else 1)), Message("user", "hi")),
        workload=WorkloadClass.CHAT, session_id="budget", expected_turns=1,
        constraints=constraints,
    )


def test_impossible_cap_overrides_a_warm_model_with_no_migration_payback():
    router = Router.pure()
    first = request(Constraints(allowed_models=("gpt-frontier-class",)), long_prefix=True)
    router.note_decision(first, router.decide(first))
    second = request(Constraints(max_cost_usd=0.0001), long_prefix=True)
    decision = router.decide(second)
    cheapest = min(decision.candidates, key=lambda c: c.cost_usd)

    assert cheapest.cost_usd > second.constraints.max_cost_usd
    assert (decision.model_id, decision.backend_id) == (cheapest.model_id, cheapest.backend_id)
    assert decision.model_id == "gpt-mini-class"
    assert decision.switched and not decision.stranded
    assert any(f"cheapest ({cheapest.model_id}@{cheapest.backend_id})" in r for r in decision.reasons)
    router.note_decision(second, decision)
    assert router.sessions.peek(first.sticky_key()).pinned_model == cheapest.model_id


@pytest.mark.parametrize("factor,expected", [(2.0, "base"), (1.0, "pinned")])
def test_impossible_cap_selects_the_exact_cheapest_backend_and_keeps_equal_price_pin(factor, expected):
    model = "gpt-mini-class"
    router = Router(PriceRegistry(), BackendRegistry([
        BackendSpec("base", models=(model,)),
        BackendSpec("pinned", models=(model,), cost_factor=factor),
    ]))
    first = request(Constraints(allowed_pairs=frozenset({(model, "pinned")})))
    router.note_decision(first, router.decide(first))
    second = request(Constraints(max_cost_usd=0))
    decision = router.decide(second)

    assert (decision.model_id, decision.backend_id) == (model, expected)
    assert len(decision.candidates) == 2
    assert decision.switched == (expected != "pinned")
    router.note_decision(second, decision)
    session = router.sessions.peek(second.sticky_key())
    assert session.pinned_backend == expected
    assert not session.already_switched  # A backend-only move is not a model migration.
