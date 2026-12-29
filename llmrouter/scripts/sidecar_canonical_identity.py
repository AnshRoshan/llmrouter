"""Real CLI canonical identity conformance and non-destructive state restart."""
from __future__ import annotations

import copy
import json
import math
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from sidecar_http_parity import ROOT, TOKEN, call, launch, row

FIXTURE = json.loads((ROOT / "llmrouter/tests/fixtures/canonical-request-identity.json").read_text())
NAMESPACE = FIXTURE["rows"][0]["namespace"]
FLAGS = ("--identity-scheme", "canonical-v2", "--identity-namespace", NAMESPACE)


def raw(base: str, data: bytes) -> int:
    req = urllib.request.Request(base + "/decide", data=data, headers={
        "Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as err:
        return err.code


def require_refused(runtime: str, path: Path, flags: tuple[str, ...]) -> None:
    before = path.read_bytes()
    try:
        with launch(runtime, path, None, extra=flags):
            raise AssertionError("incompatible state was accepted")
    except RuntimeError as exc:
        assert "mismatch" in str(exc) or "state snapshot" in str(exc), str(exc)
    assert path.read_bytes() == before, "startup failure overwrote existing state"


def scenario(runtime: str, folder: Path) -> list[str]:
    state = folder / f"{runtime}-canonical.json"
    legacy = folder / f"{runtime}-legacy.json"
    with launch(runtime, legacy, None) as base:
        status, info, headers = call(base, "/decide", row("opaque-tenant/legacy"))
        assert status == 200 and info["sticky_key"] == "sid:opaque-tenant/legacy"
        assert "canonical_identity_v2" not in headers.get("X-LLMRouter-Capabilities", "")
    require_refused(runtime, legacy, FLAGS)
    decisions = []
    examples = FIXTURE["rows"]
    with launch(runtime, state, None, extra=FLAGS) as base:
        assert "canonical_identity_v2" in call(base, "/healthz")[1]["capabilities"]
        for fixture in examples:
            if fixture["namespace"] != NAMESPACE:
                continue
            payload = fixture["request"]
            status, result, headers = call(base, "/decide", payload)
            assert status == 200, (status, result, fixture["name"])
            assert "canonical_identity_v2" in headers.get("X-LLMRouter-Capabilities", "")
            assert result["sticky_key"] == fixture["expected"]["sticky_key"], result
            decisions.append(result["sticky_key"])
            snap = json.loads(state.read_text())
            assert snap["format"] == "llmrouter-state-canonical-v2"
            assert snap["identity_namespace"] == NAMESPACE
            assert snap["writer_runtime"] == runtime
            assert snap["sessions"][result["sticky_key"]]["invalidators_hash"] == fixture["expected"]["invalidators_hash"]
        valid = copy.deepcopy(examples[0]["request"])
        modified = {**valid, "identity": {"scheme": "legacy-v1"},
                    "identity_namespace": "untrusted"}
        assert call(base, "/decide", modified)[1]["sticky_key"] == decisions[0]
        before = state.read_bytes()
        bad = copy.deepcopy(valid)
        bad["tools"][0]["number"] = 2**53
        assert call(base, "/decide", {"requests": [row("must-not-mutate"), bad]})[0] == 400
        assert raw(base, b'{"messages":[{"role":"user","content":"one","content":"two"}]}') == 400
        assert raw(base, b'{"messages":[{"role":"user","content":"\\ud800"}]}') == 400
        assert raw(base, b'{"messages":[{"role":"user","content":"ok"}],"tools":[{"x":NaN}]}') == 400
        marker = "PRIVATE_CANONICAL_ERROR_MARKER"
        for bad_request in ({"messages":[{"role":"user","content":"ok"}],"workload":marker},
                            {"requests":[row("must-not-mutate"), {"messages":[{"role":"user","content":"ok"}],"workload":marker}]}):
            status, body, _ = call(base, "/decide", bad_request)
            assert status == 400 and marker not in json.dumps(body), (status,body)
        assert state.read_bytes() == before
        # Prior usage in the same canonical context is learned exactly as v1.
        prior = {**valid, "observed_usage":{"cache_read_tokens":900,"cache_write_tokens":100}}
        assert call(base, "/decide", prior)[0] == 200
        session = json.loads(state.read_text())["sessions"][decisions[0]]
        assert math.isclose(session["observed_cache_hit_rate"], 0.9), session
    with launch(runtime, state, None, extra=FLAGS) as base:
        status, result, _ = call(base, "/decide", examples[1]["request"])
        assert status == 200 and result["sticky_key"] == decisions[0]
        assert result["reused_session"] is True, result
        assert math.isclose(json.loads(state.read_text())["sessions"][decisions[0]]["observed_cache_hit_rate"], 0.9)
    require_refused(runtime, state, ())
    require_refused(runtime, state, FLAGS[:-1] + ("different-namespace",))
    # Ambiguous headers must never be silently normalized/overwritten by
    # either loader, including escaped spellings of duplicate keys.
    good = state.read_bytes()
    prefix_variants = (
        b'"identity_namespace":"wrong-namespace",',
        b'"identity\\u005fnamespace":"wrong-namespace",',
        b'"format":"llmrouter-state-v1",',
        b'"writer_runtime":"other",',
        b'"version":1,',
        b'"nested":{"x":1,"\\u0078":2},',
        b'"overflow":1e999,',
        b'"nonfinite":NaN,',
        b'"invalid_scalar":"\\ud800",',
        b'"invalid_utf8":"\xff",',
    )
    for index, prefix in enumerate(prefix_variants):
        bad_path = folder / f"{runtime}-bad-{index}.json"
        bad_path.write_bytes(b'{' + prefix + good[1:])
        require_refused(runtime, bad_path, FLAGS)
        if index < 6:
            require_refused(runtime, bad_path, ())
    reversed_header = folder / f"{runtime}-bad-reversed.json"
    reversed_header.write_bytes(good.rstrip()[:-1] + b',"identity_namespace":"wrong"}')
    require_refused(runtime, reversed_header, FLAGS)
    require_refused(runtime, reversed_header, ())
    # Even a canonical format hidden by a last-wins legacy header is refused.
    legacy_alias = folder / f"{runtime}-bad-downgrade.json"
    legacy_alias.write_bytes(good.rstrip()[:-1] + b',"format":"llmrouter-state-v1"}')
    require_refused(runtime, legacy_alias, ())
    print(f"{runtime}: golden keys, preflight, usage/restart, and byte-preserving mismatch passed")
    return decisions



def literal_json_projection(runtime: str) -> None:
    """A valid JSON tool result may contain ordinary reserved-looking keys."""
    reserved = {"toString": "human display", "valueOf": "raw value", "result": 5}
    deep = {"toString": None}
    for _ in range(32):
        deep = [deep]
    cases = [
        ("ordinary", {"display": "human display", "result": 5}),
        ("reserved", reserved),
        ("nested", [reserved, None, ["ok", {"toString": 0}, {"valueOf": False}]]),
        ("deep", deep),
    ]
    pair = {"model_id": "gpt-mini-class", "backend_id": "openai"}
    for flags in ((), FLAGS, FLAGS + ("--authoritative-affinity-v2",)):
        authoritative = "--authoritative-affinity-v2" in flags
        paths = ("/decide/v2/affinity",) if authoritative else ("/decide", "/decide/v2")
        with launch(runtime, None, None, extra=flags + (() if authoritative else ("--outcomes-v2",))) as base:
            for path in paths:
                for i, (label, content) in enumerate(cases):
                    payload = {"request_id": f"literal-{label}",
                               # Unique synthetic application per case forces
                               # structural first-user inspection even on v1.
                               "messages": [{"role": "system", "content": label},
                                   {"role": "user", "content": [label,
                                    {"type": "tool_result", "content": content}]}],
                               "constraints": {"allowed_pairs": [pair]}}
                    if authoritative:
                        payload["session_ref"] = str(i + 1) * 64
                    status, result, headers = call(base, path, payload)
                    assert status == 200, (runtime, path, label, status, result)
                    if path != "/decide":
                        assert result["request_id"] == payload["request_id"]
                    assert headers["X-Request-Id"] == payload["request_id"]
                    assert (result["model_id"], result["backend_id"]) == tuple(pair.values())
                    assert len(result["candidates"]) == 1 and result["reused_session"] is False
                    assert result["workload_source"] == "default"
                    # The token estimate uses compact literal JSON, not the
                    # legacy coarse Message.text projection. These synthetic
                    # inputs contain no typed media blocks, and the tiny
                    # system prefix is not eligible for cache affinity.
                    literal = json.dumps(content, separators=(",", ":"), ensure_ascii=False)
                    chars = 2 * len(label) + 1 + len(literal)
                    cost = ((chars // 4) * 0.75 + 500 * 3) / 1e6
                    assert math.isclose(result["candidates"][0]["cost_usd"], cost, abs_tol=1e-12)
                    if authoritative:
                        assert result["session_learning"] is True and result["learning_applied"] is False
                        assert not any(key in result for key in ("sticky_key", "session_key", "session_ref"))
                    elif path == "/decide/v2":
                        assert result["session_learning"] is False
    print(f"{runtime}: literal JSON results including reserved keys across v1/v2/authority passed")


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        assert scenario("python", folder) == scenario("node", folder)
        # Canonical identity bytes match, but cross-runtime complete state
        # transfer is deliberately not supported while state surfaces differ.
        require_refused("node", folder / "python-canonical.json", FLAGS)
        require_refused("python", folder / "node-canonical.json", FLAGS)
        literal_json_projection("python")
        literal_json_projection("node")
    print("cross-runtime canonical identity CLI parity passed")


if __name__ == "__main__":
    main()
