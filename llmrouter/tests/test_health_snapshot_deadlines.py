"""Real SDK snapshot/decision regression: preserve active health gates and canaries."""
from contextlib import contextmanager
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from llmrouter import IdentityConfig, Router, RoutingRequest, restore_snapshot, take_snapshot
from llmrouter.fleet_config import parse_fleet


FIXTURE = json.loads((Path(__file__).parent / "fixtures/health-snapshot-deadlines.json").read_text())
SCHEMES = [IdentityConfig(), IdentityConfig("canonical-v2", "synthetic-health-test")]


@contextmanager
def clock(mono, wall=1_000_000):
    with patch("time.monotonic", return_value=mono), patch("time.time", return_value=wall):
        yield


def router(identity):
    prices, backends = parse_fleet(FIXTURE["fleet"])
    return Router(prices, backends, identity=identity)


def request(identity, sid="a"):
    return RoutingRequest.from_payload({
        "messages": [{"role": "user", "content": "synthetic"}],
        "session_id": "aff2:" + sid * 64, "workload": "chat",
        "constraints": {"allowed_pairs": [
            {"model_id": "synthetic-model", "backend_id": b} for b in ("a", "b")]},
    }, identity=identity)


def decision(r, now):
    req = request(r.identity)
    return (r.engine.decide_detached(req, None, now=now) if r.identity.namespace
            else r.engine.decide(req, now=now, stateless=True))


def history(identity, case):
    source = router(identity)
    h = source.backends.health("a")
    for _ in range(case["failures"]):
        h.record_failure("synthetic", retry_after_s=case["retry"], now=1000.0)
    return source


@pytest.mark.parametrize("identity", SCHEMES)
@pytest.mark.parametrize("case", FIXTURE["cases"], ids=[c["id"] for c in FIXTURE["cases"]])
def test_signed_deadline_restore(identity, case):
    source = history(identity, case)
    h = source.backends.health("a")
    with clock(case["saved"]):
        assert decision(source, case["saved"]).backend_id == case["route"]
        h.in_flight = 12
        h.half_open_probes = 1
        snapshot = take_snapshot(source)
    row = snapshot["backend_health"]["a"]
    assert row["open_until_age"] == case["open_age"]
    assert row["rate_limited_until_age"] == case["rate_age"]
    assert ("open_until_set" in row) is case["marker"]
    if case["marker"]:
        assert row["open_until_set"] is True
    target = router(identity)
    with clock(case["restored"], 1_007_200):  # wall downtime is intentionally not rebased
        restore_snapshot(target, snapshot)
        restored = target.backends.health("a")
        assert restored.open_until == case["open"]
        assert restored.rate_limited_until == case["rate"]
        assert restored.in_flight == restored.half_open_probes == 0
        assert restored.is_half_open(case["restored"]) is case["half_open"]
        assert decision(target, case["restored"]).backend_id == case["route"]
        if case["half_open"]:
            restored.half_open_probes = 1
            assert decision(target, case["restored"]).backend_id == "b"
            restored.half_open_probes = 0
            restored.record_success(5, now=case["restored"])
            assert not restored.is_half_open(case["restored"])
        if case["open_age"] < 0:
            assert restored.is_half_open(case["open"])
            assert not restored.is_available(case["open"] - 0.25)
        if case["rate_age"] < 0:
            assert not restored.is_available(case["rate"] - 0.25)
            assert restored.is_available(case["rate"])


@pytest.mark.parametrize("identity", SCHEMES)
def test_legacy_zero_without_marker_still_closed(identity):
    row = next(c for c in FIXTURE["cases"] if c["id"] == "exact-deadline")
    with clock(row["saved"]):
        snap = take_snapshot(history(identity, row))
    del snap["backend_health"]["a"]["open_until_set"]
    r = router(identity)
    with clock(0):
        restore_snapshot(r, snap)
        h = r.backends.health("a")
        assert h.open_until == 0 and h.is_available(0) and not h.is_half_open(0)


def populated(identity, sid, tick):
    r = router(identity)
    with clock(tick):
        req = request(identity, sid)
        r.note_decision(req, r.decide(req))
        r.backends.health("b").record_success(5, now=tick)
    return r


BAD = FIXTURE["malformed_fields"] + [
    {"open_until_age": float("nan")}, {"rate_limited_until_age": float("-inf")},
    {"open_until_age": -(10**400)}, {"rate_limited_until_age": -5e-324},
    {"open_until_set": True, "open_until_age": 0, "rate_limited_until_age": 0},
]


@pytest.mark.parametrize("identity", SCHEMES)
@pytest.mark.parametrize("bad", BAD)
def test_bad_deadline_rejected_before_any_restore(identity, bad):
    source, target = populated(identity, "a", 1000), populated(identity, "b", 20)
    with clock(1000):
        snap = take_snapshot(source)
    snap["backend_health"]["b"].update(bad)  # after a valid backend row
    due_marker = bad.get("open_until_set") is True and bad.get("open_until_age") == 0
    with clock(20):
        before = take_snapshot(target)
    with clock(0 if due_marker else 20):
        with pytest.raises(ValueError, match="deadline|due circuit"):
            restore_snapshot(target, snap)
    with clock(20):
        assert take_snapshot(target) == before


@pytest.mark.parametrize("identity", SCHEMES)
def test_elapsed_circuit_at_zero_and_deadline_overflow_rejected(identity):
    row = next(c for c in FIXTURE["cases"] if c["id"] == "half-open-younger-clock")
    with clock(row["saved"]):
        snap = take_snapshot(history(identity, row))
    target = populated(identity, "b", 20)
    with clock(20):
        before = take_snapshot(target)
    with clock(0), pytest.raises(ValueError, match="due circuit"):
        restore_snapshot(target, snap)
    snap["backend_health"]["a"]["open_until_age"] = -1.7976931348623157e308
    with clock(1e305), pytest.raises(ValueError, match="unrepresentable health deadline"):
        restore_snapshot(target, snap)
    with clock(float("nan")), pytest.raises(ValueError, match="invalid health restore clock"):
        restore_snapshot(target, snap)
    with clock(20):
        assert take_snapshot(target) == before


@pytest.mark.parametrize("identity", SCHEMES)
def test_legacy_missing_and_null_deadlines_are_zero(identity):
    with clock(10):
        snap = take_snapshot(router(identity))
    snap["backend_health"]["a"].pop("open_until_age")
    snap["backend_health"]["a"]["rate_limited_until_age"] = None
    with clock(0):
        r = router(identity)
        restore_snapshot(r, snap)
        h = r.backends.health("a")
        assert h.open_until == h.rate_limited_until == 0
