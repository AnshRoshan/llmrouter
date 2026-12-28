"""Exercise the response-header trust boundary over a real local connection."""
from contextlib import contextmanager
import http.client
import io
import json
from pathlib import Path
import socket
import threading

import pytest

from llmrouter import serve
from llmrouter.canonical_identity import IdentityConfig
from llmrouter.outcomes import OutcomeLedger


FLEET = Path(__file__).resolve().parents[2] / "docs/fleet-config.example.json"
TOKEN = "fixture-token"
MODES = ("legacy", "outcomes", "affinity")
PATHS = {"legacy": "/decide", "outcomes": "/decide/v2",
         "affinity": "/decide/v2/affinity"}
BAD_IDS = ("opaque\r\nX-Injected: yes", "opaque\nX-Injected: yes",
           "opaque\rX-Injected: yes", "opaque\r\n\r\nsecond response",
           "opaque\x00", "opaque\t", "opaque\x7f", "opaqueé")


@contextmanager
def running_sidecar(mode):
    options = {"outcome_ledger": OutcomeLedger()} if mode == "outcomes" else {}
    if mode == "affinity":
        options["affinity_options"] = {}
        router = serve.build_router(fleet_config_path=str(FLEET),
                                    identity=IdentityConfig("canonical-v2", "header-fixture"))
    else:
        router = serve.build_router(fleet_config_path=str(FLEET))
    server = serve.create_server(router, port=0, token=TOKEN, **options)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def payload(mode, request_id):
    result = {
        "messages": [{"role": "user", "content": "hello"}],
        "workload": "chat",
        "request_id": request_id,
        "constraints": {"allowed_pairs": [
            {"model_id": "example/local-small", "backend_id": "local-region-a"}
        ]},
    }
    if mode == "affinity":
        result["session_ref"] = "a" * 64
    else:
        result["session_id"] = "header-fixture"
    return result


def raw_post(server, path, body):
    # Parse the actual response bytes ourselves so a client library cannot
    # conceal a split status line, injected header, or unexpected second body.
    data = json.dumps(body).encode("utf-8")
    request = (
        f"POST {path} HTTP/1.0\r\nHost: localhost\r\n"
        f"Authorization: Bearer {TOKEN}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n"
    ).encode("ascii") + data
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as connection:
        connection.sendall(request)
        chunks = []
        while chunk := connection.recv(65536):
            chunks.append(chunk)
    raw = b"".join(chunks)
    head, separator, body = raw.partition(b"\r\n\r\n")
    assert separator, raw
    lines = head.split(b"\r\n")
    status = int(lines[0].split(b" ")[1])
    headers = http.client.parse_headers(io.BytesIO(b"\r\n".join(lines[1:]) + b"\r\n\r\n"))
    assert len(body) == int(headers["content-length"])
    assert headers.get("X-Injected") is None
    assert b"x-injected" not in head.lower()
    return status, headers, json.loads(body)


@pytest.mark.parametrize("mode", MODES)
def test_unsafe_request_ids_are_rejected_before_routing_and_never_echoed(mode):
    with running_sidecar(mode) as server:
        for unsafe in BAD_IDS + ("x" * 257,):
            status, headers, error = raw_post(server, PATHS[mode], payload(mode, unsafe))
            assert status == 400
            assert "error" in error and headers.get("X-Request-Id") is None
        assert len(server.router.sessions) == 0
        # A rejected request cannot poison the next valid response, including
        # the exact allowlisted model/backend and the capability header.
        safe = "opaque:1._-!" if mode == "legacy" else "opaque:1._-"
        status, headers, decision = raw_post(server, PATHS[mode], payload(mode, safe))
        assert status == 200, decision
        assert headers.get_all("X-Request-Id") == [safe]
        assert headers.get_all(serve.CAPABILITY_HEADER) == [",".join(server.capabilities)]
        assert decision["model_id"] == "example/local-small"
        assert decision["backend_id"] == "local-region-a"
        if mode != "legacy":
            assert decision["request_id"] == safe


def test_legacy_valid_header_values_keep_the_original_wire_contract():
    with running_sidecar("legacy") as server:
        all_visible_ascii = "".join(chr(value) for value in range(33, 127))
        for value, expected in ((all_visible_ascii, all_visible_ascii),
                                ("x" * 256, "x" * 256), (-9007199254740991, "-9007199254740991"),
                                (0, "0"), (None, None), ("", None)):
            status, headers, decision = raw_post(server, "/decide", payload("legacy", value))
            assert status == 200, decision
            assert headers.get("X-Request-Id") == expected
            assert headers.get(serve.CAPABILITY_HEADER) == ",".join(server.capabilities)
        status, headers, result = raw_post(server, "/decide", {
            "requests": [payload("legacy", "row-1")], "request_id": "batch-id",
        })
        assert status == 200 and len(result["decisions"]) == 1
        assert headers.get("X-Request-Id") is None
        assert headers.get(serve.CAPABILITY_HEADER) == ",".join(server.capabilities)


def test_response_boundary_fails_closed_if_preflight_regresses(monkeypatch):
    # Simulate a future bug in legacy parsing; verify the final writer is an
    # independent guard, exercised through the same actual HTTP route.
    monkeypatch.setattr(serve, "_parse_request_id", lambda value: value)
    with running_sidecar("legacy") as server:
        for unsafe in BAD_IDS:
            status, headers, error = raw_post(server, "/decide", payload("legacy", unsafe))
            assert status == 500
            assert error == {"error": "invalid response header"}
            assert headers.get("X-Request-Id") is None
            assert headers.get(serve.CAPABILITY_HEADER) is None
        status, headers, decision = raw_post(server, "/decide", payload("legacy", "next-ok"))
        assert status == 200, decision
        assert headers.get("X-Request-Id") == "next-ok"
