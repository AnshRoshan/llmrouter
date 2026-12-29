"""Local, no-provider-credential Bifrost integration smoke; expects ABI-matched host/plugin."""
import argparse, base64, contextlib, http.server, json, os, pathlib, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request

TOKEN = "synthetic-router-smoke-token"
VK_FULL = "sk-bf-local-smoke-all"
VK_LIMITED = "sk-bf-local-smoke-a-only"
VK_B_ONLY = "sk-bf-local-smoke-b-only"
MODEL = "smoke-model"
PROVIDER_KEYS = {"mock-a": "synthetic-provider-a-key", "mock-b": "synthetic-provider-b-key"}
HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
class RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


OPEN_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}), RefuseRedirect())
MAX_TRACE_BYTES = 1 << 20
MAX_POSTS = 64
CLI_MARKER = "synthetic-private-bifrost-cli-fixture"
CLI_SESSION = "synthetic-owned-bifrost-session"
SCHEMA_MARKER = "synthetic-schema-only-precision-marker"
# Deliberately nonalphabetical properties, a number beyond binary64 exact
# integer range, and a decimal lexeme. This is a transport witness only.
SCHEMA_RAW = (
    b'{"type":"object","description":"' + SCHEMA_MARKER.encode("ascii") +
    b'","properties":{"z":{"type":"integer","enum":[9007199254740993,7]},'
    b'"a":{"type":"number","multipleOf":1.0}},"required":["z","a"],"additionalProperties":false}'
)
FORMAT_RAW = b'{"type":"json_schema","json_schema":{"name":"fixture","strict":true,"schema":' + SCHEMA_RAW + b'}}'

def read_json(handler):
    size = int(handler.headers["Content-Length"])
    if not 0 < size <= MAX_TRACE_BYTES:
        raise ValueError("oversized fixture POST")
    raw = handler.rfile.read(size)
    if len(raw) != size:
        raise ValueError("truncated fixture POST")
    return raw, json.loads(raw)


