"""Shared #111 text-chat witness through pinned SDK, actual CLI and local HTTP."""
from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
MAX_DIAGNOSTIC_BYTES = 65536


@unittest.skipUnless(importlib.util.find_spec("litellm"), "install pinned SDK for golden loopback test")
class GoldenTextTest(unittest.TestCase):
    def test_pinned_sdk_shared_golden(self):
        # The SDK owns process-global cost and callback registries; isolate
        # this witness from the rest of the suite, as for the Proxy probe.
        parent_env, parent_sdk = dict(os.environ), sys.modules.get("litellm")
        with tempfile.TemporaryDirectory(prefix="llmrouter-golden-sdk-child-") as tmp:
            home = Path(tmp)
            env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
            env.update({"HOME": tmp, "USERPROFILE": tmp, "TMPDIR": tmp, "TEMP": tmp, "TMP": tmp,
                        "XDG_CACHE_HOME": str(home / "cache"), "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
                        "PYTHONPATH": str(ROOT / "llmrouter" / "src"), "PYTHONNOUSERSITE": "1",
                        "LITELLM_LOCAL_MODEL_COST_MAP": "True", "LITELLM_OFFLINE_MODE": "True",
                        "LITELLM_TELEMETRY_GROUPS": "", "LITELLM_LOG": "ERROR"})
            with (home / "stdout").open("wb") as out, (home / "stderr").open("wb") as err:
                result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--probe"],
                                        stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=env, timeout=120)
            def read(name):
                with (home / name).open("rb") as stream:
                    data = stream.read(MAX_DIAGNOSTIC_BYTES + 1)
                self.assertLessEqual(len(data), MAX_DIAGNOSTIC_BYTES, "oversized synthetic fixture diagnostic")
                return data.decode("utf-8", errors="replace")
            stdout, stderr = read("stdout"), read("stderr")
        self.assertEqual(result.returncode, 0, stderr[-4096:] + stdout[-4096:])
        self.assertTrue(dict(os.environ) == parent_env, "parent environment changed")
        self.assertIs(sys.modules.get("litellm"), parent_sdk)
        self.assertEqual(json.loads(stdout.splitlines()[-1]),
                         {"native_cases": 2, "zero_dispatch_controls": 2, "capture_bounds": True,
                          "outside_loopback_attempts": 0})


