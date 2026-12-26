"""Strict exact pair allowlists: omitted-vs-empty, stickiness and execution."""
from __future__ import annotations

import pytest

from llmrouter import (
    BackendRegistry, BackendSpec, Constraints, Message, PriceRegistry,
    Router, RouterError, RoutingRequest, WorkloadClass,
)
from llmrouter.adapters import Usage
from llmrouter.router import RetryPolicy

MODEL = "gpt-mini-class"
OTHER = "claude-haiku-class"


def make_router(transport=None):
    return Router(
        PriceRegistry(),
        BackendRegistry([
            BackendSpec("a", models=(MODEL,), base_url="https://a.invalid", cost_factor=.1),
            BackendSpec("b", models=(MODEL,), base_url="https://b.invalid"),
            BackendSpec("c", models=(OTHER,), base_url="https://c.invalid"),
        ]),
        retry=RetryPolicy(max_attempts=3, base_backoff_s=0, max_backoff_s=0),
        transport=transport,
    )


def req(pairs=None, *, models=frozenset(), session_id="s"):
    return RoutingRequest(
        (Message("user", "synthetic example " * 500),),
        workload=WorkloadClass.CHAT,
        session_id=session_id,
        constraints=Constraints(allowed_pairs=pairs, allowed_models=models),
    )


def pairs(*items):
    return frozenset(items)


def test_wire_omitted_vs_empty_and_roundtrip():
    legacy = req()
    assert "allowed_pairs" not in legacy.to_payload()["constraints"]
    explicit = req(pairs())
    assert explicit.to_payload()["constraints"]["allowed_pairs"] == []
    assert RoutingRequest.from_payload(explicit.to_payload()).constraints.allowed_pairs == pairs()
    selected = req(pairs((MODEL, "b")))
    assert RoutingRequest.from_payload(selected.to_payload()).constraints.allowed_pairs == pairs((MODEL, "b"))
    for bad in (None, "bad", [{}], [{"model_id": MODEL, "backend_id": 1}],
                [{"model_id": MODEL, "backend_id": "b", "surprise": True}]):
        payload = legacy.to_payload()
        payload["constraints"]["allowed_pairs"] = bad
        with pytest.raises(ValueError, match="allowed_pairs"):
            RoutingRequest.from_payload(payload)


def test_exact_candidates_and_same_model_revocation_repins_without_stale_feedback():
    router = make_router()
    first = req(pairs((MODEL, "a")))
    d = router.decide(first)
    assert {(c.model_id, c.backend_id) for c in d.candidates} == {(MODEL, "a")}
    router.note_decision(first, d)
    router.note_usage(first, Usage(cache_read_tokens=90, cache_write_tokens=10))
    assert router.sessions.peek("sid:s").observed_cache_hit_rate == pytest.approx(.9)

    # Same model, but the old backend loses entitlement. Never hand it back
    # through sticky rendezvous, candidate output, or cache feedback transfer.
    second = req(pairs((MODEL, "b")))
    d2 = router.decide(second)
    assert (d2.model_id, d2.backend_id) == (MODEL, "b")
    assert {(c.model_id, c.backend_id) for c in d2.candidates} == {(MODEL, "b")}
    assert d2.reused_session
    router.note_decision(second, d2)
    session = router.sessions.peek("sid:s")
    assert session.pinned_backend == "b"
    assert session.observed_cache_hit_rate is None
    assert session.ewma_total == 0

    both = req(pairs((MODEL, "a"), (MODEL, "b")))
    assert router.decide(both).backend_id == "b"


def test_revoked_model_forces_safe_switch_and_other_constraints_intersect():
    router = make_router()
    first = req(pairs((MODEL, "a")))
    router.note_decision(first, router.decide(first))
    router.sessions.peek("sid:s").switched_at = 1  # no-oscillation lock
    d = router.decide(req(pairs((OTHER, "c"))))
    assert (d.model_id, d.backend_id, d.switched) == (OTHER, "c", True)
    with pytest.raises(RuntimeError, match="filtered out"):
        router.decide(req(pairs((OTHER, "c")), models=frozenset({MODEL})))
    with pytest.raises(RuntimeError, match="explicitly empty"):
        router.decide(req(pairs()))
    for bad in ((MODEL, "missing"), (OTHER, "a"), ("missing", "a")):
        with pytest.raises(ValueError, match="unknown model/backend pair"):
            router.decide(req(pairs((MODEL, "a"), bad)))


class Response:
    def __init__(self, status, model):
        self.status_code = status
        self.model = model

    def json(self):
        return {"model": self.model, "choices": [{"message": {"content": "mock"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2}}


class Transport:
    def __init__(self):
        self.calls = []

    async def post(self, url, *, headers, json, timeout):
        self.calls.append((url, json["model"]))
        return Response(503 if "a.invalid" in url else 200, json["model"])


@pytest.mark.asyncio
async def test_retry_does_not_escape_allowed_pair_or_model():
    transport = Transport()
    router = make_router(transport)
    with pytest.raises(RouterError):
        await router.acomplete([Message("user", "hi")], workload="chat",
                               constraints=Constraints(allowed_pairs=pairs((MODEL, "a"))))
    assert transport.calls and all("a.invalid" in url and model == MODEL
                                   for url, model in transport.calls)


@pytest.mark.asyncio
async def test_retry_cross_model_uses_only_authorized_remainder():
    transport = Transport()
    router = make_router(transport)
    first = req(pairs((MODEL, "a")))
    router.note_decision(first, router.decide(first))
    result = await router.acomplete(
        first.messages, workload="chat", session_id="s",
        constraints=Constraints(allowed_pairs=pairs((MODEL, "a"), (OTHER, "c"))),
    )
    assert result.backend_id == "c"
    assert result.model == OTHER
    assert all("b.invalid" not in url for url, _ in transport.calls)
    assert router.sessions.peek("sid:s").pinned_backend == "c"