def fixture_json(raw):
    """Strict decoded-key checks for the synthetic bodies only."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            assert key not in result, "duplicate decoded fixture field"
            result[key] = value
        return result
    def nonfinite(_):
        raise AssertionError("nonfinite JSON in fixture")
    return json.loads(raw, object_pairs_hook=unique, parse_constant=nonfinite)


def raw_member(raw, keys):
    """Locate one raw nested object member without reserializing its value.

    This is a locator for the known, synthetic fixture, not a general ingress
    duplicate-key or schema validator. Match decoded keys at each lookup.
    """
    text = raw.decode("utf-8")
    decoder = json.JSONDecoder()
    def skip(i):
        while i < len(text) and text[i] in " \t\r\n":
            i += 1
        return i
    start, stop = 0, len(text)
    for wanted in keys:
        i = skip(start)
        assert i < stop and text[i] == "{"
        i = skip(i + 1)
        match = None
        while i < stop and text[i] != "}":
            key, i = decoder.raw_decode(text, i)
            i = skip(i)
            assert isinstance(key, str) and text[i] == ":"
            value_start = skip(i + 1)
            _, value_end = decoder.raw_decode(text, value_start)
            if key == wanted:
                assert match is None, "ambiguous raw fixture member"
                match = value_start, value_end
            i = skip(value_end)
            if text[i] == "}":
                break
            assert text[i] == ","
            i = skip(i + 1)
        assert match is not None, f"missing raw fixture field {wanted}"
        start, stop = match
    return text[start:stop].encode("utf-8")

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def send(self, obj, code=200, headers=None):
        return self.send_raw(json.dumps(obj).encode(), code, headers)
    def send_raw(self, data, code=200, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        self.server.get_arrivals += 1
        if self.server.kind == "sidecar":
            return self.send({"ok": True, "capabilities": ["allowed_pairs_v1"]})
        return self.send({"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "mock"}]})
    def do_POST(self):
        self.server.post_arrivals += 1
        if self.server.post_arrivals > MAX_POSTS:
            return self.send({"error":"fixture POST limit"}, 429)
        try:
            raw, r = read_json(self)
        except (ValueError, KeyError):
            return self.send({"error": "invalid fixture POST"}, 400)
        self.server.raw_posts.append(raw)
        kind = self.server.kind
        self.server.received_headers.append({k.lower(): v for k, v in self.headers.items()})
        if kind == "sidecar":
            self.server.calls.append(r)
            if self.headers.get("Authorization") != "Bearer " + TOKEN:
                return self.send({"error": "unauthorized"}, 401)
            if self.server.forward_endpoint is not None:
                # The schema-only witness taps the same actual CLI and its
                # raw trace, with the original request bytes and auth.
                assert self.path == "/decide"
                upstream = urllib.request.Request(self.server.forward_endpoint, data=raw,
                    headers={"Content-Type":"application/json", "Authorization":self.headers["Authorization"]})
                try:
                    response = OPEN_LOCAL.open(upstream, timeout=5)
                except urllib.error.HTTPError as error:
                    response = error
                with response:
                    body = response.read(MAX_TRACE_BYTES + 1)
                    assert len(body) <= MAX_TRACE_BYTES
                    caps = response.headers.get("X-LLMRouter-Capabilities")
                    if self.server.capture_forwarded:
                        self.server.forwarded_responses.append((response.code, caps, fixture_json(body)))
                    return self.send_raw(body, response.code, {"X-LLMRouter-Capabilities":caps} if caps else {})
            prompt = r["messages"][-1]["content"]
            chosen = "backend-b" if prompt == "denied" else "backend-a"
            decision = {"backend_id": chosen, "model_id": "class-" + chosen[-1], "error": None}
            proof = {"X-LLMRouter-Capabilities": "allowed_pairs_v1"}
            if prompt == "missing-proof": proof = {}
            if prompt == "mismatched-pair": decision["backend_id"] = "backend-b"
            return self.send(decision, code=503 if prompt == "bad-status-proof" else 200, headers=proof)
        if not self.path.endswith("/chat/completions"):
            return self.send({"error": "unexpected path"}, 404)
        self.server.calls.append(r)
        if self.headers.get("Authorization") != "Bearer " + PROVIDER_KEYS[kind] or r.get("model") != MODEL:
            self.server.provider_statuses.append(401)
            return self.send({"error": {"message": "wrong synthetic target or credential", "type": "authentication_error"}}, 401)
        prompt = r["messages"][-1]["content"]
        if kind == "mock-a" and prompt == "fallback":
            self.server.provider_statuses.append(503)
            return self.send({"error": {"message": "synthetic upstream unavailable", "type": "server_error", "code": "server_error"}}, 503)
        self.server.provider_statuses.append(200)
        if r.get("stream"):
            events = [
                {"id":"mock","object":"chat.completion.chunk","created":1,"model":MODEL,"choices":[{"index":0,"delta":{"role":"assistant","content":kind},"finish_reason":None}]},
                {"id":"mock","object":"chat.completion.chunk","created":1,"model":MODEL,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]},
            ]
            data = ("".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data); self.wfile.flush()
            return
        return self.send({"id":"mock","object":"chat.completion","created":1,"model":MODEL,"choices":[{"index":0,"message":{"role":"assistant","content":kind},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}})

@contextlib.contextmanager
def mock(kind, forward_endpoint=None, *, capture_forwarded=False):
    if forward_endpoint is not None:
        # Fixture creates the actual CLI endpoint; no client-selected target.
        from urllib.parse import urlsplit
        parsed = urlsplit(forward_endpoint)
        assert (kind == "sidecar" and parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
                and parsed.port and parsed.path == "/decide" and not parsed.query
                and not parsed.fragment and not parsed.username and not parsed.password)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.kind, srv.calls, srv.received_headers, srv.provider_statuses = kind, [], [], []
    srv.post_arrivals, srv.get_arrivals, srv.raw_posts, srv.forward_endpoint = 0, 0, [], forward_endpoint
    srv.capture_forwarded, srv.forwarded_responses = capture_forwarded, []
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    try: yield srv
    finally: srv.shutdown(); srv.server_close(); t.join()

def url(srv):
    return f"http://127.0.0.1:{srv.server_port}"

def provider(srv):
    kind = srv.kind
    return {
        "keys": [{"name":kind+"-test-key", "id":kind+"-key", "value":PROVIDER_KEYS[kind], "models":[MODEL], "weight":1.0}],
        "network_config":{"base_url":url(srv),"default_request_timeout_in_seconds":5,"max_retries":0,"allow_private_network":True},
        "custom_provider_config":{"base_provider_type":"openai","allowed_requests":{"list_models":True,"chat_completion":True,"chat_completion_stream":True}},
    }

def vk(value, name, providers):
    return {"id":name,"value":value,"name":name,"is_active":True,
            "provider_configs":[{"provider":p,"allowed_models":[MODEL],"key_ids":[p+"-key"],"weight":1.0} for p in providers]}

def req(port, prompt, model="llmrouter-auto", key=VK_FULL, stream=False, session=None, metadata=False, params=None):
    messages = [{"role": "user", "content": prompt}] if isinstance(prompt, str) else prompt
    body = json.dumps({**(params or {}), "model": model, "messages": messages, "stream": stream}).encode()
    return req_raw(port, body, key=key, session=session, metadata=metadata)

def req_raw(port, body, key=VK_FULL, session=None, metadata=False):
    headers = {"Content-Type": "application/json"}
    if key is not None: headers["x-bf-vk"] = key
    if session is not None: headers["x-bf-session-id"] = session
    r = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=body, headers=headers)
    def result(resp):
        data = resp.read(MAX_TRACE_BYTES + 1)
        if len(data) > MAX_TRACE_BYTES:
            raise RuntimeError("oversized synthetic gateway response")
        response = (resp.code, data.decode())
        if metadata: response += ({k.lower(): v for k, v in resp.headers.items()},)
        return response
    try:
        with OPEN_LOCAL.open(r, timeout=12) as resp: return result(resp)
    except urllib.error.HTTPError as e:
        with e: return result(e)


@contextlib.contextmanager
def actual_cli(root, fleet_path=None, expected_counts=(1, 2)):
    """Run the repository's actual Python CLI with an explicit synthetic fleet."""
    fleet_path = fleet_path if fleet_path is not None else HERE / "fixtures" / "local-fleet.json"
    trace = root / "cli-decisions.jsonl"
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update({"HOME": str(root), "TMPDIR": str(root), "PYTHONDONTWRITEBYTECODE":"1",
                "PYTHONUTF8":"1", "PYTHONPATH":str(ROOT / "llmrouter" / "src")})
    with (root / "cli.log").open("w+") as log:
        child = subprocess.Popen([
            sys.executable, "-B", "-m", "llmrouter", "serve", "--host", "127.0.0.1",
            "--port", str(port), "--token", TOKEN, "--fleet-config",
            str(fleet_path),
            "--trace", str(trace), "--trace-redact",
        ], cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        try:
            end = time.monotonic() + 20
            while time.monotonic() < end:
                if child.poll() is not None:
                    raise RuntimeError("actual CLI exited before readiness")
                health = urllib.request.Request(base + "/healthz", headers={"Authorization": "Bearer " + TOKEN})
                try:
                    with OPEN_LOCAL.open(health, timeout=.5) as resp:
                        data = json.loads(resp.read(16384))
                        assert data["ok"] is True and data["engine"] == "llmrouter"
                        assert (data["models"], data["backends"]) == expected_counts
                        assert "allowed_pairs_v1" in data["capabilities"]
                        break
                except (OSError, TimeoutError):
                    time.sleep(.1)
            else:
                raise RuntimeError("actual configured CLI startup timed out")
            # Authentication is real. An unauthenticated diagnostic cannot
            # declare readiness or obtain the configuration.
            try:
                with OPEN_LOCAL.open(base + "/healthz", timeout=1):
                    raise AssertionError("CLI healthz answered without bearer authorization")
            except urllib.error.HTTPError as e:
                assert e.code == 401, e.code
                e.close()
            print("actual configured Python CLI authenticated health + exact pair capability: PASS")
            yield base + "/decide", trace
        except BaseException:
            log.flush()
            log.seek(0)
            print("CLI synthetic diagnostics:", log.read()[-4000:])
            raise
        finally:
            child.terminate()
            try: child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)

