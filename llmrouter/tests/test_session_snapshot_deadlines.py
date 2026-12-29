"""Fixed-clock real session snapshot roundtrip and ordinary feedback."""
from dataclasses import asdict
from contextlib import contextmanager
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from llmrouter import FileStateStore, IdentityConfig, Router, RoutingRequest, Usage
from llmrouter.store import restore_snapshot, take_snapshot
from llmrouter.trace import TraceSink


FIXTURE = json.loads((Path(__file__).parent / "fixtures/session-snapshot-deadlines.json").read_text())
SCHEMES = [IdentityConfig(), IdentityConfig("canonical-v2", "synthetic-session-deadline")]
MESSAGE = FIXTURE["request"]["messages"][0]
PAYLOAD = {**FIXTURE["request"], "messages": [
    {"role": MESSAGE["role"], "content": MESSAGE["content"] * MESSAGE["repeat"]},
    *FIXTURE["request"]["messages"][1:],
]}
FEEDBACK = Usage(**FIXTURE["feedback"])


@contextmanager
def clock(mono, wall=1_000_000):
    with patch("time.monotonic", return_value=mono), patch("time.time", return_value=wall):
        yield


def request(identity, key="synthetic-deadline"):
    return RoutingRequest.from_payload({**PAYLOAD, "session_id": key}, identity=identity)


def seeded(identity, key="synthetic-deadline", tick=1000):
    r, req = Router.pure(identity=identity), request(identity, key)
    with clock(tick):
        for _ in range(2):
            r.note_decision(req, r.decide(req))
            r.note_usage(req, Usage(cache_read_tokens=20, cache_write_tokens=80))
    old = r.sessions.peek(req.sticky_key())
    assert old.turns_seen == 2 and old.expires_at == tick + 3600
    assert old.observed_cache_hit_rate == pytest.approx(.2)
    return r, req, old


@pytest.mark.parametrize("identity", SCHEMES)
@pytest.mark.parametrize("case", FIXTURE["cases"], ids=[c["id"] for c in FIXTURE["cases"]])
def test_file_roundtrip_preserves_actual_lifetime_and_feedback(tmp_path, identity, case):
    source, req, old = seeded(identity)
    if case["unset"]:
        old.expires_at = 0
    path, trace_path = tmp_path / "state.json", tmp_path / "trace.jsonl"
    store = FileStateStore(str(path))
    with clock(case["saved"]):
        store.save(source)
    raw = path.read_bytes()
    row = json.loads(raw)["sessions"][req.sticky_key()]
    assert row["expires_in"] == case["age"]
    assert ("expires_at_set" in row) is case["marker"]
    if case["marker"]:
        assert row["expires_at_set"] is True
    target = Router.pure(identity=identity, trace=TraceSink(str(trace_path), redact=True))
    # A different wall time must not change the existing local rebase contract.
    with clock(case["restored"], 1_007_200):
        assert FileStateStore(str(path)).load(target)
        restored = target.sessions.peek(req.sticky_key())
        assert restored.expires_at == case["deadline"]
        assert restored.turns_seen == old.turns_seen
        assert restored.ewma_hits == old.ewma_hits
        assert restored.ewma_total == old.ewma_total
        before = asdict(restored)
        # Re-snapshot a restored expired state before lookup: it cannot
        # silently acquire an unset sentinel when saved again.
        rebased = take_snapshot(target)["sessions"][req.sticky_key()]
        if not case["unset"] and case["age"] > 0:
            assert rebased["expires_in"] > 0
    try:
        with clock(case["feedback"], 1_007_200):
            target.note_usage(req, FEEDBACK)
            estimate = target.stats()["cost_estimate"]
            assert estimate["usage_rows"] == 1
            assert estimate["priced_rows"] == int(case["live"])
            assert estimate["unpriced_rows"] == int(not case["live"])
            if case["live"]:
                assert estimate["subtotal_usd"] == pytest.approx(.0002325)
                assert restored.turns_seen == 2 and restored.ewma_total > before["ewma_total"]
            else:
                assert estimate["subtotal_usd"] is None
                assert asdict(restored) == before
            decision = target.decide(req)
            assert (decision.model_id, decision.backend_id) == ("gpt-mini-class", "openai")
            assert decision.reused_session is case["live"]
            target.note_decision(req, decision)
            current = target.sessions.peek(req.sticky_key())
            if case["live"]:
                assert current is restored and current.turns_seen == 3
            else:
                assert current is not restored and current.turns_seen == 1
                assert current.ewma_hits == current.ewma_total == 0
                assert current.observed_cache_hit_rate is None
                assert asdict(restored) == before
    finally:
        target.close_trace()
    events = [json.loads(line) for line in trace_path.read_text().splitlines()]
    usage = [event for event in events if event["event"] == "usage"]
    assert len(usage) == int(case["live"])
    if case["live"]:
        assert usage[0]["cost_usd"] == pytest.approx(.0002325)
        assert usage[0]["cache_read_tokens"] == 900
    assert len([event for event in events if event["event"] == "decision"]) == 1
    assert path.read_bytes() == raw  # source is not attached to the target


