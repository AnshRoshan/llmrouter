"""Real SDK snapshot/decision regression: preserve active health gates and canaries."""
from contextlib import contextmanager
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from llmrouter import (BackendRegistry, BackendSpec, IdentityConfig, Router, RoutingRequest,
                       restore_snapshot, take_snapshot)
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


# The programmatic SDK accepts exact symbolic IDs that the stricter fleet-file
# parser does not. In particular JavaScript object property names must not
# silently lose a recorded health gate during JSON serialization.
PROGRAMMATIC_CASES = [c for c in FIXTURE["cases"] if c["id"] in
                      ("closed-zero", "open", "rate-limited", "both-active", "exact-deadline")]


@pytest.mark.parametrize("identity", SCHEMES)
@pytest.mark.parametrize("backend_id", ("a", "__proto__", "constructor"))
@pytest.mark.parametrize("case", PROGRAMMATIC_CASES, ids=[c["id"] for c in PROGRAMMATIC_CASES])
def test_programmatic_backend_id_snapshot_is_an_own_health_row(identity, backend_id, case):
    def make_router():
        prices, _ = parse_fleet(FIXTURE["fleet"])
        return Router(prices, BackendRegistry([
            BackendSpec(backend_id, models=("synthetic-model",), priority=0, cost_factor=1),
            BackendSpec("b", models=("synthetic-model",), priority=1, cost_factor=10),
        ]), identity=identity)

    req = RoutingRequest.from_payload({
        "messages": [{"role": "user", "content": "synthetic"}], "workload": "chat",
        "session_id": "aff2:" + "a" * 64,
        "constraints": {"allowed_pairs": [
            {"model_id": "synthetic-model", "backend_id": bid} for bid in (backend_id, "b")]},
    }, identity=identity)

    def selected(r, now):
        plan = (r.engine.decide_detached(req, None, now=now) if identity.namespace
                else r.engine.decide(req, now=now, stateless=True))
        return plan.backend_id

    expected = backend_id if case["route"] == "a" else "b"
    source = make_router()
    health = source.backends.health(backend_id)
    for _ in range(case["failures"]):
        health.record_failure("synthetic", retry_after_s=case["retry"], now=1000.0)
    with clock(case["saved"]):
        assert selected(source, case["saved"]) == expected
        health.in_flight, health.half_open_probes = 12, 1
        snapshot = take_snapshot(source)
    assert set(snapshot["backend_health"]) == {backend_id, "b"}
    row = snapshot["backend_health"][backend_id]
    assert (row["failures"], row["open_until_age"], row["rate_limited_until_age"]) == (
        case["failures"], case["open_age"], case["rate_age"])
    assert ("open_until_set" in row) is case["marker"]
    for transfer in (snapshot, json.loads(json.dumps(snapshot))):
        target = make_router()
        with clock(case["restored"]):
            restore_snapshot(target, transfer)
            restored = target.backends.health(backend_id)
            assert restored.failures == case["failures"]
            assert (restored.open_until, restored.rate_limited_until) == (case["open"], case["rate"])
            assert restored.in_flight == restored.half_open_probes == 0
            assert restored.is_half_open(case["restored"]) is case["half_open"]
            assert selected(target, case["restored"]) == expected
            if case["half_open"]:
                restored.half_open_probes = 1
                assert selected(target, case["restored"]) == "b"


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

def outage_snapshot(identity, failures):
    """Generate actual failures only when their circuit permits a new probe."""
    source = router(identity)
    h = source.backends.health("a")
    tick = 1000.0
    for _ in range(failures):
        assert h.is_available(tick)
        h.record_failure("synthetic outage", now=tick)
        tick = max(tick + 1, h.open_until)
    with clock(tick):
        return json.loads(json.dumps(take_snapshot(source)))


@pytest.mark.parametrize("identity", SCHEMES)
@pytest.mark.parametrize("case", FIXTURE["backoff_cases"],
                         ids=[str(c.get("restored_failures", c["failures"]))
                              for c in FIXTURE["backoff_cases"]])