def decision_rows(trace):
    if not trace.exists():
        return []
    assert trace.stat().st_size <= MAX_TRACE_BYTES
    return [row for line in trace.read_text(encoding="utf-8").splitlines()
            if (row := json.loads(line)).get("event") == "decision"]

def real_cli_checks(port, trace, a, b):
    # This test deliberately configures the same symbolic model on the two
    # backends. A is much cheaper. Only B is eligible for the restricted VK,
    # so a model-only allowlist cannot enforce the actual backend boundary.
    system = (CLI_MARKER + " stable system prefix ") * 32
    messages = [{"role": "system", "content": system}, {"role": "user", "content": CLI_MARKER + " turn one"}]
    for index in range(2):
        status, body, headers = req(port, messages, key=VK_B_ONLY, session=CLI_SESSION, metadata=True)
        assert status == 200, (status, body)
        assert json.loads(body)["choices"][0]["message"]["content"] == "mock-b"
        assert headers.get("x-bifrost-routing-info-provider") == "mock-b"
        assert headers.get("x-bifrost-routing-info-model") == MODEL
        assert len(a.calls) == 0 and len(b.calls) == index + 1
        assert b.calls[-1]["model"] == MODEL
        assert b.received_headers[-1].get("authorization") == "Bearer " + PROVIDER_KEYS["mock-b"]
        assert TOKEN not in json.dumps(b.received_headers[-1])
        rows = decision_rows(trace)
        assert len(rows) == index + 1
        assert (rows[-1]["model_id"], rows[-1]["backend_id"]) == ("fixture-chat", "backend-b")
        if index == 0:
            messages = messages + [{"role":"assistant", "content":"mock-b"},
                                   {"role":"user", "content":CLI_MARKER + " turn two"}]
    rows = decision_rows(trace)
    assert rows[0]["session_key"] == rows[1]["session_key"]
    assert rows[0]["request_id"] != rows[1]["request_id"]
    print("real CLI -> native Bifrost -> restricted backend B for both turns; cheaper denied A zero dispatch: PASS")
    # A direct allowed model request still bypasses router selection entirely.
    status, body, headers = req(port, "explicit", model="mock-b/" + MODEL, key=VK_B_ONLY, metadata=True)
    assert status == 200 and json.loads(body)["choices"][0]["message"]["content"] == "mock-b", (status, body)
    assert headers.get("x-bifrost-routing-info-provider") == "mock-b"
    assert len(a.calls) == 0 and len(b.calls) == 3 and len(decision_rows(trace)) == 2
    print("real CLI trace unchanged by explicit allowed model bypass: PASS")

    # Fresh full grant and session: cheaper backend A is selected by the actual
    # CLI, A returns a synthetic 503; Bifrost's configured fallback serves B.
    # Unlike the trace's recommendation, HTTP fixture records prove dispatch.
    status, body, headers = req(port, "fallback", session="synthetic-full-fallback", metadata=True)
    assert status == 200 and json.loads(body)["choices"][0]["message"]["content"] == "mock-b", (status, body)
    assert headers.get("x-bifrost-routing-info-provider") == "mock-b"
    assert headers.get("x-bifrost-routing-info-is-fallback", "").lower() == "true"
    assert len(a.calls) == 1 and len(b.calls) == 4
    assert a.provider_statuses == [503] and b.provider_statuses == [200] * 4
    assert a.calls[-1]["messages"][-1]["content"] == "fallback"
    assert b.calls[-1]["messages"][-1]["content"] == "fallback"
    assert a.received_headers[-1].get("authorization") == "Bearer " + PROVIDER_KEYS["mock-a"]
    assert b.received_headers[-1].get("authorization") == "Bearer " + PROVIDER_KEYS["mock-b"]
    rows = decision_rows(trace)
    assert len(rows) == 3
    assert [(row["model_id"], row["backend_id"]) for row in rows] == [
        ("fixture-chat", "backend-b"), ("fixture-chat", "backend-b"), ("fixture-chat", "backend-a")]
    assert rows[2]["session_key"] != rows[0]["session_key"]
    assert len({row["request_id"] for row in rows}) == 3
    raw = trace.read_text(encoding="utf-8")
    for marker in (CLI_MARKER, CLI_SESSION, TOKEN, VK_FULL, VK_B_ONLY, *PROVIDER_KEYS.values()):
        assert marker not in raw, "raw synthetic marker unexpectedly persisted"
    print("real CLI planned A, actual Bifrost-controlled 503 fallback served B; redacted correlated trace: PASS")

