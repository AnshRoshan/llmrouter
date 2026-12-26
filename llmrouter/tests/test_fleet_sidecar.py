"""The operator fleet must control the actual HTTP sidecar."""
import json
from pathlib import Path
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from llmrouter.serve import build_router, create_server

FLEET = Path(__file__).resolve().parents[2] / "docs/fleet-config.example.json"


def test_http_sidecar_uses_only_configured_fleet():
    router = build_router(fleet_config_path=str(FLEET))
    server = create_server(router, port=0, token="fixture-token")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def request(path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        headers = {"Authorization": "Bearer fixture-token",
                   "Content-Type": "application/json"}
        with urlopen(Request(base + path, data=data, headers=headers),
                     timeout=3) as response:
            return json.load(response)

    try:
        health = request("/healthz")
        assert health["models"] == 2 and health["backends"] == 2
        payload = {"messages": [{"role": "user", "content": "hello"}],
                   "workload": "chat", "session_id": "fixture-a",
                   "constraints": {"allowed_models": ["example/local-small"]}}
        decision = request("/decide", payload)
        assert (decision["model_id"], decision["backend_id"]) == (
            "example/local-small", "local-region-a")
        payload["constraints"]["allowed_models"] = ["gpt-mini-class"]
        with pytest.raises(HTTPError) as exc:
            request("/decide", payload)
        assert exc.value.code == 422
    finally:
        server.shutdown()
        thread.join(3)
        server.server_close()


def test_invalid_config_does_not_fall_back(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('{"schema":"llmrouter-fleet-v1","models":[],"backends":[]}')
    with pytest.raises(ValueError):
        build_router(fleet_config_path=str(path))
    assert any(m.startswith("gpt") for m in build_router().prices.ids())
