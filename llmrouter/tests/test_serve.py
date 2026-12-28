"""Tests for the HTTP decide-sidecar: routes, auth, wire format, feedback."""
import json
import socket
import threading
import urllib.error
import urllib.request

import pytest

from llmrouter.serve import build_router, create_server


@pytest.fixture()
def sidecar(tmp_path):
    router = build_router(state_path=str(tmp_path / "sidecar-state.json"))
    httpd = create_server(router, "127.0.0.1", 0)  # ephemeral port
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", router
    httpd.shutdown()
    thread.join(timeout=5)


def call(base, method="POST", path="/decide", body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, method=method, data=data)
    if data:
        req.add_header("content-type", "application/json")
    if token:
        req.add_header("authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def test_healthz(sidecar):
    base, _ = sidecar
    status, obj = call(base, "GET", "/healthz")
    assert status == 200 and obj["ok"] is True


def test_decide_happy_path_returns_full_decision(sidecar):
    base, router = sidecar
    status, d = call(base, body={
        "messages": [{"role": "system", "content": "you are helpful"},
                     {"role": "user", "content": "def f(): ``` import bug ```"}],
        "session_id": "wire1",
    })
    assert status == 200
    for key in ("model_id", "backend_id", "workload", "workload_source",
                "ttl_by_segment", "candidates", "reasons", "sticky_key"):
        assert key in d, key
    assert d["workload"] == "code"
    # No existing session or budget fallback: return the first ranked pair.
    candidate = d["candidates"][0]
    assert (candidate["model_id"], candidate["backend_id"]) == (
        d["model_id"], d["backend_id"],
    )
    # session pinned server-side so the next call is sticky
    assert router.sessions.peek("sid:wire1") is not None


def test_decide_session_affinity_across_requests(sidecar):
    base, router = sidecar
    long = "hello friend " * 400
    _, d1 = call(base, body={"messages": [{"role": "user", "content": long}],
                             "session_id": "aff"})
    _, d2 = call(base, body={
        "messages": [{"role": "user", "content": long},
                     {"role": "assistant", "content": "ok"},
                     {"role": "user", "content": "continue " + long}],
        "session_id": "aff",
        "observed_usage": {"input_tokens": 40, "output_tokens": 10,
                           "cache_read_tokens": 5000,
                           "cache_write_tokens": 100},
    })
    assert d2["reused_session"] is True
    assert d2["model_id"] == d1["model_id"]
    warm = [c for c in d2["candidates"]
            if c["model_id"] == d2["model_id"]][0]
    assert "warm=True" in warm["reasons"]
    sess = router.sessions.peek("sid:aff")
    assert sess.observed_cache_hit_rate == pytest.approx(5000 / 5100)


def test_payload_errors_are_400_not_500(sidecar):
    base, _ = sidecar
    assert call(base, body={})[0] == 400
    assert call(base, body={"messages": [], "session_id": "x"})[0] == 400
    assert call(base, body={"messages": [{"content": "hi"}],
                            "workload": "nonsense"})[0] == 400


def test_unroutable_is_422(sidecar):
    base, _ = sidecar
    status, obj = call(base, body={
        "messages": [{"role": "user", "content": "hi"}],
        "constraints": {"allowed_models": ["not-a-real-model"]},
    })
    assert status == 422 and "error" in obj


def test_token_auth(tmp_path):
    httpd = create_server(build_router(), "127.0.0.1", 0, token="pw")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert call(base, "GET", "/healthz")[0] == 401
        assert call(base, "GET", "/healthz", token="pw")[0] == 200
    finally:
        httpd.shutdown()


def test_state_survives_sidecar_restart(tmp_path):
    state = tmp_path / "s.json"

    def boot():
        router = build_router(state_path=str(state))
        httpd = create_server(router, "127.0.0.1", 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return router, httpd

    r1, h1 = boot()
    base1 = f"http://127.0.0.1:{h1.server_address[1]}"
    call(base1, body={"messages": [{"role": "user", "content": "x" * 3000}],
                      "session_id": "zombie"})
    h1.shutdown()

    r2, h2 = boot()
    assert r2.sessions.peek("sid:zombie") is not None
    h2.shutdown()


def test_healthz_reports_fleet(sidecar):
    base, router = sidecar
    status, obj = call(base, "GET", "/healthz")
    assert status == 200
    assert obj["engine"] == "llmrouter"
    assert obj["version"] == __import__("llmrouter").__version__
    assert obj["models"] == len(router.prices)
    assert obj["backends"] == len(router.backends)


def test_decide_batch_roundtrip(sidecar):
    base, router = sidecar
    status, obj = call(base, body={"requests": [
        {"messages": [{"role": "user", "content": "hi"}], "workload": "chat",
         "session_id": "b1"},
        {"messages": [{"role": "user", "content": "def f(): pass"}],
         "workload": "code", "session_id": "b2"},
    ]})
    assert status == 200
    assert "decisions" in obj and len(obj["decisions"]) == 2
    assert obj["decisions"][0]["workload"] == "chat"
    assert obj["decisions"][1]["workload"] == "code"
    # batch sessions are pinned server-side, same as single decisions
    assert router.sessions.peek("sid:b1") is not None
    assert router.sessions.peek("sid:b2") is not None


def test_decide_batch_validation(sidecar):
    base, _ = sidecar
    status, obj = call(base, body={"requests": []})
    assert status == 400 and "non-empty" in obj["error"]
    status, obj = call(base, body={"requests": [{"messages": "nope"}]})
    assert status == 400


def test_deeply_nested_json_is_400_not_crash(sidecar):
    # The deep payload is built as RAW BYTES: the client's own json.dumps
    # would hit the same recursion limit the server must survive.
    base, _ = sidecar
    deep = b'{"nested":' * 100_000 + b'1' + b'}' * 100_000
    req = urllib.request.Request(base + "/decide", method="POST", data=deep)
    req.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status, obj = resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        status, obj = err.code, json.loads(err.read())
    assert status == 400 and "invalid JSON" in obj["error"]
    # the sidecar is still alive afterwards
    assert call(base, "GET", "/healthz")[0] == 200


def test_json_depth_bound_is_quote_aware_and_preflight_only(sidecar):
    base, router = sidecar

    def body(array_levels, session_id):
        ignored = 0
        for _ in range(array_levels):
            ignored = [ignored]
        return {"messages": [{"role": "user", "content": '[{"escaped": "\\\"[]}"}]' * 150}],
                "session_id": session_id, "ignored_nested_metadata": ignored}

    # The root object is one level, plus 127 nested arrays. Brackets and
    # escaped quotes inside the prompt are text, not structural nesting.
    assert call(base, body=body(127, "depth-boundary"))[0] == 200
    session = router.sessions.peek("sid:depth-boundary")
    before = (session.turns_seen, session.observed_cache_hit_rate)
    too_deep = {**body(128, "depth-boundary"),
                "observed_usage": {"cache_read_tokens": 100, "cache_write_tokens": 50}}
    status, error = call(base, body=too_deep)
    assert status == 400 and "invalid JSON" in error["error"]
    assert (session.turns_seen, session.observed_cache_hit_rate) == before
    assert call(base, body=body(128, "depth-new"))[0] == 400
    assert router.sessions.peek("sid:depth-new") is None
    assert call(base, "GET", "/healthz")[0] == 200
    assert call(base, body=body(127, "depth-new"))[0] == 200
    assert router.sessions.peek("sid:depth-new") is not None


def test_sidecar_numeric_bind_needs_no_reverse_dns(monkeypatch):
    def unavailable_reverse_lookup(_host):
        raise AssertionError("sidecar must not block on a reverse-DNS lookup")

    with monkeypatch.context() as m:
        m.setattr(socket, "getfqdn", unavailable_reverse_lookup)
        httpd = create_server(build_router(), "127.0.0.1", 0, token="test-token")
    assert httpd.server_name == "127.0.0.1"
    assert httpd.server_port == httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_port}"
        assert call(base, "GET", "/healthz")[0] == 401
        assert call(base, "GET", "/healthz", token="test-token")[0] == 200
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()


def test_wrong_token_rejected():
    router = build_router()
    httpd = create_server(router, "127.0.0.1", 0, token="sekret")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert call(base, "GET", "/healthz")[0] == 401
        assert call(base, "GET", "/healthz", token="wrong")[0] == 401
        assert call(base, "GET", "/healthz", token="sekret")[0] == 200
    finally:
        httpd.shutdown()
        thread.join(timeout=5)


def test_saturation_sheds_with_503_not_hang():
    router = build_router()
    httpd = create_server(router, "127.0.0.1", 0, max_concurrent=1)
    httpd.slots.acquire()  # hold the only slot
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        status, obj = call(base, body={
            "messages": [{"role": "user", "content": "hi"}]})
        assert status == 503 and "saturated" in obj["error"]
    finally:
        httpd.slots.release()
        httpd.shutdown()
        thread.join(timeout=5)


def test_non_loopback_bind_requires_token():
    from llmrouter.serve import create_server
    router = build_router()
    with pytest.raises(ValueError, match="refusing to bind"):
        create_server(router, "0.0.0.0", 0, token=None)
    # with a token it is allowed — the operator made an explicit choice
    httpd = create_server(router, "0.0.0.0", 0, token="t")
    httpd.server_close()