def structured_schema_checks(port, trace, host_log, side, a, b):
    """Existing text-only alias and explicit native schema bypass, no opt-in."""
    def counts():
        return side.post_arrivals, a.post_arrivals, b.post_arrivals

    def bounded_bytes(path):
        with path.open("rb") as stream:
            raw = stream.read(MAX_TRACE_BYTES + 1)
        assert len(raw) <= MAX_TRACE_BYTES, "oversized fixture diagnostic"
        return raw

    # Actual text decision control proves the tap, real CLI trace and
    # authenticated provider counters are live before testing no-dispatch.
    status, body = req(port, "synthetic text control", key=VK_B_ONLY)
    assert status == 200 and json.loads(body)["choices"][0]["message"]["content"] == "mock-b"
    assert counts() == (1, 0, 1)
    assert len(decision_rows(trace)) == 1
    assert side.calls[0]["constraints"]["allowed_pairs"] == [{"model_id":"fixture-chat","backend_id":"backend-b"}]
    prior = counts()
    prior_side_gets = side.get_arrivals
    trace_before = bounded_bytes(trace)
    assert trace_before

    def body_for(model):
        return (b'{"model":' + json.dumps(model).encode("ascii") +
                b',"messages":[{"role":"user","content":"synthetic schema transport check"}],'
                b'"stream":false,"response_format":' + FORMAT_RAW + b'}')

    alias_body = body_for("llmrouter-auto")
    fixture_json(alias_body)
    log_before = bounded_bytes(host_log)
    status, denial = req_raw(port, alias_body, key=VK_B_ONLY)
    # In this exact fixed configuration, the advisory PreRequestHook
    # leaves the virtual alias unresolved; the pinned host returns 400
    # before any provider worker. Prove the *reason*, not just a generic
    # failure, using the new warning plus the admitted controls.
    assert status == 400, (status, denial)
    assert fixture_json(denial)["error"]["message"] == (
        "could not auto resolve a provider for the request, please specify a provider explicitly")
    log_after = bounded_bytes(host_log)
    assert log_after.startswith(log_before)
    assert (b"error in PreRequestHook for plugin llmrouter: llmrouter-auto does not select models "
            b"for this response format; use an explicit provider/model") in log_after[len(log_before):]
    assert counts() == prior and side.get_arrivals == prior_side_gets
    assert bounded_bytes(trace) == trace_before

    direct_body = body_for("mock-b/" + MODEL)
    direct_obj = fixture_json(direct_body)
    path = ("response_format", "json_schema", "schema")
    assert raw_member(direct_body, path) == SCHEMA_RAW
    status, body, headers = req_raw(port, direct_body, key=VK_B_ONLY, metadata=True)
    assert status == 200 and json.loads(body)["choices"][0]["message"]["content"] == "mock-b"
    assert headers.get("x-bifrost-routing-info-provider") == "mock-b"
    assert headers.get("x-bifrost-routing-info-is-fallback", "").lower() != "true"
    assert counts() == (prior[0], prior[1], prior[2] + 1)
    assert side.get_arrivals == prior_side_gets
    assert b.provider_statuses == [200, 200]
    assert b.received_headers[-1].get("authorization") == "Bearer " + PROVIDER_KEYS["mock-b"]
    provider_raw = b.raw_posts[-1]
    assert raw_member(provider_raw, path) == raw_member(direct_body, path)
    provider_obj = fixture_json(provider_raw)
    fmt = provider_obj["response_format"]
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["name"] == "fixture" and fmt["json_schema"]["strict"] is True
    assert provider_obj["messages"] == direct_obj["messages"]
    assert SCHEMA_MARKER.encode("ascii") in provider_raw
    assert all(SCHEMA_MARKER.encode("ascii") not in raw for raw in side.raw_posts)
    trace_after = bounded_bytes(trace)
    assert SCHEMA_MARKER.encode("ascii") not in trace_after
    assert trace_after == trace_before
    print("real CLI tap: alias schema denied before sidecar or inference POST; explicit native host + "
          "OpenAI-base route preserved raw schema bytes/order/number lexemes; one inference POST; "
          "schema marker absent from sidecar tap and redacted trace: PASS")


