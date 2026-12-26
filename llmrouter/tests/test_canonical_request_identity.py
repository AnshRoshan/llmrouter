import json
from pathlib import Path

import pytest
from llmrouter.canonical_identity import CANONICAL_V2, IdentityConfig
from llmrouter import FileStateStore, Router, RoutingRequest, restore_snapshot, take_snapshot
from llmrouter.affinity import rendezvous_pick, rendezvous_rank

REQUESTS = json.loads((Path(__file__).parent / "fixtures" / "canonical-request-identity.json").read_text())


@pytest.mark.parametrize("row", REQUESTS["rows"], ids=[row["name"] for row in REQUESTS["rows"]])
def test_request_identity(row):
    identity = IdentityConfig(CANONICAL_V2, row["namespace"])
    request = RoutingRequest.from_payload(row["request"], identity=identity)
    assert dict(sticky_key=request.sticky_key(), prompt_fingerprint=request.prompt_fingerprint(),
                invalidators_hash=request.invalidators_fingerprint()) == row["expected"]
    # Wire payload is never a scheme/namespace authority.
    assert "identity" not in request.to_payload()
    assert RoutingRequest.from_payload({**row["request"], "identity": {"scheme": CANONICAL_V2, "namespace": "evil"}}).identity.scheme == "legacy-v1"


@pytest.mark.parametrize("tools", [{}, "", False, 0])
def test_canonical_request_rejects_non_array_tools(tools):
    payload = {"messages": [{"role": "user", "content": "synthetic"}], "tools": tools}
    identity = IdentityConfig(CANONICAL_V2, "fixture-pool")
    with pytest.raises(ValueError, match="tools"):
        RoutingRequest.from_payload(payload, identity=identity)
    assert RoutingRequest.from_payload(payload).tools == ()  # legacy-v1


def test_canonical_request_accepts_optional_tools():
    payload = {"messages": [{"role": "user", "content": "synthetic"}]}
    identity = IdentityConfig(CANONICAL_V2, "fixture-pool")
    assert RoutingRequest.from_payload(payload, identity=identity).tools == ()
    tool = {"name": "lookup"}
    for tools in (None, [], [tool], (tool,)):
        assert RoutingRequest.from_payload({**payload, "tools": tools}, identity=identity).tools == tuple(tools or ())


def test_request_handoff_and_rendezvous():
    row = REQUESTS["rendezvous"]
    identity = IdentityConfig(CANONICAL_V2, row["namespace"])
    assert rendezvous_rank(row["key"], row["nodes"], identity=identity) == row["rank"]
    assert rendezvous_pick(row["key"], row["nodes"][::-1], identity=identity) == row["rank"][0]
    request = RoutingRequest.from_payload(REQUESTS["rows"][0]["request"], identity=identity)
    router = Router.pure(identity=identity)
    assert router.decide(request).sticky_key == request.sticky_key()
    with pytest.raises(ValueError, match="identity"):
        Router.pure().decide(request)
    with pytest.raises(ValueError, match="identity"):
        router.decide(RoutingRequest.from_payload(REQUESTS["rows"][0]["request"]))


def test_snapshot_scope_and_legacy_preservation(tmp_path):
    state = tmp_path / "state.json"
    legacy = Router.pure(state_store=FileStateStore(str(state)))
    legacy.save_state()
    old_bytes = state.read_bytes()
    identity = IdentityConfig(CANONICAL_V2, "test-tenant")
    with pytest.raises(ValueError, match="mismatch"):
        Router.pure(identity=identity, state_store=FileStateStore(str(state)))
    with pytest.raises(ValueError, match="mismatch"):
        FileStateStore(str(state)).save(Router.pure(identity=identity))
    assert state.read_bytes() == old_bytes
    assert take_snapshot(legacy)["format"] == "llmrouter-state-v1"
    snap = take_snapshot(Router.pure(identity=identity))
    assert snap["format"] == "llmrouter-state-canonical-v2" and snap["version"] == 2
    with pytest.raises(ValueError, match="identity|snapshot"):
        restore_snapshot(legacy, snap)
    with pytest.raises(ValueError, match="mismatch"):
        restore_snapshot(Router.pure(identity=IdentityConfig(CANONICAL_V2, "other")), snap)
    with pytest.raises(ValueError, match="mismatch"):
        restore_snapshot(Router.pure(identity=identity), {**snap, "writer_runtime": "node"})


