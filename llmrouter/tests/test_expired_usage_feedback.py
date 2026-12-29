"""Legacy feedback cannot turn an expired prior pin into a new warm session."""
from dataclasses import asdict
from unittest.mock import patch

import pytest

from llmrouter import IdentityConfig, Router, RoutingRequest, Usage


SCHEMES = [IdentityConfig(), IdentityConfig("canonical-v2", "synthetic-expiry-test")]
FEEDBACK = Usage(input_tokens=100, output_tokens=5, cache_read_tokens=900, cache_write_tokens=100)


def request(identity):
    return RoutingRequest.from_payload({
        "messages": [{"role": "system", "content": "s" * 8000},
                     {"role": "user", "content": "synthetic"}],
        "workload": "chat", "session_id": "synthetic-expiry",
        "constraints": {"allowed_models": ["gpt-mini-class"]},
    }, identity=identity)


def seeded(identity):
    r, req = Router.pure(identity=identity), request(identity)
    with patch("time.monotonic", return_value=1000.0):
        for _ in range(2):
            r.note_decision(req, r.decide(req))
            r.note_usage(req, Usage(cache_read_tokens=20, cache_write_tokens=80))
    old = r.sessions.peek(req.sticky_key())
    assert old.turns_seen == 2 and old.expires_at == 4600
    assert old.observed_cache_hit_rate == pytest.approx(.2)
    return r, req, old


@pytest.mark.parametrize("identity", SCHEMES)
@pytest.mark.parametrize("now,zero,live", [
    (4599.75, False, True), (4600, False, True), (4600.25, False, False),
    (8000, True, True),
], ids=["before", "exact-legacy-deadline", "expired", "old-zero-sentinel"])
def test_feedback_at_expiry_boundary(identity, now, zero, live):
    r, req, old = seeded(identity)
    if zero:
        old.expires_at = 0
    before = asdict(old)
    costs = r.stats()["cost_estimate"]
    with patch("time.monotonic", return_value=now):
        r.note_usage(req, FEEDBACK)
        observed = r.stats()["cost_estimate"]
        assert observed["usage_rows"] == costs["usage_rows"] + 1
        assert observed["priced_rows"] == costs["priced_rows"] + int(live)
        assert observed["unpriced_rows"] == costs["unpriced_rows"] + int(not live)
        if live:
            assert old.turns_seen == 2
            assert old.expires_at == now + 3600
            assert old.ewma_total > before["ewma_total"]
        else:
            assert asdict(old) == before  # non-touch refusal, no hidden renewal
        d = r.decide(req)
        assert d.reused_session is live
        r.note_decision(req, d)
        current = r.sessions.peek(req.sticky_key())
        if live:
            assert current is old and current.turns_seen == 3
        else:
            assert current is not old and current.turns_seen == 1
            assert current.ewma_hits == current.ewma_total == 0
            assert current.observed_cache_hit_rate is None
            assert asdict(old) == before


@pytest.mark.parametrize("identity", SCHEMES)
def test_missing_and_nonfinite_feedback_clock_unpriced_without_touch(identity):
    r, req = Router.pure(identity=identity), request(identity)
    with patch("time.monotonic", return_value=1000.0):
        r.note_usage(req, FEEDBACK)
    assert r.sessions.peek(req.sticky_key()) is None
    assert r.stats()["cost_estimate"]["unpriced_rows"] == 1

    r, req, old = seeded(identity)
    before = asdict(old)
    costs = r.stats()["cost_estimate"]
    # Only the standalone feedback acceptance is exercised with an invalid
    # clock; do not imply the legacy decision engine supports broken clocks.
    with patch("time.monotonic", return_value=float("nan")):
        r.note_usage(req, FEEDBACK)
    assert asdict(old) == before
    observed = r.stats()["cost_estimate"]
    assert observed["unpriced_rows"] == costs["unpriced_rows"] + 1
    assert observed["priced_rows"] == costs["priced_rows"]


@pytest.mark.parametrize("identity", SCHEMES)
def test_invalid_direct_expiry_is_unpriced_without_feedback_mutation(identity):
    r, req, old = seeded(identity)
    # Direct callers can hand over an invalid numeric deadline. This is a
    # feedback-only guard, not a claim about every malformed state lookup.
    old.expires_at = 10**1000
    before = asdict(old)
    costs = r.stats()["cost_estimate"]
    with patch("time.monotonic", return_value=1001.0):
        r.note_usage(req, FEEDBACK)
    assert asdict(old) == before
    assert r.stats()["cost_estimate"]["unpriced_rows"] == costs["unpriced_rows"] + 1