def load_golden_text_fixture():
    # Only the optional golden phase imports the shared fixture loader.
    original_path = sys.path[:]
    try:
        sys.path.insert(0, str(HERE.parent / "fixtures"))
        from text_chat_golden import load
        return load()
    finally:
        sys.path[:] = original_path


def golden_text_checks(port, trace, host_log, side, a, b, fixture):
    """Same real recommendation and native dispatch, for one shared text fixture."""
    request = fixture["request"]
    messages = request["messages"]
    marker = "golden-private-marker"
    assert marker in messages[0]["content"]
    params = {"temperature": request["temperature"], "max_tokens": request["max_tokens"]}
    expected = fixture["expected_pair"]

    def counts():
        return side.post_arrivals, a.post_arrivals, b.post_arrivals, len(decision_rows(trace)), len(side.forwarded_responses)

    def pairs(rows):
        return {(row["model_id"], row["backend_id"]) for row in rows}

    def bounded_bytes(path):
        with path.open("rb") as stream:
            raw = stream.read(MAX_TRACE_BYTES + 1)
        assert len(raw) <= MAX_TRACE_BYTES, "oversized synthetic diagnostic"
        return raw

    def assert_absent(value, forbidden):
        # Check decoded string values and keys, including nested lists/objects.
        # Also search escaped string variants for a synthetic body embedded
        # as a JSON string; this is a fixture-marker test, not a redactor.
        terms = set(forbidden)
        terms.update(json.dumps(term, ensure_ascii=ascii_only)[1:-1]
                     for term in forbidden for ascii_only in (True, False))
        pending = [value]
        while pending:
            current = pending.pop()
            if isinstance(current, str):
                assert not any(term in current for term in terms), "synthetic marker reached wrong boundary"
            elif isinstance(current, dict):
                pending.extend(current.keys())
                pending.extend(current.values())
            elif isinstance(current, list):
                pending.extend(current)

    ids = set()
    # The full grant is the portable case. The A-only grant is a separate
    # native Bifrost negative-eligibility control, not a common auth contract.
    for index, (key, allowed) in enumerate(((VK_FULL, fixture["allowed_pairs"]), (VK_LIMITED, [expected]))):
        before = counts()
        session = "golden-synthetic-session-" + str(index)
        status, reply, headers = req(port, messages, key=key,
                                     session=session,
                                     stream=request["stream"], metadata=True, params=params)
        assert status == 200, (status, reply)
        assert tuple(x - y for x, y in zip(counts(), before)) == (1, 1, 0, 1, 1)
        tap = fixture_json(side.raw_posts[-1])
        assert tap["messages"] == messages
        # These generation controls belong to native execution, not the
        # router's current projected text decision input.
        assert all(name not in tap for name in ("temperature", "max_tokens", "max_completion_tokens", "stream"))
        sent_pairs = tap["constraints"]["allowed_pairs"]
        assert len(sent_pairs) == len(allowed) and pairs(sent_pairs) == pairs(allowed)
        allowed_models = tap["constraints"]["allowed_models"]
        assert len(allowed_models) == len(allowed) and set(allowed_models) == {p["model_id"] for p in allowed}
        tap_headers = side.received_headers[-1]
        assert tap_headers.get("authorization") == "Bearer " + TOKEN
        assert_absent(tap, (TOKEN, VK_FULL, VK_LIMITED, VK_B_ONLY, session, *PROVIDER_KEYS.values()))
        assert_absent(tap_headers, (VK_FULL, VK_LIMITED, VK_B_ONLY, session, *PROVIDER_KEYS.values()))
        assert not any(name in tap_headers for name in ("x-bf-vk", "x-bf-session-id"))

        # The returned pair and capability proof belong to the *same* actual
        # forwarded /decide response, not a separate direct core request.
        code, proof, selected = side.forwarded_responses[-1]
        assert code == 200 and "allowed_pairs_v1" in [v.strip() for v in (proof or "").split(",")]
        assert selected["error"] is None and {k: selected[k] for k in expected} == expected
        row = decision_rows(trace)[-1]
        assert {k: row[k] for k in expected} == expected
        assert row["request_id"] and row["request_id"] == tap["request_id"]
        assert row["request_id"] not in ids
        ids.add(row["request_id"])

        # Native OpenAI-base conversion is allowed to map the token-cap field
        # name; this pinned fixture expects its precise semantic value.
        received = fixture_json(a.raw_posts[-1])
        assert received["messages"] == messages
        assert received["model"] == MODEL and received["temperature"] == params["temperature"]
        assert received["max_completion_tokens"] == params["max_tokens"] and "max_tokens" not in received
        assert received.get("stream", False) is False
        provider_headers = a.received_headers[-1]
        assert a.provider_statuses[-1] == 200 and provider_headers.get("authorization") == (
            "Bearer " + PROVIDER_KEYS["mock-a"])
        assert_absent(provider_headers, (TOKEN,))
        assert_absent(received, (TOKEN,))
        assert headers.get("x-bifrost-routing-info-provider") == "mock-a"
        assert headers.get("x-bifrost-routing-info-model") == MODEL
        assert headers.get("x-bifrost-routing-info-is-fallback", "").lower() != "true"
        assert fixture_json(reply)["choices"][0]["message"]["content"] == "mock-a"
        assert b.post_arrivals == 0 and b.calls == []
        trace_bytes = bounded_bytes(trace)
        forbidden = (marker, TOKEN, VK_FULL, VK_LIMITED, VK_B_ONLY, session, *PROVIDER_KEYS.values(),
                     *(m["content"] for m in messages))
        assert all(term.encode("utf-8") not in trace_bytes for term in forbidden)
        for line in trace_bytes.splitlines():
            assert_absent(fixture_json(line), forbidden)
    print("portable text golden: full/A-only grant, same response selection, exact messages/controls and one provider POST each: PASS")

    before = counts()
    prior_gets = side.get_arrivals
    trace_before = bounded_bytes(trace)
    log_before = bounded_bytes(host_log)
    status, denial = req(port, messages, key=VK_FULL, session="golden-unsupported",
                         params={**params, "tools": [fixture["unsupported_tool"]]})
    assert status == 400, (status, denial)
    assert fixture_json(denial)["error"]["message"] == (
        "could not auto resolve a provider for the request, please specify a provider explicitly")
    after = bounded_bytes(host_log)
    assert after.startswith(log_before)
    assert (b"error in PreRequestHook for plugin llmrouter: llmrouter-auto does not select models "
            b"for tools or containers; use an explicit provider/model") in after[len(log_before):]
    assert counts() == before and side.get_arrivals == prior_gets and bounded_bytes(trace) == trace_before
    print("portable unsupported function-tool control: intended native 400, zero new decision or inference POSTs: PASS")


