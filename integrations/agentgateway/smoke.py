"""Run Agentgateway v1.8.1 against loopback-only mocks and the real decision sidecars.

The Python sidecar always runs; --node-sidecar adds the built Node one.

No provider/network credentials are accepted by the harness. It creates an
ephemeral gateway config from config.example.json with synthetic credentials.
"""
from __future__ import annotations

import argparse
import contextlib
import http.server
import hashlib
import http.client
import json
import os
import pathlib
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "llmrouter" / "src"))

from llmrouter.serve import build_router, create_server  # noqa: E402

KEYS = {name: "synthetic-" + secrets.token_hex(16) for name in (
    "AGENTGATEWAY_CLIENT_KEY", "PROVIDER_A_KEY", "PROVIDER_B_KEY", "LLMROUTER_TOKEN", "OUTSIDE_KEY"
)}
PROMPT_MARKER = "synthetic-private-prompt-" + secrets.token_hex(8)
HEADER_MARKER = "synthetic-client-header-" + secrets.token_hex(8)
EXPECTED_PAIRS = [
    {"model_id": "gpt-frontier-class", "backend_id": "openai"},
    {"model_id": "claude-sonnet-class", "backend_id": "anthropic"},
]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None  # so a 3xx is an HTTPError, like any other failure


def loopback_open(req, timeout):
    """Every request here is for 127.0.0.1: no proxy of the environment and no redirect takes it elsewhere."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect).open(req, timeout=timeout)


def redacted(text, extra_markers=()):
    for marker in (*KEYS.values(), PROMPT_MARKER, HEADER_MARKER, *extra_markers):
        text = text.replace(marker, "[redacted synthetic marker]")
    return text


class Mock(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_json(self, obj, status=200, headers=None):
        data = json.dumps(obj).encode()
        self.send_bytes(data, status, "application/json", headers)

    def send_bytes(self, data, status=200, content_type="text/plain", headers=None):
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the timeout regression deliberately disconnects

    def do_GET(self):
        self.send_json({"object": "list", "data": []})

    def do_POST(self):
        try:
            payload = json.loads(self.rfile.read(int(self.headers["content-length"])))
        except (KeyError, ValueError):
            self.send_json({"error": "invalid synthetic request"}, 400)
            return
        authorization = self.headers.get("authorization")
        self.server.calls.append((self.path, authorization, payload))
        self.server.received_headers.append({k.lower():v for k,v in self.headers.items()})
        if self.server.kind == "decide":
            self.mock_decision(payload, authorization)
        else:
            self.mock_provider(payload, authorization)

    def mock_decision(self, payload, authorization):
        if authorization != "Bearer " + KEYS["LLMROUTER_TOKEN"]:
            self.send_json({"error": "bad synthetic auth"}, 401)
            return
        text = payload["messages"][-1]["content"]
        decision = dict(EXPECTED_PAIRS[1 if text == "choose-b" else 0], error=None)
        proof = {"X-LLMRouter-Capabilities": "future_cap, allowed_pairs_v1"}
        if text == "unknown-pair":
            decision.update(model_id="unknown", backend_id="unknown")
        elif text == "mismatched-pair":
            decision["backend_id"] = "anthropic"
        elif text == "old-sidecar":
            proof = {}
        elif text == "fake-proof":
            proof = {"X-LLMRouter-Capabilities": "fake_allowed_pairs_v1"}
        elif text == "decision-error":
            decision["error"] = "synthetic error"
        elif text == "invalid-json":
            self.send_bytes(b"not json", 200, "application/json", proof)
            return
        elif text == "bad-status":
            self.send_json({"error": "synthetic failure"}, 503)
            return
        elif text == "bad-status-proof":
            # Even a perfectly mapped, proof-bearing response must not be
            # dispatched when its status is non-success.
            self.send_json(decision, 503, proof)
            return
        elif text == "timeout":
            time.sleep(2)
        self.send_json(decision, headers=proof)

    def mock_provider(self, payload, authorization):
        provider = self.server.kind
        expected_key = KEYS["PROVIDER_A_KEY" if provider == "a" else "PROVIDER_B_KEY"]
        if authorization != "Bearer " + expected_key or payload.get("model") != "mock-model-" + provider:
            self.send_json({"error": "wrong synthetic provider target or credential"}, 401)
            return
        if not self.path.endswith("/chat/completions"):
            self.send_json({"error": "wrong synthetic provider path"}, 404)
            return
        if payload.get("stream"):
            events = [
                {"id": "mock", "object": "chat.completion.chunk", "created": 1,
                 "model": "mock-model-" + provider, "choices": [{"index": 0,
                 "delta": {"role": "assistant", "content": "provider-" + provider}, "finish_reason": None}]},
                {"id": "mock", "object": "chat.completion.chunk", "created": 1,
                 "model": "mock-model-" + provider, "choices": [{"index": 0,
                 "delta": {}, "finish_reason": "stop"}]},
            ]
            data = ("".join("data: " + json.dumps(event) + "\n\n" for event in events) + "data: [DONE]\n\n").encode()
            self.send_bytes(data, content_type="text/event-stream")
        else:
            self.send_json({"id": "mock", "object": "chat.completion", "created": 1,
                "model": "mock-model-" + provider,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "provider-" + provider}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}})


@contextlib.contextmanager
def running(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@contextlib.contextmanager
def mock(kind):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mock)
    server.kind, server.calls, server.received_headers = kind, [], []
    with running(server):
        yield server


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def url(server):
    return f"http://127.0.0.1:{server.server_port}"


def request(port, payload=None, key=None, extra_headers=None):
    path = "/v1/models" if payload is None else "/v1/chat/completions"
    headers = {"Content-Type": "application/json", **(extra_headers or {})}
    if key is not None:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=None if payload is None else json.dumps(payload).encode(),
                                 headers=headers)
    try:
        with loopback_open(req, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def chat(prompt, model="llmrouter-auto", **extra):
    return {"model": model, "messages": [{"role": "user", "content": prompt}], **extra}


def ensure(condition, label):
    if not condition:
        raise AssertionError(label)


@contextlib.contextmanager
def gateway(binary, sidecar, a, b, *, target_b_denied=False, extra_log_markers=(), extra_log_check=None):
    with tempfile.TemporaryDirectory(prefix="llmrouter-agentgateway-smoke-") as tmp:
        root = pathlib.Path(tmp)
        config = json.loads((HERE / "config.example.json").read_text())
        port, admin, stats = [free_port() for _ in range(3)]
        ensure(len({port, admin, stats}) == 3, "ephemeral port collision")
        config["config"]["adminAddr"] = f"127.0.0.1:{admin}"
        config["config"]["statsAddr"] = f"127.0.0.1:{stats}"
        config["gateways"]["default"]["port"] = port
        for model in config["llm"]["models"]:
            model["params"]["baseUrl"] = url(b if model["name"] == "llmrouter-target-b" else a) + "/v1"
            if model["name"] == "llmrouter-target-b" and target_b_denied:
                # Deliberate configuration drift to test authoritative native
                # model authorization even for a proof-bearing callout result.
                model["authorization"] = {"rules": [{"require": "false"}]}
        config["llm"]["policies"]["apiKey"]["keys"].append({
            "key": "$OUTSIDE_KEY", "metadata": {"llmrouter_pool": "outside"},
            "allowedModels": ["llmrouter-auto"],
        })
        config["llm"]["virtualModels"][0]["routing"]["callout"]["host"] = url(sidecar) + "/decide"
        cfgpath = root / "config.json"
        cfgpath.write_text(json.dumps(config))
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp,
               "TMPDIR": tmp, "RUST_LOG": "info", **KEYS}
        subprocess.run([str(binary), "--validate-only", "-f", str(cfgpath)], env=env,
                       cwd=tmp, capture_output=True, timeout=10, check=True)
        logpath = root / "gateway.log"

        def read_gateway_log():
            if not extra_log_markers and extra_log_check is None:
                return logpath.read_text(errors="replace")  # existing smoke
            with logpath.open("rb") as stream:
                raw = stream.read((1 << 20) + 1)
            ensure(len(raw) <= 1 << 20, "oversized synthetic golden gateway log")
            return raw.decode("utf-8", errors="replace")

        with logpath.open("w") as log:
            proc = subprocess.Popen([str(binary), "-f", str(cfgpath)], env=env, cwd=tmp,
                                    stdout=log, stderr=subprocess.STDOUT)
            try:
                end = time.monotonic() + 15
                while time.monotonic() < end:
                    ensure(proc.poll() is None, "gateway exited")
                    try:
                        status, _ = request(port, key=KEYS["AGENTGATEWAY_CLIENT_KEY"])
                        if status == 200:
                            break
                    except (OSError, TimeoutError):
                        pass
                    time.sleep(.1)
                else:
                    raise AssertionError(f"gateway not ready within deadline; last model-list status={locals().get('status')}")
                yield port
            except BaseException:
                log.flush()
                diagnostic = redacted(read_gateway_log(), extra_log_markers)[-6000:]
                print("Gateway diagnostics (synthetic markers redacted):", diagnostic, file=sys.stderr)
                raise
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        logs = read_gateway_log()
        ensure(all(value not in logs for value in (*KEYS.values(), PROMPT_MARKER, HEADER_MARKER, *extra_log_markers)),
               "gateway logs contained synthetic credentials or private prompt marker")
        if extra_log_check is not None:
            extra_log_check(logs)


def call_sidecar(port, path, payload=None, key=None, timeout=5):
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=None if payload is None else json.dumps(payload).encode(),
                                 headers=headers)
    try:
        with loopback_open(req, timeout=timeout) as resp:
            return resp.status, json.load(resp), resp.headers
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc), exc.headers


@contextlib.contextmanager
def node_sidecar(cli, deadline=15):
    """The built Node CLI as a child process: healthy within a deadline, always stopped."""
    token = KEYS["LLMROUTER_TOKEN"]
    with tempfile.TemporaryDirectory(prefix="llmrouter-node-sidecar-") as tmp:
        port = free_port()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "TMPDIR": tmp}
        logpath = pathlib.Path(tmp) / "sidecar.log"
        with logpath.open("w") as log:
            proc = subprocess.Popen(["node", str(cli), "serve", "--host", "127.0.0.1", "--port", str(port),
                                     "--token", token], env=env, cwd=tmp, stdout=log, stderr=subprocess.STDOUT)
            end = time.monotonic() + deadline
            # A socket timeout starts again with each byte: the kill also ends an answer that trickles in.
            watchdog = threading.Timer(deadline, proc.kill)
            watchdog.start()
            try:
                while True:
                    remaining = end - time.monotonic()
                    ensure(remaining > 0, "Node sidecar not healthy within deadline")
                    ensure(proc.poll() is None, "Node sidecar exited")
                    try:
                        status, health, _ = call_sidecar(port, "/healthz", key=token, timeout=min(5, remaining))
                        break
                    except (OSError, http.client.HTTPException, ValueError):
                        time.sleep(.1)
                ensure(status == 200 and health["ok"] is True and "allowed_pairs_v1" in health["capabilities"],
                       "Node sidecar health check failed")
                try:
                    refusal = call_sidecar(port, "/healthz", timeout=max(.001, min(5, end - time.monotonic())))[0]
                except (OSError, http.client.HTTPException, ValueError):
                    refusal = None  # no whole answer: too late, or not the refusal that is due
                watchdog.cancel()
                ensure(time.monotonic() < end, "Node sidecar not healthy within deadline")
                ensure(refusal == 401, "Node sidecar health check is not authenticated")
                yield types.SimpleNamespace(server_port=port)
            except BaseException:
                log.flush()
                print("Node sidecar output (synthetic markers redacted):",
                      redacted(logpath.read_text(errors="replace"))[-6000:], file=sys.stderr)
                raise
            finally:
                watchdog.cancel()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        logs = logpath.read_text(errors="replace")
        ensure(all(value not in logs for value in (token, PROMPT_MARKER)), "Node sidecar logged its token or a prompt")


def smoke_node(binary, cli):
    providers = {"openai": "a", "anthropic": "b"}
    with mock("a") as a, mock("b") as b, node_sidecar(cli) as sidecar:
        # A request of its own, which finds the one eligible target of this deterministic fixture. The proof
        # has to stand in the response that has the pair: a health check cannot replace it.
        status, decision, headers = call_sidecar(sidecar.server_port, "/decide", {
            "messages": [{"role": "user", "content": PROMPT_MARKER}], "session_id": "s", "request_id": "r",
            "constraints": {"allowed_models": [pair["model_id"] for pair in EXPECTED_PAIRS],
                            "allowed_pairs": EXPECTED_PAIRS}}, KEYS["LLMROUTER_TOKEN"])
        pair = {name: decision.get(name) for name in ("model_id", "backend_id")}
        ensure(status == 200 and decision.get("error") is None and pair in EXPECTED_PAIRS,
               "Node /decide gave no eligible pair")
        ensure("allowed_pairs_v1" in [cap.strip() for cap in headers.get("X-LLMRouter-Capabilities", "").split(",")],
               "Node /decide response has no allowed_pairs_v1 proof")

        with gateway(binary, sidecar, a, b) as port:
            status, text = request(port, chat(PROMPT_MARKER), KEYS["AGENTGATEWAY_CLIENT_KEY"])
            ensure(status == 200, "Node /decide could not select one concrete model")
        dispatched = [(server.kind, payload["model"]) for server in (a, b) for _, _, payload in server.calls]
        ensure(len(dispatched) == 1, "not exactly one provider call")
        kind, model = dispatched[0]
        ensure(kind == providers[pair["backend_id"]], "not dispatched to the eligible target of this fixture")
        answer = json.loads(text)
        ensure(model == "mock-model-" + kind and answer["model"] == model
               and answer["choices"][0]["message"]["content"] == "provider-" + kind, "wrong model or content")
    print("real authenticated Node decision sidecar -> actual gateway -> mock provider: PASS")


def smoke(binary):
    client = KEYS["AGENTGATEWAY_CLIENT_KEY"]
    with mock("a") as a, mock("b") as b, mock("decide") as side:
        # Exercise actual current /decide first: the gateway calls it directly,
        # with no mock shim, and it selects one of the configured exact pairs.
        with running(create_server(build_router(), port=0, token=KEYS["LLMROUTER_TOKEN"])) as actual:
            with gateway(binary, actual, a, b) as port:
                status, text = request(port, chat(PROMPT_MARKER), client)
                ensure(status == 200 and ("provider-a" in text or "provider-b" in text),
                       "real Python /decide could not select one concrete model")
        print("real authenticated Python decision sidecar -> actual gateway -> mock provider: PASS")

        # Mock only decision failure/edge cases; actual gateway and provider
        # transport remain in the loop.
        with gateway(binary, side, a, b) as port:
            before = len(side.calls)
            for prompt, expected in ((PROMPT_MARKER, "a"), ("choose-b", "b")):
                status, text = request(port, chat(prompt), client, {"x-api-key": HEADER_MARKER, "Cookie": HEADER_MARKER, "x-tenant-id": HEADER_MARKER, "X-LLMRouter-Capabilities": "allowed_pairs_v1"})
                ensure(status == 200 and "provider-" + expected in text, "wrong mapped provider")
            ensure(len(side.calls) == before + 2, "not exactly one callout per request")
            for _, auth, payload in side.calls[-2:]:
                ensure(auth == "Bearer " + KEYS["LLMROUTER_TOKEN"], "callout used wrong credentials")
                ensure(payload["constraints"]["allowed_pairs"] == EXPECTED_PAIRS, "exact pair filter missing")
                ensure(len(payload["session_id"]) == 36 and len(payload["request_id"]) == 36,
                       "unexpected non-opaque affinity identifiers")
            for headers in side.received_headers[-2:]:
                ensure(not any(k in headers for k in ("x-api-key","cookie","x-tenant-id","x-llmrouter-capabilities")), "client-only header leaked to sidecar")
            for provider in (a,b):
                ensure(all(HEADER_MARKER not in str(headers) for headers in provider.received_headers), "client-only header leaked to provider")
            ensure(side.calls[-1][2]["session_id"] != side.calls[-2][2]["session_id"],
                   "independent requests accidentally share affinity")
            print("both mapped deployments, correct credential scope, exact filter and opaque sessions: PASS")

            status, text = request(port, chat("explicit", "explicit-model-a"), client)
            ensure(status == 200 and "provider-a" in text and len(side.calls) == before + 2,
                   "explicit route contacted decision sidecar")
            for model in ("llmrouter-target-a", "unconfigured-model"):
                upstream, decision = len(a.calls) + len(b.calls), len(side.calls)
                status, _ = request(port, chat("not allowed", model), client)
                ensure(status >= 400 and len(a.calls) + len(b.calls) == upstream and len(side.calls) == decision,
                       "internal or unknown explicit route bypassed policy")
            for wrong_key in (None, "invalid-synthetic-key", KEYS["OUTSIDE_KEY"]):
                upstream, decision = len(a.calls) + len(b.calls), len(side.calls)
                status, _ = request(port, chat("not authorized"), wrong_key)
                ensure(status >= 400 and len(a.calls) + len(b.calls) == upstream and len(side.calls) == decision,
                       "unauthorized client reached sidecar or provider")
            print("explicit public route untouched; internal/unknown and unauthorized clients fail closed: PASS")

            status, text = request(port, chat("streaming", stream=True), client)
            ensure(status == 200 and "provider-a" in text and "[DONE]" in text, "native streaming failed")
            print("gateway-owned streaming: PASS")

            for prompt in ("unknown-pair", "mismatched-pair", "old-sidecar", "fake-proof",
                           "decision-error", "invalid-json", "bad-status", "bad-status-proof", "timeout"):
                upstream = len(a.calls) + len(b.calls)
                started = time.monotonic()
                status, _ = request(port, chat(prompt), client, {"X-LLMRouter-Capabilities":"allowed_pairs_v1"})
                ensure(status >= 400 and len(a.calls) + len(b.calls) == upstream,
                       "untrusted or failed decision escaped: " + prompt)
                if prompt == "timeout":
                    ensure(time.monotonic() - started < 1.9, "callout timeout not bounded")
            print("proof, pair mismatch, malformed response, status and timeout fail closed: PASS")

            for payload in (chat("tools", tools=[{"type": "function"}]),
                            chat("override", base_url="http://127.0.0.1:1", provider="arbitrary", api_key=HEADER_MARKER),
                            chat("legacy functions", functions=[{"name":"test"}]),
                            {"model":"llmrouter-auto","messages":[{"role":"assistant","content":"","function_call":{"name":"test"}}]},
                            {"model": "llmrouter-auto", "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:synthetic"}}]}]},
                            chat("x" * (1048576 + 16))):
                upstream, decision = len(a.calls) + len(b.calls), len(side.calls)
                status, _ = request(port, payload, client)
                ensure(status >= 400 and len(a.calls) + len(b.calls) == upstream and len(side.calls) == decision,
                       "unsupported content reached sidecar or provider")
            print("unsupported tool, image, destination override, and oversized requests produce no decision/upstream call: PASS")

        with gateway(binary, side, a, b, target_b_denied=True) as port:
            upstream = len(a.calls) + len(b.calls)
            status, _ = request(port, chat("choose-b"), client)
            ensure(status >= 400 and len(a.calls) + len(b.calls) == upstream,
                   "model-level gateway authorization bypassed")
        print("native target authorization remains authoritative; no synthetic prompt/secret log leakage: PASS")


def verify_pinned_binary(binary):
    """Verify the same immutable official artifact before either smoke mode."""
    digest = hashlib.sha256()
    with binary.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    ensure(digest.hexdigest() == "69ed119d794b772eaeab84e7384043a8557c3b336c7a1988284ad682549bb191",
           "use the official pinned Agentgateway v1.8.1 Linux amd64 binary")
    version = json.loads(subprocess.check_output([str(binary), "--version"], text=True, timeout=5))
    ensure(version["version"] == "1.8.1" and version["git_revision"] == "b22a72a024a29699b559ea8df2deb32c7bcb4ccf",
           "Agentgateway version/commit does not match the pinned release")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agentgateway", type=lambda p: pathlib.Path(p).resolve(), required=True)
    parser.add_argument("--node-sidecar", type=lambda p: pathlib.Path(p).resolve(), metavar="CLI_JS",
                        help="also verify this built Node CLI (npm/llmrouter/dist/cli.js) as the decision sidecar")
    args = parser.parse_args()
    ensure(args.node_sidecar is None or args.node_sidecar.is_file(),
           "no built Node CLI there: run npm ci and npm run build in npm/llmrouter first")
    verify_pinned_binary(args.agentgateway)
    smoke(args.agentgateway)
    if args.node_sidecar is not None:
        smoke_node(args.agentgateway, args.node_sidecar)
