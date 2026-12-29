"""Explicit host denial must not reorder an unrelated session's LRU eviction."""
from dataclasses import replace
import json
from pathlib import Path
from threading import Lock
from types import SimpleNamespace, MethodType
from unittest.mock import patch

import pytest

from llmrouter import (BackendRegistry, BackendSpec, PriceCard, PriceRegistry,
                       Router, RoutingRequest)
from llmrouter.adapters import Usage
from llmrouter.canonical_identity import IdentityConfig
from llmrouter.cli import evaluate_cases, load_cases
from llmrouter.serve import _Handler

FIXTURE = json.loads((Path(__file__).parent / "fixtures/eligibility-empty-lru-v1.json").read_text())
MODEL, BACKENDS = FIXTURE["model_id"], FIXTURE["backends"]
STEPS = FIXTURE["steps"]
IDENTITIES = (IdentityConfig(), IdentityConfig("canonical-v2", "quota-host-lru"))
EMPTY = STEPS[2]


def router(identity):
    r = Router(PriceRegistry({MODEL: PriceCard(MODEL, 1, 1, p50_latency_ms=100,
                                               quality_prior={"chat": .8})}),
               BackendRegistry([BackendSpec(backend, models=(MODEL,), cost_factor=factor)
                                for backend, factor in ((BACKENDS["A"], .1), (BACKENDS["B"], 1))]),
               identity=identity)
    # This is a bounded operator-owned fixture, not a global policy default.
    r.sessions.max_sessions = FIXTURE["max_sessions"]
    return r


def payload(step):
    return {"messages": [{"role": "system", "content": "s" * FIXTURE["prefix_chars"]},
                         {"role": "user", "content": "synthetic eligibility"}],
            "workload": "chat", "session_id": step["session_id"],
            "constraints": {"allowed_pairs": [{"model_id": MODEL, "backend_id": BACKENDS[key]}
                                              for key in step["allowed"]]}}


def request(r, step):
    return RoutingRequest.from_payload(payload(step), identity=r.identity)


def check_decision(d, step):
    assert (d.model_id, d.backend_id) == (MODEL, BACKENDS[step["expected"]])
    assert {(c.model_id, c.backend_id) for c in d.candidates} == {
        (MODEL, BACKENDS[key]) for key in step["allowed"]}


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda i: i.scheme)
@pytest.mark.parametrize("denied", (False, True), ids=("omit-denial", "explicit-denial"))
def test_denied_turn_does_not_change_capacity_eviction_or_restored_route(identity, denied):
    r = router(identity)
    now = [100.]
    first = request(r, STEPS[0]).sticky_key()
    second = request(r, STEPS[1]).sticky_key()
    third = request(r, STEPS[3]).sticky_key()
    with patch("llmrouter.affinity.time.monotonic", lambda: now[0]):
        for step in STEPS:
            now[0] = step["now"]
            q = request(r, step)
            if step is EMPTY:
                old = r.sessions.peek(first)
                before = replace(old)
                if denied:
                    with pytest.raises(RuntimeError, match="allowed_pairs explicitly empty; no eligible routes"):
                        r.decide(q)
                    assert r.sessions.peek(first) is old
                    assert old == before
                assert before.last_seen == STEPS[0]["now"]
                continue
            if step is STEPS[-1]:
                # The first session, not the unrelated second, is the LRU.
                assert r.sessions.peek(first) is None
                assert r.sessions.peek(second) is not None
                assert r.sessions.peek(third) is not None
                d = r.decide(q)
                check_decision(d, step)
                assert not d.reused_session and not d.switched
                continue
            d = r.decide(q)
            check_decision(d, step)
            r.note_decision(q, d)
    assert r.stats()["decisions"] == 3  # no denied or unrecorded turn
    assert r.stats()["cost_estimate"]["usage_rows"] == 0


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda i: i.scheme)
def test_empty_grant_first_and_expired_requests_do_not_even_lookup(identity):
    r = router(identity)
    now = [100.]
    empty = request(r, EMPTY)
    first = request(r, STEPS[0])
    with patch("llmrouter.affinity.time.monotonic", lambda: now[0]):
        with patch.object(r.sessions, "touch", side_effect=AssertionError("denied lookup")):
            with pytest.raises(RuntimeError, match="explicitly empty"):
                r.decide(empty)
        assert r.sessions.peek(first.sticky_key()) is None
        assert r.last_decision is None
        r.note_decision(first, r.decide(first))
        old = r.sessions.peek(first.sticky_key())
        before = replace(old)
        # Equality remains live until a later tick on a valid lookup. Even
        # after expiry, denial does not sweep the stale row prematurely.
        for tick in (old.expires_at, old.expires_at + 1):
            now[0] = tick
            with patch.object(r.sessions, "touch", side_effect=AssertionError("denied lookup")):
                with pytest.raises(RuntimeError, match="explicitly empty"):
                    r.decide(empty)
            assert r.sessions.peek(first.sticky_key()) is old and old == before
        now[0] += 1
        d = r.decide(request(r, STEPS[-1]))
        check_decision(d, STEPS[-1])
        assert not d.reused_session
        assert r.sessions.peek(first.sticky_key()) is None
        assert r.stats()["decisions"] == 1
        # Identity validation still precedes valid empty-grant refusal.
        other = IDENTITIES[1] if identity == IDENTITIES[0] else IDENTITIES[0]
        with pytest.raises(ValueError, match="identity"):
            r.decide(RoutingRequest.from_payload(payload(EMPTY), identity=other))
        # Direct engine stateless denial retains its existing preflight.
        with pytest.raises(RuntimeError, match="explicitly empty"):
            r.engine.decide(empty, now=now[0], stateless=True)


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda i: i.scheme)
def test_legacy_handler_feedback_precedes_empty_decision_and_stays_unpriced(identity):
    r = router(identity)
    now = [100.]
    first, empty = request(r, STEPS[0]), request(r, EMPTY)
    with patch("llmrouter.affinity.time.monotonic", lambda: now[0]):
        d = r.decide(first)
        r.note_decision(first, d)
        r.note_usage(first, Usage(cache_read_tokens=90, cache_write_tokens=10))
        old = r.sessions.peek(first.sticky_key())
        before = replace(old)
        prior = r.stats()["cost_estimate"]
        now[0] += 2
        # Call the actual legacy handler application method, without HTTP,
        # sockets or credentials. Feedback is for the prior pinned turn.
        handler = SimpleNamespace(server=SimpleNamespace(router=r))
        with pytest.raises(RuntimeError, match="explicitly empty"):
            _Handler._apply(handler, empty, Usage(input_tokens=123, output_tokens=7), None)
        after = r.stats()["cost_estimate"]
        assert after["usage_rows"] == prior["usage_rows"] + 1
        assert after["unpriced_rows"] == prior["unpriced_rows"] + 1
        assert after["priced_rows"] == prior["priced_rows"]
        assert after["subtotal_usd"] == prior["subtotal_usd"]
        assert r.sessions.peek(first.sticky_key()) is old and old == before
        assert r.last_decision is d and r.stats()["decisions"] == 1