@pytest.mark.parametrize("identity", SCHEMES)
@pytest.mark.parametrize("case", FIXTURE["refused"], ids=[c["id"] for c in FIXTURE["refused"]])
def test_impossible_restore_clock_refuses_prior_to_mutation(tmp_path, identity, case):
    source, req, _ = seeded(identity)
    path = tmp_path / "source.json"
    with clock(case["saved"]):
        FileStateStore(str(path)).save(source)
    raw = path.read_bytes()
    marker = "expires_at_set" in json.loads(raw)["sessions"][req.sticky_key()]
    assert marker is case["marker"]
    target, _, _ = seeded(identity, "target-existing", 20)
    with clock(20):
        before = take_snapshot(target)
    with clock(case["restored"]), pytest.raises(ValueError, match="session deadline|due session"):
        FileStateStore(str(path)).load(target)
    with clock(20):
        assert take_snapshot(target) == before
    assert path.read_bytes() == raw


@pytest.mark.parametrize("identity", SCHEMES)
@pytest.mark.parametrize("form", ["zero", "missing", "null"])
def test_old_unmarked_zero_lifetime_remains_unset(identity, form):
    source, req, _ = seeded(identity)
    with clock(4600):
        snap = take_snapshot(source)
    row = snap["sessions"][req.sticky_key()]
    # Remove new evidence to model an old writer; its zero cannot resolve
    # equality versus an unset deadline.
    del row["expires_at_set"]
    if form == "missing":
        del row["expires_in"]
    elif form == "null":
        row["expires_in"] = None
    target = Router.pure(identity=identity)
    with clock(0):
        restore_snapshot(target, snap)
    restored = target.sessions.peek(req.sticky_key())
    assert restored.expires_at == 0
    with clock(5000):
        target.note_usage(req, FEEDBACK)
        assert target.stats()["cost_estimate"]["priced_rows"] == 1
        assert target.decide(req).reused_session is True


BAD = [
    {"expires_in": "0"}, {"expires_in": True}, {"expires_in": []},
    {"expires_in": float("nan")}, {"expires_in": float("inf")}, {"expires_in": 10**400},
    {"expires_in": -1.7976931348623157e308, "_large_clock": True},
    {"expires_in": 0, "expires_at_set": False}, {"expires_in": 0, "expires_at_set": 1},
    {"expires_in": 0, "expires_at_set": "true"}, {"expires_in": None, "expires_at_set": True},
    {"expires_in": -1, "expires_at_set": True}, {"expires_in": 1, "expires_at_set": True},
    {"expires_at_set": True, "_missing_age": True},
]


@pytest.mark.parametrize("identity", SCHEMES)
@pytest.mark.parametrize("bad", BAD, ids=[f"bad-{i}" for i in range(len(BAD))])
def test_invalid_age_marker_or_rebase_preflights_all_session_rows(identity, bad):
    source, req_a, _ = seeded(identity, "source-a")
    req_b = request(identity, "source-b")
    with clock(1000):
        source.note_decision(req_b, source.decide(req_b))
        source.backends.health("openai").record_success(50, now=1000)
        snap = take_snapshot(source)
    assert list(snap["sessions"]) == [req_a.sticky_key(), req_b.sticky_key()]
    row = snap["sessions"][req_b.sticky_key()]
    row.update({k: v for k, v in bad.items() if not k.startswith("_")})
    if bad.get("_missing_age"):
        del row["expires_in"]
    target, _, _ = seeded(identity, "target-existing", 20)
    with clock(20):
        before = take_snapshot(target)
    with clock(1e305 if bad.get("_large_clock") else 20):
        with pytest.raises(ValueError, match="session deadline"):
            restore_snapshot(target, snap)
    with clock(20):
        assert take_snapshot(target) == before


@pytest.mark.parametrize("identity", SCHEMES)
def test_invalid_file_marker_preserves_state_and_bytes(tmp_path, identity):
    source, req, _ = seeded(identity)
    with clock(4600):
        snap = take_snapshot(source)
    snap["sessions"][req.sticky_key()]["expires_at_set"] = False
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(snap), encoding="utf-8")
    raw = path.read_bytes()
    target, _, _ = seeded(identity, "target-existing", 20)
    with clock(20):
        before = take_snapshot(target)
        with pytest.raises(ValueError, match="session deadline"):
            FileStateStore(str(path)).load(target)
        assert take_snapshot(target) == before
    assert path.read_bytes() == raw