def test_recording_rejects_foreign_decision_and_session_before_mutation():
    from dataclasses import replace
    payload = REQUESTS["rows"][2]["request"]  # explicit same sid across configs
    identity = IdentityConfig(CANONICAL_V2, "test-tenant")
    legacy, canonical = Router.pure(), Router.pure(identity=identity)
    old = RoutingRequest.from_payload(payload)
    new = RoutingRequest.from_payload(payload, identity=identity)
    old_decision, new_decision = legacy.decide(old), canonical.decide(new)
    assert old.sticky_key() == new.sticky_key()
    with pytest.raises(ValueError, match="identity"):
        canonical.note_decision(old, old_decision)
    with pytest.raises(ValueError, match="identity"):
        canonical.note_decision(new, old_decision)
    with pytest.raises(ValueError, match="identity"):
        canonical.note_decision(new, replace(new_decision, session_key="sid:other"))
    assert canonical.sessions.peek(new.sticky_key()) is None
    canonical.note_decision(new, new_decision)
    assert canonical.sessions.peek(new.sticky_key()).invalidators_hash.startswith("iv2:")


def test_control_role_change_invalidates_explicit_session():
    rows = {row["name"]: row for row in REQUESTS["rows"]}
    identity = IdentityConfig(CANONICAL_V2, rows["explicit"]["namespace"])
    a = RoutingRequest.from_payload(rows["explicit"]["request"], identity=identity)
    b = RoutingRequest.from_payload(rows["explicit-control-role-change"]["request"], identity=identity)
    assert a.sticky_key() == b.sticky_key()
    assert a.prompt_fingerprint() != b.prompt_fingerprint()
    assert a.invalidators_fingerprint() != b.invalidators_fingerprint()


def test_canonical_router_rejects_shared_session_store():
    identity = IdentityConfig(CANONICAL_V2, "test-tenant")
    old = Router.pure()
    with pytest.raises(ValueError, match="new engine-owned session store"):
        Router(old.prices, old.backends, sessions=old.sessions, identity=identity)


@pytest.mark.parametrize("prefix", [
    b'"identity_namespace":"wrong",',
    b'"identity\\u005fnamespace":"wrong",',
    b'"format":"llmrouter-state-v1",',
    b'"writer_runtime":"wrong",',
    b'"nested":{"a":1,"\\u0061":2},',
    b'"nonfinite":NaN,',
    b'"overflow":1e999,',
    b'"bad":"\\ud800",',
    b'"bad":"\xff",',
])
def test_invalid_canonical_snapshot_file_refuses_load_and_direct_save(tmp_path, prefix):
    state = tmp_path / "bad.json"
    identity = IdentityConfig(CANONICAL_V2, "test-tenant")
    router = Router.pure(identity=identity)
    raw = b"{" + prefix + json.dumps(take_snapshot(router)).encode()[1:]
    state.write_bytes(raw)
    with pytest.raises(ValueError, match="invalid state snapshot JSON"):
        FileStateStore(str(state)).load(router)
    assert not len(router.sessions)
    with pytest.raises(ValueError, match="invalid state snapshot JSON"):
        FileStateStore(str(state)).save(router)
    assert state.read_bytes() == raw


def test_canonical_marker_cannot_be_relabelled_as_legacy(tmp_path):
    state = tmp_path / "bad.json"
    canonical = Router.pure(identity=IdentityConfig(CANONICAL_V2, "test-tenant"))
    legacy = Router.pure()
    raw = json.dumps(take_snapshot(canonical)).encode()[:-1] + b',"format":"llmrouter-state-v1"}'
    state.write_bytes(raw)
    with pytest.raises(ValueError, match="state snapshot"):
        FileStateStore(str(state)).load(legacy)
    with pytest.raises(ValueError, match="state snapshot"):
        FileStateStore(str(state)).save(legacy)
    assert state.read_bytes() == raw
    # A genuine legacy snapshot still loads under the original configuration.
    state.write_text(json.dumps(take_snapshot(legacy)))
    assert FileStateStore(str(state)).load(legacy)