def test_actual_evaluator_counts_denied_row_and_checks_restoration(tmp_path):
    rows = []
    for step in STEPS:
        row = payload(step)
        row["expected_candidate_pairs"] = row["constraints"]["allowed_pairs"]
        if step["expected"] is not None:
            row.update(expected_model=MODEL, expected_backend=BACKENDS[step["expected"]])
        rows.append(row)
    path = tmp_path / "eligibility.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    # Evaluate the actual CLI function using the configured bounded store,
    # without modifying the CLI's normal gate on any unroutable case.
    report = evaluate_cases(router(IDENTITIES[0]), load_cases(str(path)), measure_latency=False)
    assert (report["cases"], report["routed"], report["unroutable"]) == (5, 4, [3])
    assert report["misroutes"] == report["pair_violations"] == []


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda i: i.scheme)
def test_legacy_batch_preflight_and_completed_prefix_preserve_denied_lru(identity):
    r = router(identity)
    now = [100.]
    sent = []
    handler = SimpleNamespace(server=SimpleNamespace(router=r, lock=Lock()),
                              _send=lambda status, body, **_: sent.append((status, body)))
    handler._apply = MethodType(_Handler._apply, handler)
    with patch("llmrouter.affinity.time.monotonic", lambda: now[0]):
        first, second, third = (request(r, STEPS[i]) for i in (0, 1, 3))
        r.note_decision(first, r.decide(first))
        now[0] += 1
        r.note_decision(second, r.decide(second))
        first_key, second_key = first.sticky_key(), second.sticky_key()
        old_first, old_second = r.sessions.peek(first_key), r.sessions.peek(second_key)
        first_before, second_before = replace(old_first), replace(old_second)
        now[0] += 1
        prefix = payload(STEPS[1])
        invalid = {**payload(EMPTY), "observed_usage": {"input_tokens": -1}}
        _Handler._decide_batch(handler, {"requests": [prefix, invalid]})
        assert sent[-1][0] == 400
        assert r.sessions.peek(first_key) is old_first and old_first == first_before
        assert r.sessions.peek(second_key) is old_second and old_second == second_before
        assert r.stats()["decisions"] == 2
        assert r.stats()["cost_estimate"]["usage_rows"] == 0
        denied = {**payload(EMPTY), "observed_usage": {"input_tokens": 123, "output_tokens": 7}}
        _Handler._decide_batch(handler, {"requests": [prefix, denied, payload(STEPS[3])]})
        assert sent[-1][0] == 422
        # Earlier successful row remains recorded; no rollback claim or
        # implicit attempt on the later row. Valid feedback on the denied row
        # is still evaluated once and explicitly unpriced before refusal.
        assert r.sessions.peek(first_key) is old_first and old_first == first_before
        assert r.sessions.peek(second_key).turns_seen == second_before.turns_seen + 1
        assert r.sessions.peek(third.sticky_key()) is None
        assert r.last_decision.session_key == second_key
        stats = r.stats()
        assert stats["decisions"] == 3
        assert stats["cost_estimate"]["usage_rows"] == 1
        assert stats["cost_estimate"]["unpriced_rows"] == 1
        assert stats["cost_estimate"]["priced_rows"] == 0
        assert stats["cost_estimate"]["subtotal_usd"] is None
