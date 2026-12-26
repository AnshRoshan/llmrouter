"""Do not price decisions, unattributable or missing-usage execution events."""
from dataclasses import replace

import pytest

from llmrouter.adapters import Usage
from llmrouter.router import Router
from llmrouter.traceview import metrics_text, render_live_html
from llmrouter.types import Message, RoutingRequest


def test_router_decisions_only_and_actual_provider_usage():
    router = Router.pure()
    request = RoutingRequest((Message("user", "hello"),), session_id="known")
    decision = router.decide(request)
    router.note_decision(request, decision)
    assert router.stats()["cost_estimate"]["subtotal_usd"] is None
    assert router.stats()["cost_estimate"]["usage_rows"] == 0

    # Completion without provider counters is not a known zero cost.
    router._learn(decision, Usage(), request)
    estimate = router.stats()["cost_estimate"]
    assert estimate["unpriced_rows"] == 1 and estimate["subtotal_usd"] is None
    # A provider explicitly reporting zero usage is distinct.
    router._learn(decision, Usage(raw={"prompt_tokens": 0, "completion_tokens": 0}), request)
    estimate = router.stats()["cost_estimate"]
    assert estimate["subtotal_usd"] == 0
    assert estimate["priced_rows"] == 1 and not estimate["complete"]
    known = Usage(input_tokens=1_000, output_tokens=20)
    router._learn(decision, known, request)
    estimate = router.stats()["cost_estimate"]
    assert estimate["subtotal_usd"] == pytest.approx(
        router.prices.get(decision.model_id).usage_cost(known))
    assert estimate["priced_rows"] == 2


def test_stale_pair_and_invalid_card_are_not_priced():
    router = Router.pure()
    request = RoutingRequest((Message("user", "hello"),), session_id="known")
    decision = router.decide(request)
    router.note_decision(request, decision)
    usage = Usage(input_tokens=1234, cache_read_tokens=12)
    previous = router.sessions.peek(request.sticky_key())
    prior_hits, prior_total = previous.ewma_hits, previous.ewma_total

    card = router.prices.get(decision.model_id)
    router.prices.register(replace(card, input_per_mtok=float("inf")))
    router.note_usage(request, usage)
    estimate = router.stats()["cost_estimate"]
    assert estimate["usage_rows"] == 1 and estimate["subtotal_usd"] is None

    # A negative input price could otherwise be masked by positive output
    # charges, yielding a positive-looking but invalid subtotal.
    router.prices.register(replace(card, input_per_mtok=-1.0,
                                    output_per_mtok=100.0))
    router.note_usage(request, Usage(input_tokens=1, output_tokens=999))
    assert router.stats()["cost_estimate"]["subtotal_usd"] is None
    router.prices.register(card)
    router.backends.unregister(decision.backend_id)
    prior_hits, prior_total = previous.ewma_hits, previous.ewma_total
    router.note_usage(request, usage)
    assert (previous.ewma_hits, previous.ewma_total) == (prior_hits, prior_total)
    estimate = router.stats()["cost_estimate"]
    assert estimate["unpriced_rows"] == 3 and estimate["subtotal_usd"] is None
    assert router.stats()["estimated_cost_usd"] == 0


def test_legacy_stats_without_coverage_cannot_claim_measured_zero():
    numeric_only = {"estimated_cost_usd": 0}
    html = render_live_html(numeric_only, "test")
    metrics = metrics_text(numeric_only)
    assert "estimated cost subtotal</div><div class='v acc'>unknown" in html
    assert "coverage unavailable" in html
    assert "llmrouter_cost_estimate_available 0" in metrics
    assert "llmrouter_cost_usd_total" not in metrics
