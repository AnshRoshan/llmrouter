"""Opt-in synthetic shared text witness for the existing pinned native host.

Run only in the isolated loopback namespace used by hosted smoke CI.
No live provider credentials, new gateway config, or final acknowledgments.
"""
from __future__ import annotations

import argparse
import contextlib
import http.server
import hashlib
import json
import math
import pathlib
import re
import sys
import tempfile
import urllib.error
import urllib.request
import uuid

import smoke
from llmrouter.serve import build_router, create_server

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "fixtures"))
from text_chat_golden import load  # noqa: E402

MAX_BYTES = 1 << 20
MAX_POSTS = 8
MARKER = "golden-private-marker"
CLIENT_HEADERS = ("x-api-key", "cookie", "x-tenant-id", "x-provider-api-key",
                  "x-bf-direct-key", "x-llmrouter-capabilities")


def bounded_read(stream):
    raw = stream.read(MAX_BYTES + 1)
    smoke.ensure(0 < len(raw) <= MAX_BYTES, "synthetic response/trace byte limit")
    return raw


def strict_json(raw):
    """Reject duplicate decoded keys, invalid UTF-8 and nonfinite values."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("synthetic JSON byte limit")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate decoded fixture field")
            result[key] = value
        return result

    def finite(value):
        if len(value) > 64 or not math.isfinite(result := float(value)):
            raise ValueError("invalid synthetic numeric value")
        return result

    def integer(value):
        if len(value) > 20:
            raise ValueError("synthetic integer limit")
        return int(value)

    def invalid(_):
        raise ValueError("nonfinite synthetic value")

    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                            parse_float=finite, parse_int=integer, parse_constant=invalid)
        # Explicit depth/scalar limits keep the result bounded even on Python
        # versions with a larger decoder recursion limit.
        pending = [(result, 0)]
        while pending:
            value, depth = pending.pop()
            if depth > 64:
                raise ValueError("synthetic JSON depth limit")
            if isinstance(value, str):
                value.encode("utf-8")
            elif isinstance(value, dict):
                pending.extend((item, depth + 1) for item in value.keys())
                pending.extend((item, depth + 1) for item in value.values())
            elif isinstance(value, list):
                pending.extend((item, depth + 1) for item in value)
        return result
    except (UnicodeError, RecursionError):
        raise ValueError("invalid synthetic JSON") from None


def header_pairs(headers):
    # Retain *every* normalized header occurrence, not a last-value mapping.
    return [(name.lower(), value) for name, value in headers.raw_items()]


def single_header(headers, name, *, required=True):
    values = [value for key, value in headers if key.lower() == name.lower()]
    if len(values) > 1 or (required and len(values) != 1):
        raise ValueError("missing or duplicate singleton synthetic header")
    return values[0] if values else None


def marker_terms(values):
    return tuple(sorted({variant for text in values for variant in (
        text, json.dumps(text, ensure_ascii=True)[1:-1],
        json.dumps(text, ensure_ascii=False)[1:-1])}, key=lambda x: (-len(x), x)))


def assert_absent(value, markers):
    """Known fixture marker checks, not a general-purpose redactor."""
    terms = marker_terms(markers)
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, str):
            smoke.ensure(not any(term in current for term in terms),
                         "synthetic marker reached wrong boundary")
        elif isinstance(current, dict):
            pending.extend(current.keys())
            pending.extend(current.values())
        elif isinstance(current, (list, tuple)):
            pending.extend(current)


def require_no_headers(headers, names):
    smoke.ensure(not any(key.lower() in names for key, _ in headers), "client-only header reached wrong boundary")


def prompt_markers(request):
    return (MARKER, *(message["content"] for message in request["messages"]))


def credential_markers():
    return (*smoke.KEYS.values(), smoke.HEADER_MARKER, smoke.PROMPT_MARKER)


def verify_request_privacy(payload, headers, request, auth_key):
    # The matching messages are the only allowed prompt-bearing field. The
    # exact singleton Authorization value is the only allowed credential.
    smoke.ensure(single_header(headers, "authorization") == "Bearer " + smoke.KEYS[auth_key],
                 "wrong synthetic request credential")
    private = credential_markers()
    forbidden = (*private, *prompt_markers(request))
    assert_absent(payload["messages"], private)
    assert_absent({key: value for key, value in payload.items() if key != "messages"}, forbidden)
    assert_absent([(key, value) for key, value in headers if key.lower() != "authorization"], forbidden)
    require_no_headers(headers, CLIENT_HEADERS)


def verify_generation(payload, request):
    cap_fields = [key for key in ("max_tokens", "max_completion_tokens") if key in payload]
    smoke.ensure(len(cap_fields) == 1 and type(payload[cap_fields[0]]) is int
                 and payload[cap_fields[0]] == request["max_tokens"], "wrong/ambiguous native token cap")
    smoke.ensure(type(payload.get("temperature")) in (int, float)
                 and payload["temperature"] == request["temperature"], "wrong native temperature")
    smoke.ensure(payload.get("stream", False) is False, "unexpected native stream")
    return cap_fields[0]  # observe the actual converter's name, do not assume it


def uuid_text(value):
    if type(value) is not str:
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def verify_projection(payload, headers, fixture):
    smoke.ensure(type(payload) is dict and set(payload) == {"messages", "session_id", "request_id", "constraints"},
                 "unexpected native decision projection")
    smoke.ensure(payload["messages"] == fixture["request"]["messages"], "changed decision messages")
    smoke.ensure(payload["constraints"] == {
        "allowed_models": [pair["model_id"] for pair in fixture["allowed_pairs"]],
        "allowed_pairs": fixture["allowed_pairs"],
    }, "wrong native exact eligibility")
    smoke.ensure(uuid_text(payload["session_id"]) and uuid_text(payload["request_id"])
                 and payload["session_id"] != payload["request_id"], "wrong native opaque IDs")
    verify_request_privacy(payload, headers, fixture["request"], "LLMROUTER_TOKEN")


def verify_selection(status, headers, body, fixture):
    proof = single_header(headers, "x-llmrouter-capabilities")
    smoke.ensure(status == 200 and "allowed_pairs_v1" in [p.strip() for p in proof.split(",")]
                 and type(body) is dict and body.get("error") is None
                 and {name: body.get(name) for name in fixture["expected_pair"]} == fixture["expected_pair"],
                 "actual same-response selection/proof mismatch")
    forbidden = (*credential_markers(), *prompt_markers(fixture["request"]))
    assert_absent(body, forbidden)
    assert_absent(headers, forbidden)


def verify_provider(payload, headers, request):
    smoke.ensure(payload["model"] == "mock-model-a" and payload["messages"] == request["messages"],
                 "wrong mapped provider model/messages")
    cap_field = verify_generation(payload, request)
    verify_request_privacy(payload, headers, request, "PROVIDER_A_KEY")
    return cap_field


class Capture(smoke.Mock):
    """Bounded tap and providers; count POST arrivals before JSON validation."""

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def send_bytes(self, data, status=200, content_type="text/plain", headers=None):
        if self.command == "POST":
            self.server.post_statuses.append(status)
        return super().send_bytes(data, status, content_type, headers)

    def do_POST(self):
        srv = self.server
        srv.post_arrivals += 1
        if srv.post_arrivals > MAX_POSTS:
            return self.send_json({"error": "synthetic POST limit"}, 429)
        try:
            headers = header_pairs(self.headers)
            length = single_header(headers, "content-length")
            if not re.fullmatch(r"[0-9]{1,7}", length) or not 0 < int(length) <= MAX_BYTES:
                raise ValueError("synthetic request byte limit")
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                raise ValueError("truncated synthetic request")
            payload = strict_json(raw)
            if type(payload) is not dict:
                raise ValueError("expected synthetic object")
            auth = single_header(headers, "authorization")
            srv.captured.append((self.path, headers, payload))
            if srv.kind != "tap":
                return self.mock_provider(payload, auth)
            if self.path != "/decide" or auth != "Bearer " + smoke.KEYS["LLMROUTER_TOKEN"]:
                return self.send_json({"error": "wrong synthetic callout target/auth"}, 401)
            # Only the local server constructed by this harness supplies the
            # destination. Forward original bytes and its exact response.
            upstream = urllib.request.Request(srv.forward_endpoint, data=raw,
                headers={"Content-Type": "application/json", "Authorization": auth})
            try:
                response = smoke.loopback_open(upstream, timeout=5)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                output = bounded_read(response)
                result_headers = header_pairs(response.headers)
                proof = single_header(result_headers, "x-llmrouter-capabilities", required=False)
                srv.forwarded.append((response.code, result_headers, strict_json(output)))
                return self.send_bytes(output, response.code, "application/json",
                    {"X-LLMRouter-Capabilities": proof} if proof is not None else {})
        except (ValueError, OSError, AssertionError):
            return self.send_json({"error": "invalid bounded synthetic request/response"}, 400)


@contextlib.contextmanager
def capture(kind, actual=None):
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Capture) as srv:
        # Close waits for the bounded accepted handlers, so the post-shutdown
        # counter check cannot race a worker from a delayed native POST.
        srv.daemon_threads = False
        srv.kind = kind
        srv.post_arrivals, srv.captured, srv.forwarded, srv.post_statuses = 0, [], [], []
        srv.forward_endpoint = None if actual is None else smoke.url(actual) + "/decide"
        with smoke.running(srv):
            yield srv


def native_request(port, payload):
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + smoke.KEYS["AGENTGATEWAY_CLIENT_KEY"],
               **{name: smoke.HEADER_MARKER for name in CLIENT_HEADERS}}
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                                 data=json.dumps(payload).encode("utf-8"), headers=headers)
    try:
        resp = smoke.loopback_open(req, timeout=8)
    except urllib.error.HTTPError as error:
        resp = error
    with resp:
        return resp.code, bounded_read(resp)


def verify_trace(raw, fixture, tap):
    messages = fixture["request"]["messages"]
    markers = (*credential_markers(), *prompt_markers(fixture["request"]))
    # decision_fields records the first user text; TraceSink redacts that exact
    # UTF-8 scalar string to the leading 16 lowercase SHA-256 hex characters.
    first_user = next(m["content"] for m in messages if m["role"] == "user")
    expected_digest = hashlib.sha256(first_user.encode("utf-8")).hexdigest()[:16]
    smoke.ensure(all(term.encode("utf-8") not in raw for term in marker_terms(markers)),
                 "raw or escaped fixture marker in trace")
    rows = [strict_json(line) for line in raw.splitlines()]
    for row in rows:
        assert_absent(row, markers)
    smoke.ensure(len(rows) == 1 and rows[0]["event"] == "decision"
                 and rows[0]["request_id"] == tap["request_id"]
                 and rows[0]["session_key"] == "sid:" + tap["session_id"]
                 and rows[0]["text"] == expected_digest
                 and {field: rows[0][field] for field in fixture["expected_pair"]} == fixture["expected_pair"],
                 "actual decision trace correlation mismatch")


def verify_tool_decline(status, raw, before_counts, after_counts, before_trace, after_trace, fixture):
    # Existing pinned callout exclusion evaluates the false CEL `fail()` branch
    # before networking. The arity error maps to CalloutFailed/503, not a 4xx.
    smoke.ensure(status == 503, f"unexpected pinned native tool decline status={status}")
    response = strict_json(raw)
    smoke.ensure(response == {"error": {"message": "Virtual model llmrouter-auto callout failed",
                                       "type": "invalid_request_error", "code": "virtual_model_callout_failed"}},
                 "wrong pinned native tool decline response")
    assert_absent(response, (*credential_markers(), *prompt_markers(fixture["request"])))
    smoke.ensure(before_counts == (1, 1, 0, 1) and after_counts == before_counts
                 and after_trace == before_trace,
                 "pinned native tool decline reached decision/inference or changed trace")


def verify_tool_decline_log(logs):
    # Fresh disposable host, after shutdown: require the specific error on
    # this virtual alias/path, not an unrelated outage or any arbitrary 503.
    def field(line, item):
        return re.search(r"(?:^|\s)" + re.escape(item) + r"(?=$|\s)", line) is not None

    posts = [line for line in logs.splitlines() if all(field(line, term) for term in (
        "http.method=POST", "http.path=/v1/chat/completions", "http.status=503",
        "agw.ai.original_model=llmrouter-auto"))]
    smoke.ensure(len(posts) == 1 and field(posts[0], "reason=ModelRouting")
                 and field(posts[0], 'error="model router: virtual model llmrouter-auto callout failed: execution: Invalid argument count: expected 1, got 0"'),
                 "missing or ambiguous pinned native CEL tool decline diagnostic")


def golden(binary):
    fixture = load()
    smoke.ensure(fixture["allowed_pairs"] == smoke.EXPECTED_PAIRS
                 and fixture["expected_pair"] == smoke.EXPECTED_PAIRS[0]
                 and MARKER in fixture["request"]["messages"][0]["content"], "shared/static golden mapping changed")
    request = fixture["request"]
    ingress = {**request, "model": "llmrouter-auto"}
    log_markers = marker_terms((MARKER, *(m["content"] for m in request["messages"])))
    with tempfile.TemporaryDirectory(prefix="llmrouter-agentgateway-golden-") as tmp:
        root = pathlib.Path(tmp)
        fleet, trace = root / "fleet.json", root / "decisions.jsonl"
        fleet.write_text(json.dumps(fixture["fleet"]), encoding="utf-8")
        router = build_router(fleet_config_path=str(fleet), trace_path=str(trace), trace_redact=True)
        try:
            with smoke.running(create_server(router, host="127.0.0.1", port=0, token=smoke.KEYS["LLMROUTER_TOKEN"])) as actual, \
                    capture("tap", actual) as tap, capture("a") as a, capture("b") as b, \
                    smoke.gateway(binary, tap, a, b, extra_log_markers=log_markers,
                                  extra_log_check=verify_tool_decline_log) as port:
                def counts():
                    return tap.post_arrivals, a.post_arrivals, b.post_arrivals, len(tap.forwarded)

                smoke.ensure(counts() == (0, 0, 0, 0), "unexpected initial decision/inference POST")
                status, reply = native_request(port, ingress)
                smoke.ensure(status == 200 and counts() == (1, 1, 0, 1)
                             and tap.post_statuses == [200] and a.post_statuses == [200],
                             "expected one actual selection and one mapped inference POST")
                path, headers, projection = tap.captured[0]
                smoke.ensure(path == "/decide", "wrong actual decision path")
                verify_projection(projection, headers, fixture)
                verify_selection(*tap.forwarded[0], fixture)
                provider_path, provider_headers, provider_body = a.captured[0]
                smoke.ensure(provider_path == "/v1/chat/completions", "wrong actual provider path")
                cap_field = verify_provider(provider_body, provider_headers, request)
                answer = strict_json(reply)
                smoke.ensure(answer["model"] == "mock-model-a" and answer["choices"][0]["message"]["content"] == "provider-a",
                             "wrong synthetic native reply")
                assert_absent(answer, (*credential_markers(), *prompt_markers(request)))
                with trace.open("rb") as stream:
                    before = bounded_read(stream)
                verify_trace(before, fixture, projection)
                print(f"portable text golden: actual same-response exact pair, one A POST, native {cap_field}=37, ordered messages and opaque trace/privacy: PASS")
                before_counts = counts()
                status, denial = native_request(port, {**ingress, "tools": [fixture["unsupported_tool"]]})
                with trace.open("rb") as stream:
                    after = bounded_read(stream)
                verify_tool_decline(status, denial, before_counts, counts(), before, after, fixture)
            # Host is terminated, bounded accepted capture handlers have joined,
            # and the actual sidecar has stopped. Recheck the negative counters
            # and trace so a delayed POST before shutdown cannot slip through.
            with trace.open("rb") as stream:
                final_trace = bounded_read(stream)
            verify_tool_decline(status, denial, before_counts, counts(), before, final_trace, fixture)
            # The bounded fresh host log check ran on context exit too.
            print("portable unsupported function-tool: pinned native HTTP 503 CEL fail-closed, zero new decision/inference POSTs or trace: PASS")
        finally:
            router.close_trace()


def require_loopback_only():
    """A required host-network witness, not a general sandbox for code."""
    smoke.ensure(sys.platform == "linux", "golden witness requires private Linux loopback namespace")
    interfaces = [line.split(":", 1)[0].strip()
                  for line in pathlib.Path("/proc/net/dev").read_text().splitlines()[2:]]
    routes = pathlib.Path("/proc/net/route").read_text().splitlines()[1:]
    v6_routes = pathlib.Path("/proc/net/ipv6_route").read_text().splitlines()
    smoke.ensure(interfaces == ["lo"] and all(line.split()[0] == "lo" for line in routes)
                 and all(line.split()[-1] == "lo" for line in v6_routes), "golden network is not loopback-only")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agentgateway", type=lambda p: pathlib.Path(p).resolve(), required=True)
    args = parser.parse_args()
    require_loopback_only()
    smoke.verify_pinned_binary(args.agentgateway)
    golden(args.agentgateway)
