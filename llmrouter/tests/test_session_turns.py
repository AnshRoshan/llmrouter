"""Logical records, not lookup activity, consume the inclusive horizon."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from llmrouter import (
    BackendRegistry, BackendSpec, CacheSemantics, Constraints, Message,
    PriceCard, PriceRegistry, Router, RoutingRequest, SessionPolicy, SessionStore,
    Usage, WorkloadClass, WorkloadSource,
)
from llmrouter.router import RouterError
from llmrouter.store import restore_snapshot, take_snapshot


def request(allowed=(), session_id="s", turns=9):
    return RoutingRequest(
        (Message("system", "s" * 8000), Message("user", "hi")),
        workload=WorkloadClass.CHAT, session_id=session_id,
        expected_turns=turns, expected_gap_s=5,
        constraints=Constraints(allowed_models=frozenset(allowed)),
    )


def make_router():
    cache = CacheSemantics(read_mult=.1, write_mult_5m=1.25, min_cacheable_tokens=1024)
    prices = PriceRegistry({
        "current": PriceCard("current", 3, 1, cache, quality_prior={"chat": .1}),
        "target": PriceCard("target", 1, 1, cache, quality_prior={"chat": .99}),
    })
    return Router(prices=prices, backends=BackendRegistry([
        BackendSpec("current-api", models=("current",)),
        BackendSpec("target-api", models=("target",)),
    ]))


def test_store_touch_activity_is_distinct_from_record():
    store = SessionStore(idle_ttl_s=10, max_sessions=2)
    s = SessionPolicy("s", WorkloadClass.CHAT, WorkloadSource.EXPLICIT_TAG,
                      1, "current", "current-api", 100)
    store.put(s, now=100)
    assert store.peek("s") is s and s.last_seen == 100
    assert store.get("s", now=102) is s and s.last_seen == 102
    assert store.touch("s", now=103) is s and s.last_seen == 103
    assert s.turns_seen == 0 and s.expires_at == 110
    s.record_turn()
    s.record_usage(30, 10)
    assert s.turns_seen == 1
    assert store.touch("s", now=111) is None


@pytest.mark.parametrize("recorded, expected", [(3, "target"), (4, "current")])
def test_inclusive_migration_horizon_ignores_extra_previews(recorded, expected):
    r = make_router()
    first = request(("current",))
    for i in range(recorded):
        d = r.decide(first)
        # CLI/eval/SDK inspection can repeatedly score this request without
        # advancing the horizon, even on the very first turn.
        for _ in range(4):
            assert r.decide(first).model_id == "current"
        r.note_decision(first, d)
        assert r.sessions.peek(first.sticky_key()).turns_seen == i + 1
    s = r.sessions.peek(first.sticky_key())
    d = r.decide(request())
    assert d.candidates[0].model_id == "target"
    # R*=4.75 follow-up reads. 9 expected turns - 3 prior records = 6
    # inclusive: migrate; minus 4 records = 5: stay. Preview calls count zero.
    assert d.model_id == expected
    assert s.turns_seen == recorded
    assert s.turns_seen_semantics == "recorded"


def test_feedback_and_stateless_prediction_do_not_count_or_touch_turns():
    r = make_router()
    req = request(("current",))
    d = r.decide(req)
    assert r.sessions.peek(req.sticky_key()) is None
    r.note_decision(req, d)
    s = r.sessions.peek(req.sticky_key())
    assert s.turns_seen == 1
    r.note_usage(req, Usage(cache_read_tokens=900, cache_write_tokens=100))
    assert s.turns_seen == 1
    assert s.observed_cache_hit_rate == pytest.approx(.9)
    s.last_seen -= 10
    snapshot = (s.turns_seen, s.last_seen, s.expires_at, s.invalidators_hash,
                s.pinned_model, s.pinned_backend, s.switched_at, s.stranded_count)
    r.engine.decide(request(), session=s, stateless=True)
    assert snapshot == (s.turns_seen, s.last_seen, s.expires_at, s.invalidators_hash,
                        s.pinned_model, s.pinned_backend, s.switched_at, s.stranded_count)
    assert r.stats()["decisions"] == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_v1_snapshot_preserves_count_provenance_across_restart(legacy):
    req = request(("current",))
    r = make_router()
    for _ in range(3):
        r.note_decision(req, r.decide(req))
    snap = json.loads(json.dumps(take_snapshot(r)))
    entry = snap["sessions"][req.sticky_key()]
    expected_marker = "recorded"
    if legacy:
        # Real pre-fix count after three normal records (initial=0, then +2).
        del entry["turns_seen_semantics"]
        entry["turns_seen"] = 4
        expected_marker = "legacy_lookup_baseline"
    r2 = make_router()
    restore_snapshot(r2, snap)
    s = r2.sessions.peek(req.sticky_key())
    old_count = entry["turns_seen"]
    assert (s.turns_seen, s.turns_seen_semantics) == (old_count, expected_marker)
    d = r2.decide(req)
    assert s.turns_seen == old_count
    r2.note_decision(req, d)
    assert s.turns_seen == old_count + 1
    new = take_snapshot(r2)["sessions"][req.sticky_key()]
    assert new["turns_seen"] == old_count + 1
    assert new["turns_seen_semantics"] == expected_marker
    assert new["pinned_model"] == entry["pinned_model"]
    r3 = make_router()
    restore_snapshot(r3, take_snapshot(r2))
    again = r3.sessions.peek(req.sticky_key())
    assert (again.turns_seen, again.turns_seen_semantics) == (old_count + 1, expected_marker)


@pytest.mark.asyncio
async def test_python_completion_and_failed_attempts_count_only_success():
    # Exercise actual SDK execution entry point with a synthetic transport, no
    # credentials, network or paid calls. Re-decisions after a failed provider
    # attempt do not represent additional logical turns.
    class Response:
        status_code = 200

        def json(self):
            return {"model": "claude-sonnet-class",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 1, "output_tokens": 1}}

    class Client:
        calls = 0
        fail = False

        async def post(self, *args, **kwargs):
            self.calls += 1
            if self.fail:
                raise ConnectionError("synthetic outage")
            return Response()

    t = Client()
    r = Router.with_defaults(anthropic_key="fixture", transport=t)
    r.retry = replace(r.retry, max_attempts=1)
    kw = {"session_id": "sdk", "workload": "chat"}
    msgs = [Message("user", "hello")]
    await r.acomplete(msgs, **kw)
    s = r.sessions.peek("sid:sdk")
    assert s.turns_seen == 1
    await r.acomplete(msgs, **kw)
    assert s.turns_seen == 2
    t.fail = True
    with pytest.raises(RouterError):
        await r.acomplete(msgs, **kw)
    assert t.calls == 3 and s.turns_seen == 2
    assert r.stats()["decisions"] == 2