def run_probe():
    if not __debug__:
        raise RuntimeError("golden fixture assertions must be enabled")
    import asyncio
    from contextlib import ExitStack
    import inspect
    import math
    import re
    import socket
    from unittest.mock import patch

    sys.path[:0] = [str(ROOT / "integrations" / "fixtures"), str(ROOT / "integrations" / "litellm"),
                    str(ROOT / "integrations" / "litellm" / "tests"), str(ROOT / "llmrouter" / "src")]
    original_dns, original_connect, original_connect_ex = socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex
    blocked = []

    def literal_loopback(host):
        if host not in ("127.0.0.1", "::1", b"127.0.0.1", b"::1"):
            blocked.append(1)
            raise AssertionError("synthetic golden probe attempted a non-loopback endpoint")

    def dns(host, *args, **kwargs):
        literal_loopback(host)
        return original_dns(host, *args, **kwargs)

    def connect(sock, address):
        literal_loopback(address[0] if isinstance(address, tuple) else None)
        return original_connect(sock, address)

    def connect_ex(sock, address):
        literal_loopback(address[0] if isinstance(address, tuple) else None)
        return original_connect_ex(sock, address)

    # This is an extra in-process guard, not an OS sandbox for dependencies
    # or child programs. Local verification also uses a loopback-only namespace.
    with patch.object(socket, "getaddrinfo", dns), patch.object(socket.socket, "connect", connect),          patch.object(socket.socket, "connect_ex", connect_ex):
        import httpx
        from bridge import (AuthorizationScope, LiteLLMBridge, MAX_DECISION_BYTES, MAX_REQUEST_BYTES,
                            Route, RoutingDenied, SidecarClient)
        from local_mock import (LocalProvider, SidecarProcess, MOCK_KEY, MAX_CAPTURE_BYTES, MAX_CAPTURE_CALLS)
        from text_chat_golden import load, pair
        if importlib.metadata.version("litellm") != "1.115.1":
            raise RuntimeError("install the pinned LiteLLM SDK")

        def strict_json(raw):
            def unique(pairs):
                result = {}
                for key, value in pairs:
                    assert key not in result, "duplicate decoded synthetic field"
                    result[key] = value
                return result
            def finite(text):
                value = float(text)
                assert math.isfinite(value), "nonfinite synthetic number"
                return value
            def constant(_):
                raise AssertionError("nonfinite synthetic constant")
            return json.loads(raw, object_pairs_hook=unique, parse_float=finite, parse_constant=constant)

        def absent(value, forbidden):
            terms = set(forbidden)
            terms.update(json.dumps(term, ensure_ascii=ascii_only)[1:-1]
                         for term in forbidden for ascii_only in (True, False))
            pending = [value]
            while pending:
                item = pending.pop()
                if isinstance(item, str):
                    assert not any(term in item for term in terms), "synthetic marker reached wrong boundary"
                elif isinstance(item, dict):
                    pending.extend(item.keys())
                    pending.extend(item.values())
                elif isinstance(item, list):
                    pending.extend(item)

        class ByteStream(httpx.AsyncByteStream):
            def __init__(self, raw):
                self.raw = raw

            async def __aiter__(self):
                yield self.raw

        class ActualSidecarTap(httpx.AsyncBaseTransport):
            """Forward only to the exact local CLI; never fabricate its response."""
            def __init__(self, endpoint, token):
                self.endpoint, self.token = endpoint, token
                self.arrivals = self.gets = self.posts = 0
                self.rows = []

            async def handle_async_request(self, request):
                self.arrivals += 1
                assert self.arrivals <= 8
                expected = {"GET": self.endpoint.removesuffix("/decide") + "/healthz", "POST": self.endpoint}
                assert str(request.url) == expected[request.method]
                assert request.headers["authorization"] == "Bearer " + self.token
                raw = await request.aread()
                assert len(raw) <= MAX_REQUEST_BYTES
                if request.method == "POST":
                    self.posts += 1
                else:
                    self.gets += 1
                assert self.posts + self.gets == self.arrivals
                # Actual HTTP to a fixture-owned loopback service, no ambient
                # proxies, redirects, retries, or fabricated capability headers.
                inner = httpx.AsyncHTTPTransport(trust_env=False, retries=0)
                response = None
                try:
                    response = await inner.handle_async_request(request)
                    body = bytearray()
                    async for chunk in response.aiter_raw(chunk_size=16384):
                        assert len(body) + len(chunk) <= MAX_DECISION_BYTES
                        body.extend(chunk)
                    if request.method == "POST":
                        self.rows.append((strict_json(raw), dict(request.headers), response.status_code,
                                          dict(response.headers), strict_json(body)))
                    return httpx.Response(response.status_code, headers=response.headers, stream=ByteStream(bytes(body)))
                finally:
                    if response is not None:
                        await response.aclose()
                    await inner.aclose()

        doc = load()
        request = doc["request"]
        messages = request["messages"]
        marker = "golden-private-marker"
        assert marker in messages[0]["content"]
        A = Route(*pair(doc["expected_pair"]), "openai/gpt-4o-mini")
        B = Route(*pair(next(p for p in doc["allowed_pairs"] if p != doc["expected_pair"])), "openai/gpt-4o")
        virtual = "llmrouter-golden-test"
        tenant = "synthetic-host-golden-tenant"
        raw_session = "synthetic-host-golden-session"

        async def golden():
            with ExitStack() as stack:
                folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="golden-sdk-")))
                fleet = folder / "fleet.json"
                fleet.write_text(json.dumps(doc["fleet"]), encoding="utf-8")
                a = stack.enter_context(LocalProvider(A.backend_id, capture_requests=True))
                b = stack.enter_context(LocalProvider(B.backend_id, capture_requests=True))
                cli = stack.enter_context(SidecarProcess(fleet, folder / "trace.jsonl"))
                tap = ActualSidecarTap(cli.endpoint, cli.token)
                client = await SidecarClient(cli.endpoint, cli.token, deadline_s=3, transport=tap).with_exact_pairs()
                assert (tap.arrivals, tap.gets, tap.posts, len(tap.rows)) == (1, 1, 0, 0)
                deployments = [
                    {"model_name": virtual,
                     "litellm_params": {"model": r.deployment_model, "api_base": ep.api_base,
                                        "api_key": MOCK_KEY, "max_retries": 0, "timeout": 5},
                     "model_info": {"id": "golden-dep-" + r.backend_id}}
                    for r, ep in ((A, a), (B, b))
                ]
                bridge = LiteLLMBridge(virtual_model=virtual, routes=[A, B], model_list=deployments,
                                       sidecar=client, namespace_key=b"synthetic-golden-namespace-key" * 2)

                def trace():
                    if not cli.trace_path.exists():
                        return b"", []
                    with cli.trace_path.open("rb") as stream:
                        raw = stream.read(MAX_DECISION_BYTES + 1)
                    assert len(raw) <= MAX_DECISION_BYTES
                    rows = [strict_json(line) for line in raw.splitlines()]
                    return raw, rows

                def counts():
                    return (tap.arrivals, tap.gets, tap.posts, len(tap.rows), a.arrivals, b.arrivals, len(a.calls), len(b.calls),
                            len(a.request_observations), len(b.request_observations), len(trace()[1]))

                def scope(routes, index):
                    return AuthorizationScope(tenant, frozenset(r.pair for r in routes), raw_session + str(index))

                async def call(scope_value, msgs=messages, **extra):
                    return await asyncio.wait_for(bridge.acompletion(
                        model=virtual, messages=msgs, scope=scope_value, max_tokens=request["max_tokens"],
                        temperature=request["temperature"], stream=request["stream"], **extra), timeout=15)

                ids, session_ids, client_ids = set(), set(), set()
                try:
                    # Shared full-pool case, then a distinct trusted host B-only
                    # grant. These aren't HTTP Proxy/authentication claims.
                    for index, (allow, chosen, ep) in enumerate((((A, B), A, a), ((B,), B, b))):
                        before = counts()
                        result = await call(scope(allow, index))
                        a_delta, b_delta = (1, 0) if chosen == A else (0, 1)
                        assert tuple(x - y for x, y in zip(counts(), before)) == (
                            1, 0, 1, 1, a_delta, b_delta, a_delta, b_delta, a_delta, b_delta, 1)
                        payload, tap_headers, status, headers, decision = tap.rows[-1]
                        assert payload["messages"] == messages
                        assert all(k not in payload for k in ("max_tokens", "max_completion_tokens", "temperature", "stream"))
                        got_pairs = payload["constraints"]["allowed_pairs"]
                        assert len(got_pairs) == len(allow) and {pair(p) for p in got_pairs} == {r.pair for r in allow}
                        got_models = payload["constraints"]["allowed_models"]
                        assert len(got_models) == len(allow) and set(got_models) == {r.model_id for r in allow}
                        assert status == 200 and "allowed_pairs_v1" in [
                            v.strip() for v in headers.get("x-llmrouter-capabilities", "").split(",")]
                        assert decision["error"] is None and (decision["model_id"], decision["backend_id"]) == chosen.pair
                        assert tap_headers["authorization"] == "Bearer " + cli.token
                        absent(payload, (tenant, raw_session, MOCK_KEY, cli.token))
                        absent(tap_headers, (tenant, raw_session, MOCK_KEY))
                        absent({k: v for k, v in tap_headers.items() if k != "authorization"}, (cli.token,))
                        assert re.fullmatch(r"[0-9a-f]{64}", payload["session_id"])
                        assert re.fullmatch(r"[0-9a-f]{64}", payload["client_id"])
                        assert payload["session_id"] not in session_ids
                        session_ids.add(payload["session_id"])
                        client_ids.add(payload["client_id"])

                        raw, rows = trace()
                        row = rows[-1]
                        assert row["event"] == "decision" and (row["model_id"], row["backend_id"]) == chosen.pair
                        assert re.fullmatch(r"[0-9a-f]{32}", payload["request_id"])
                        assert row["request_id"] == payload["request_id"]
                        assert row["request_id"] not in ids
                        ids.add(row["request_id"])
                        forbidden = (marker, tenant, raw_session, MOCK_KEY, cli.token, *(m["content"] for m in messages))
                        assert all(term.encode("utf-8") not in raw for term in forbidden)
                        absent(rows, forbidden)

                        provider_raw, provider_headers = ep.request_observations[-1]
                        provider = strict_json(provider_raw)
                        assert provider["messages"] == messages
                        assert provider["model"] == chosen.deployment_model.split("/", 1)[1]
                        assert provider["max_tokens"] == request["max_tokens"] and "max_completion_tokens" not in provider
                        assert provider["temperature"] == request["temperature"] and provider.get("stream", False) is False
                        assert provider_headers["authorization"] == "Bearer " + MOCK_KEY
                        scoped = (payload["client_id"], payload["session_id"], payload["request_id"])
                        absent(provider_headers, (cli.token, tenant, raw_session, *scoped))
                        absent({k: v for k, v in provider_headers.items() if k != "authorization"}, (MOCK_KEY,))
                        absent(provider, (cli.token, tenant, raw_session, MOCK_KEY, *scoped))
                        assert ep.calls[-1]["status"] == 200
                        assert result._hidden_params.get("model_id") == "golden-dep-" + chosen.backend_id
                        assert result.choices[0].message.content == "fixture response from " + chosen.backend_id
                    assert a.arrivals == b.arrivals == 1
                    assert len(session_ids) == 2 and len(client_ids) == 1

                    before = counts()
                    trace_before, _ = trace()
                    restricted = scope((B,), 2)
                    nontext = {**messages[-1], "content": [{"type": "image_url", "image_url": {"url": "data:synthetic"}}]}
                    try:
                        await call(restricted, messages[:-1] + [nontext])
                    except RoutingDenied as error:
                        assert str(error) == "only text chat messages are supported"
                    else:
                        raise AssertionError("unsupported image reached SDK execution")
                    assert counts() == before and trace()[0] == trace_before
                    signature = inspect.signature(bridge.acompletion)
                    assert "tools" not in signature.parameters and all(
                        p.kind != inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values())
                    try:
                        await call(restricted, tools=[doc["unsupported_tool"]])
                    except TypeError as error:
                        # Not expressible via this typed bridge; not native tool authorization.
                        assert "unexpected keyword argument 'tools'" in str(error)
                    else:
                        raise AssertionError("function-tool keyword unexpectedly expressible")
                    assert counts() == before and trace()[0] == trace_before
                finally:
                    bridge._router.retire()

        async def capture_bounds():
            # Separately exercise the mock capture flag and its size/count
            # refusal without changing the shared two-case observation cohort.
            with LocalProvider("default-golden-control") as ordinary, LocalProvider(
                    "capture-golden-control", capture_requests=True) as captured:
                body = {"messages": [{"role": "user", "content": "synthetic"}], "model": "synthetic-model"}
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=4) as client:
                    async def post(ep, value):
                        return await client.post(ep.api_base + "/chat/completions", json=value,
                                                 headers={"authorization": "Bearer " + MOCK_KEY})
                    assert (await post(ordinary, body)).status_code == 200
                    assert len(ordinary.calls) == 1 and ordinary.request_observations == []
                    oversized = {"messages": [{"role": "user", "content": "x" * MAX_CAPTURE_BYTES}],
                                 "model": "synthetic-model"}
                    assert (await post(captured, oversized)).status_code == 400
                    assert captured.request_observations == []
                    # Send actual repeated case-insensitive header names on
                    # the wire; a dictionary-only observation could otherwise
                    # conceal the first synthetic value. Capture refuses them.
                    raw = json.dumps(body).encode("utf-8")
                    framing = ("POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                               f"Authorization: Bearer {MOCK_KEY}\r\n"
                               "X-Synthetic-Marker: first\r\nx-synthetic-marker: second\r\n"
                               "Content-Type: application/json\r\n"
                               f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n").encode("ascii")
                    with socket.create_connection(("127.0.0.1", httpx.URL(captured.api_base).port), timeout=4) as wire:
                        wire.sendall(framing + raw)
                        with wire.makefile("rb") as response:
                            assert response.readline(128).split()[1] == b"400"
                    assert captured.request_observations == [] and captured.calls == []
                    assert captured.arrivals == 2
                    for _ in range(MAX_CAPTURE_CALLS):
                        assert (await post(captured, body)).status_code == 200
                    assert (await post(captured, body)).status_code == 429
                    assert len(captured.calls) == len(captured.request_observations) == MAX_CAPTURE_CALLS
                    assert captured.arrivals == MAX_CAPTURE_CALLS + 3

        asyncio.run(golden())
        asyncio.run(capture_bounds())
    assert blocked == []
    print(json.dumps({"native_cases": 2, "zero_dispatch_controls": 2, "capture_bounds": True,
                      "outside_loopback_attempts": 0}))


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        run_probe()
    else:
        unittest.main()
