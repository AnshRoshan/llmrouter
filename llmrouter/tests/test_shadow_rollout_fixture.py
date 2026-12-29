"""Offline #128 proposed cohort/rollback contract; NOT a live host adapter."""
from copy import deepcopy
import hashlib
import hmac
import json
from pathlib import Path
from unittest.mock import patch

from llmrouter import IdentityConfig, Router, RoutingRequest, canonical_encode, take_snapshot
from llmrouter.fleet_config import parse_fleet

F = json.loads((Path(__file__).parent / "fixtures/shadow-rollout-v1.json").read_text(encoding="utf-8"))
KEY = bytes.fromhex(F["key_hex"])  # public invented test key, never deploy it
MODEL = F["model_id"]


def cohort(tenant, session, epoch=F["epoch"]):
    raw = b"llmrouter-rollout-v1\0" + canonical_encode([epoch, tenant, session])
    return int.from_bytes(hmac.new(KEY, raw, hashlib.sha256).digest()[:8], "big")


def sampled(tenant, session, bps):
    return session is not None and cohort(tenant, session) < ((1 << 64) * bps) // 10000


def fixture_choice(*, tenant, session, bps, mode, killed, registered, grant, native, preview):
    """Return a proposed pair and optional shadow quote only. Never dispatch.

    Registered is the fixture pre-routing pool, NOT authoritative native
    attempt eligibility. Real scope authentication and native filtering must
    remain outside this acceptance fixture.
    """
    eligible = frozenset(registered) & frozenset(grant)
    if native not in eligible:
        return None, None  # no unrestricted fallback, no preview
    if killed or mode == "native" or not sampled(tenant, session, bps):
        return native, None
    try:
        recommendation = preview(eligible)
    except (TimeoutError, ValueError):
        return native, None  # fixture failure before any dispatch
    if recommendation not in eligible:
        return native, None
    return (recommendation if mode == "canary" else native), recommendation


def req(identity, tenant, session, allowed, turn):
    # Separate domain from cohort membership. Synthetic explicit private key;
    # this does not authenticate a real coordinator session or grant.
    digest = hmac.new(KEY, b"fixture-preview-v1\0" + canonical_encode([tenant, session]),
                      hashlib.sha256).hexdigest()
    return RoutingRequest.from_payload({
        "messages": [{"role": "system", "content": "invented control"},
                     {"role": "user", "content": turn}],
        "session_id": "aff2:" + digest, "workload": "chat",
        "constraints": {"allowed_pairs": [
            {"model_id": m, "backend_id": b} for m, b in sorted(allowed)]},
    }, identity=identity)


def snapshot(r):
    return take_snapshot(r), deepcopy({k: vars(h) for k, h in r.backends._health.items()})


def test_group_vectors_stable_and_percent_expansion_nested():
    # Anchors independently computed via length-prefixed UTF-8 string encoding.
    for tenant, session, expected in F["vectors"]:
        assert f"{cohort(tenant, session):016x}" == expected
        memberships = [sampled(tenant, session, bps) for bps in range(0, 10001, 100)]
        assert memberships == sorted(memberships)
        assert not memberships[0] and memberships[-1]
    assert not sampled("tenant-a", "shared-session", 2932)
    assert sampled("tenant-a", "shared-session", 2933)
    assert not sampled("tenant-b", "shared-session", 9304)
    assert sampled("tenant-b", "shared-session", 9305)
    assert not sampled("tenant-a", None, 10000)
    # Explicit epoch change is allowed to reshuffle; a policy-version update or
    # percentage change must not accidentally change the epoch.
    assert cohort("tenant-a", "shared-session", "synthetic-v2") != cohort("tenant-a", "shared-session")


def test_two_tenant_actual_detached_proposals_and_no_dispatch_rollback():
    registered = {(m, b["backend_id"]) for b in F["fleet"]["backends"] for m in b["models"]}
    for suffix in ("a", "b"):
        tenant = "tenant-" + suffix
        native, other = (MODEL, suffix + "-native"), (MODEL, suffix + "-candidate")
        grant = {native, other, (MODEL, "not-registered")}
        identity = IdentityConfig("canonical-v2", "synthetic-pool-" + suffix)
        r = Router(*parse_fleet(F["fleet"]), identity=identity)
        with patch("time.monotonic", return_value=100.0), patch("time.time", return_value=1_000_000.0):
            # Seed mutable live state through ordinary SDK operations, without
            # provider execution. The shadow preview must not use those pins.
            seed = req(identity, tenant, "seed-session", {native}, "synthetic seed")
            r.note_decision(seed, r.decide(seed))
            r.backends.health(other[1]).record_success(20.0, now=100.0)
            before = snapshot(r)
            calls = []
            def preview(allowed, turn="first"):
                calls.append(allowed)
                d = r.engine.decide_detached(
                    req(identity, tenant, "shared-session", allowed, turn), None, now=100.0)
                assert {(c.model_id, c.backend_id) for c in d.candidates} == {native, other}
                assert d.reused_session is False
                return d.model_id, d.backend_id

            def plan(**overrides):
                return fixture_choice(**{"tenant": tenant, "session": "shared-session", "bps": 10000,
                                         "mode": "shadow", "killed": False, "registered": registered,
                                         "grant": grant, "native": native, "preview": preview, **overrides})

            assert plan() == (native, other)  # shadow keeps native proposal
            assert plan(preview=lambda allowed: preview(allowed, "different turn")) == (native, other)
            assert plan(mode="canary", bps=5000) == ((other, other) if suffix == "a" else (native, None))
            assert plan(mode="canary") == (other, other)
            count = len(calls)
            assert plan(mode="canary", killed=True) == (native, None)
            assert plan(mode="native") == (native, None)
            assert plan(session=None) == (native, None)
            assert plan(grant=set()) == (None, None)
            # Nonempty eligible grant still cannot authorize the native intent.
            assert plan(grant={other}) == (None, None)
            assert plan(mode="canary", killed=True, grant={other}) == (None, None)
            assert len(calls) == count  # deny/off/rollback do not even preview

            def failed(_):
                raise TimeoutError("invented pre-dispatch timeout")
            assert plan(mode="canary", preview=failed) == (native, None)
            foreign = (MODEL, ("b" if suffix == "a" else "a") + "-candidate")
            foreign_model = ("synthetic-foreign", native[1])
            assert plan(mode="canary", preview=lambda _: foreign) == (native, None)
            assert plan(mode="canary", preview=lambda _: foreign_model) == (native, None)
            assert all(scope == {native, other} for scope in calls)
            assert snapshot(r) == before
            # No fixture method calls any provider/transport or dispatches a plan.