def test_capped_backoff_continues_after_snapshot_restore(identity, case):
    snapshot = outage_snapshot(identity, case["failures"])
    failures = case.get("restored_failures", case["failures"])
    if "restored_failures" in case:
        # Synthetic valid persisted counters, not a million actual probes.
        snapshot["backend_health"]["a"].update(
            failures=failures, consecutive_failures=failures)
    backoff = case["next_backoff"]
    target = router(identity)
    with clock(20):
        restore_snapshot(target, snapshot)
        h = target.backends.health("a")
        assert h.consecutive_failures == failures
        assert h.is_available(20)
        assert decision(target, 20).backend_id == "a"
        h.record_failure("failed recovery", now=20)
        assert h.failures == h.consecutive_failures == failures + 1
        assert h.last_error == "failed recovery"
        assert h.open_until == 20 + backoff
        assert not h.is_available(20)
        assert decision(target, 20).backend_id == "b"
        active = take_snapshot(target)
    assert active["backend_health"]["a"]["open_until_age"] == -backoff

    # A further restart during the gate preserves the cap and recovery phase.
    target = router(identity)
    with clock(50):
        restore_snapshot(target, active)
        h = target.backends.health("a")
        due = 50 + backoff
        assert h.open_until == due
        assert decision(target, due - .25).backend_id == "b"
        assert h.is_half_open(due)
        assert decision(target, due).backend_id == "a"
        h.record_failure("failed again", retry_after_s=90, now=due)
        assert h.failures == h.consecutive_failures == failures + 2
        assert h.open_until == due + min(backoff * 2, 60)
        assert h.rate_limited_until == due + 90
        assert decision(target, due + 89.75).backend_id == "b"
        assert decision(target, due + 90).backend_id == "a"
        h.record_success(5, now=due + 90)
        assert h.consecutive_failures == h.open_until == 0
        assert h.failures == failures + 2 and h.successes == 1
        assert not h.is_half_open(due + 90)


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", SCHEMES)
@pytest.mark.parametrize("failures", [1027, 1028])
@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streaming"])
async def test_prolonged_outage_failed_canary_still_fails_over(identity, failures, stream):
    # Real router execution and adapter path, canned transports with no sockets.
    from dataclasses import replace
    from llmrouter import BackendRegistry, Message, OpenAIAdapter, RetryPolicy
    from tests.test_router import FakeTransport
    from tests.test_streaming import FakeStreamingClient, OPENAI_LINES, _collect

    def respond(url, body):
        if "a.invalid" in url:
            raise ConnectionError("synthetic upstream outage")
        return FakeTransport._default(url, body)

    client = (FakeStreamingClient(OPENAI_LINES, fail=("a.invalid",)) if stream
              else FakeTransport(respond))
    prices, backends = parse_fleet(FIXTURE["fleet"])
    backends = BackendRegistry([
        replace(backends.spec(bid), base_url=f"https://{bid}.invalid")
        for bid in ("a", "b")
    ])
    target = Router(prices, backends, transport=client,
                    adapters={bid: OpenAIAdapter() for bid in ("a", "b")},
                    retry=RetryPolicy(base_backoff_s=0), identity=identity)
    snapshot = outage_snapshot(identity, failures)
    with clock(20):
        restore_snapshot(target, snapshot)
        h = target.backends.health("a")
        assert h.is_half_open()
        req = request(identity)
        messages = [Message("user", "synthetic")]
        kwargs = dict(workload="chat", session_id=req.session_id,
                      constraints=req.constraints)
        if stream:
            _, completion = await _collect(target.astream(messages, **kwargs))
            calls = client.urls
            assert completion.text == "Hi there"
        else:
            completion = await target.acomplete(messages, **kwargs)
            calls = [call["url"] for call in client.calls]
            assert completion.text == "hi from gpt"
        assert calls == [
            "https://a.invalid/v1/chat/completions",
            "https://b.invalid/v1/chat/completions",
        ]
        assert target.last_decision.backend_id == "b"
        assert h.consecutive_failures == failures + 1
        assert h.open_until == 80
        assert h.in_flight == h.half_open_probes == 0
        assert decision(target, 20).backend_id == "b"