def smoke(binary, plugin, real_sidecar=False, structured_only=False, golden_text_only=False):
    assert not (structured_only and golden_text_only)
    assert real_sidecar or not (structured_only or golden_text_only)
    with contextlib.ExitStack() as stack:
        a = stack.enter_context(mock("mock-a"))
        b = stack.enter_context(mock("mock-b"))
        td = stack.enter_context(tempfile.TemporaryDirectory(prefix="bifrost-smoke-"))
        root = pathlib.Path(td)
        backend_a, backend_b = "backend-a", "backend-b"
        fixture = None
        if real_sidecar:
            if golden_text_only:
                fixture = load_golden_text_fixture()
                fleet_path = root / "golden-fleet.json"
                fleet_path.write_text(json.dumps(fixture["fleet"]), encoding="utf-8")
                endpoint, trace = stack.enter_context(actual_cli(root, fleet_path, (2, 2)))
                chosen = fixture["expected_pair"]
                alternate = next(p for p in fixture["allowed_pairs"] if p != chosen)
                model_a, backend_a = chosen["model_id"], chosen["backend_id"]
                model_b, backend_b = alternate["model_id"], alternate["backend_id"]
            else:
                endpoint, trace = stack.enter_context(actual_cli(root))
                model_a = model_b = "fixture-chat"
            side = (stack.enter_context(mock("sidecar", forward_endpoint=endpoint, capture_forwarded=golden_text_only))
                    if structured_only or golden_text_only else None)
            if side is not None:
                endpoint = url(side) + "/decide"
        else:
            side = stack.enter_context(mock("sidecar"))
            endpoint, trace = url(side) + "/decide", None
            model_a, model_b = "class-a", "class-b"
        pricing=root/"pricing.json"; pricing.write_text(json.dumps({MODEL:{"provider":"openai","base_model":MODEL,"mode":"chat","input_cost_per_token":1e-6,"output_cost_per_token":1e-6,"max_input_tokens":8192,"max_output_tokens":4096}}))
        params=root/"params.json"; params.write_text("{}")
        mcp=root/"mcp-library.json"; mcp.write_text("[]")
        config={"version":2,
          "client":{"disable_content_logging":True,"enable_logging":False,"enforce_auth_on_inference":True,"allow_direct_keys":False},
          "config_store":{"enabled":True,"type":"sqlite","config":{"path":str(root/"config.db")}},
          "framework":{"pricing":{"pricing_url":pricing.as_uri(),"model_parameters_url":params.as_uri(),"mcp_library_url":mcp.as_uri(),"pricing_sync_interval":86400}},
          "providers":{"mock-a":provider(a),"mock-b":provider(b)},
          "governance":{"auth_config":{"is_enabled":False},"virtual_keys":[vk(VK_FULL,"smoke-full",["mock-a","mock-b"]),vk(VK_LIMITED,"smoke-limited",["mock-a"])] + ([vk(VK_B_ONLY,"smoke-b-only",["mock-b"])] if real_sidecar else []),
             "routing_rules":[{"id":"local-fallback","name":"Mock fallback","enabled":True,"cel_expression":"provider == 'mock-a' && model == '"+MODEL+"'","targets":[{"provider":"mock-a","model":MODEL,"weight":1.0}],"fallbacks":["mock-b/"+MODEL],"scope":"global","priority":0}]},
          "plugins":[{"name":"telemetry","enabled":False},{"name":"llmrouter","enabled":True,"path":str(plugin),"placement":"builtin","order":4,"config":{"endpoint":endpoint,"token_env":"LLMROUTER_TOKEN","identity_key_env":"LLMROUTER_ID_KEY","require_exact_pairs":True,"timeout_ms":3000,"deployments":[{"backend_id":backend_a,"model_id":model_a,"provider":"mock-a","model":MODEL},{"backend_id":backend_b,"model_id":model_b,"provider":"mock-b","model":MODEL}]}}]
        }
        if structured_only or golden_text_only:
            # Separate fixed-config tests: exactly one key/endpoint per
            # provider, retry=0, no configured native fallback/cache routing.
            config["governance"]["routing_rules"] = []
            config["plugins"].append({"name":"semantic_cache","enabled":False})
        (root/"config.json").write_text(json.dumps(config))
        with socket.socket() as s: s.bind(("127.0.0.1",0)); port=s.getsockname()[1]
        env={"PATH":os.environ.get("PATH","/usr/bin:/bin"),"HOME":td,"TMPDIR":td,"LLMROUTER_TOKEN":TOKEN,"LLMROUTER_ID_KEY":base64.b64encode(b"synthetic-test-only-identity-key").decode()}
        with (root/"host.log").open("w+") as log:
            child=subprocess.Popen([str(binary),"-host","127.0.0.1","-port",str(port),"-app-dir",td],stdout=log,stderr=subprocess.STDOUT,env=env)
            try:
                end=time.monotonic()+35
                while time.monotonic()<end:
                    if child.poll() is not None: raise RuntimeError("Bifrost process exited")
                    try:
                        with OPEN_LOCAL.open(f"http://127.0.0.1:{port}/health",timeout=1): break
                    except urllib.error.HTTPError: time.sleep(.2)
                    except (OSError,TimeoutError): time.sleep(.2)
                else: raise RuntimeError("Bifrost startup timed out")
                if structured_only or golden_text_only:
                    config_before = (root/"config.json").read_bytes()
                    if golden_text_only:
                        golden_text_checks(port, trace, root/"host.log", side, a, b, fixture)
                    else:
                        structured_schema_checks(port, trace, root/"host.log", side, a, b)
                    assert (root/"config.json").read_bytes() == config_before
                    return
                if real_sidecar:
                    real_cli_checks(port, trace, a, b)
                    return
                # Route, explicit bypass, streaming, unauthorized pair, and native fallback.
                status,text=req(port,"normal")
                assert status==200 and "mock-a" in text,(status,text)
                assert len(side.calls)==1 and len(a.calls)==1 and len(b.calls)==0
                assert side.calls[0]["constraints"]["allowed_pairs"]==[{"model_id":"class-a","backend_id":"backend-a"},{"model_id":"class-b","backend_id":"backend-b"}]
                assert side.received_headers[0].get("authorization") == "Bearer " + TOKEN
                assert "x-bf-vk" not in side.received_headers[0]
                assert not any(v in json.dumps(side.received_headers[0]) for v in PROVIDER_KEYS.values())
                assert a.received_headers[-1].get("authorization") == "Bearer " + PROVIDER_KEYS["mock-a"]
                assert TOKEN not in json.dumps(a.received_headers[-1])
                print("alias -> mock-a, negotiated exact pairs and isolated credentials: PASS")
                status,text=req(port,"explicit",model="mock-b/"+MODEL)
                assert status==200 and "mock-b" in text,(status,text)
                assert len(side.calls)==1 and len(b.calls)==1
                print("explicit model bypasses sidecar: PASS")
                # The public OpenAI-compatible HTTP endpoint normalizes this option
                # into ChatParameters. Only an explicit model may use it.
                fmt = {"type": "json_object"}
                counts = (len(side.calls), len(a.calls), len(b.calls))
                status, text = req(port, "Return a JSON object.", params={"response_format": fmt})
                assert status >= 400 and (len(side.calls), len(a.calls), len(b.calls)) == counts, (status, text)
                status, text = req(port, "Return a JSON object.", model="mock-b/" + MODEL, params={"response_format": fmt})
                assert status == 200 and len(side.calls) == counts[0] and len(b.calls) == counts[2] + 1, (status, text)
                assert b.calls[-1]["response_format"] == fmt
                print("structured output: alias declined before selection; explicit model retains format: PASS")
                status,text=req(port,"stream",stream=True)
                assert status==200 and "mock-a" in text and "[DONE]" in text,(status,text)
                print("native streaming: PASS")
                before=len(a.calls)+len(b.calls)
                status,text=req(port,"denied",key=VK_LIMITED)
                assert status>=400 and len(a.calls)+len(b.calls)==before,(status,text)
                assert side.calls[-1]["constraints"]["allowed_pairs"]==[{"model_id":"class-a","backend_id":"backend-a"}]
                print("denied pair, actual virtual-key eligibility, zero upstream calls: PASS")
                for prompt in ("missing-proof", "mismatched-pair", "bad-status-proof"):
                    before = len(a.calls) + len(b.calls)
                    before_side = len(side.calls)
                    status, text = req(port, prompt)
                    assert status >= 400 and len(a.calls) + len(b.calls) == before, (prompt, status, text)
                    assert len(side.calls) == before_side + 1, prompt
                print("missing proof, mismatched pair, valid proof with HTTP 503: PASS (zero upstream calls)")
                for key in (None, "sk-bf-invalid-synthetic"):
                    before = len(a.calls) + len(b.calls)
                    before_side = len(side.calls)
                    status, text = req(port, "unauthenticated", key=key)
                    assert status >= 400 and len(a.calls) + len(b.calls) == before and len(side.calls) == before_side, (status, text)
                print("missing and unknown virtual keys: PASS (zero sidecar/upstream calls)")
                before_a,before_b=len(a.calls),len(b.calls)
                status,text=req(port,"fallback")
                assert status==200 and "mock-b" in text,(status,text)
                assert len(a.calls)>before_a and len(b.calls)>before_b
                print("gateway-controlled fallback: PASS")
            except BaseException:
                log.flush();log.seek(0)
                # This is an isolated synthetic-only harness; there are no real secrets or prompts.
                print("Host diagnostics:",log.read()[-10000:])
                raise
            finally:
                child.terminate()
                try:child.wait(timeout=5)
                except subprocess.TimeoutExpired: child.kill(); child.wait()

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--bifrost",required=True,type=lambda p:pathlib.Path(p).resolve())
    p.add_argument("--plugin",required=True,type=lambda p:pathlib.Path(p).resolve())
    p.add_argument("--golden-text-only", action="store_true", help="run only the shared portable text-chat witness")
    args=p.parse_args()
    if args.golden_text_only:
        smoke(args.bifrost, args.plugin, real_sidecar=True, golden_text_only=True)
    else:
        smoke(args.bifrost, args.plugin)
        smoke(args.bifrost, args.plugin, real_sidecar=True)
        smoke(args.bifrost, args.plugin, real_sidecar=True, structured_only=True)
