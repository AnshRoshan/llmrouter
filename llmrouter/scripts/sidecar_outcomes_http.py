"""Black-box opt-in v2 outcome endpoint test for both real sidecar CLIs."""
from __future__ import annotations

import json
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from sidecar_http_parity import COMMANDS, ROOT, TOKEN, call, launch, row

PAIR_A = {"model_id": "gpt-mini-class", "backend_id": "openai"}
PAIR_B = {"model_id": "claude-haiku-class", "backend_id": "anthropic"}
SECRET_PROMPT = "raw-v2-prompt-must-never-be-traced " * 200
V2 = ("--outcomes-v2", "--outcomes-max-decisions", "1")
PRIVATE_SYNTAX_MARKER = "AUDIT_PRIVATE_BODY_SENTINEL"
MALFORMED_ERROR = {"error": "invalid JSON or request body"}


def plan(request_id: str = "r-1", session_id: str = "existing", **extra):
    return row(
        session_id, request_id=request_id,
        messages=[{"role": "user", "content": SECRET_PROMPT}],
        constraints={"allowed_pairs": [PAIR_A, PAIR_B]}, **extra,
    )


def outcome(decision: dict, actual: dict, **extra):
    return {
        "request_id": decision["request_id"], "decision_id": decision["decision_id"],
        "event_id": "event-1", "attempt_id": "attempt-1",
        "actual": actual, "outcome": "failed", **extra,
    }


def cap(headers):
    return "outcomes_v2" in headers.get("X-LLMRouter-Capabilities", "").split(",")


def raw_json(value):
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def call_raw(base, path, body):
    """Send exact bytes; ordinary dict/JSON helpers cannot express duplicates."""
    req = urllib.request.Request(
        base + path, data=body, headers={
            "Authorization": "Bearer " + TOKEN,
            "Content-Type": "application/json",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read()), resp.headers
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), exc.headers


def assert_malformed(base, path, label, body):
    status, result, _ = call_raw(base, path, body)
    assert (status, result) == (400, MALFORMED_ERROR), (label, status, result)
    assert PRIVATE_SYNTAX_MARKER[:10] not in json.dumps(result)


def malformed_plans(base):
    raw = raw_json(plan("strict-last"))
    deny_then_allow = raw.replace(b'"allowed_pairs":[', b'"allowed_pairs":[],"allowed_pairs":[')
    assert deny_then_allow != raw
    nested_duplicate = raw_json(plan("nested", tools=[{"type": "fixture", "x": 1}]))
    nested_duplicate = nested_duplicate.replace(b'"x":1', b'"x":0,"x":1')
    text_payload = plan("encoding")
    text_payload["messages"] = [{"role": "user", "content": PRIVATE_SYNTAX_MARKER}]
    text_raw = raw_json(text_payload)
    overflow_payload = raw_json(plan("overflow", tools=[{"type": "fixture", "x": 0}]))
    malformed = {
        "duplicate request id": b'{"request_id":"strict-first",' + raw[1:],
        "escaped duplicate key": br'{"request\u005fid":"strict-first",' + raw[1:],
        "duplicate pair allowlist (deny then allow)": deny_then_allow,
        "nested duplicate field": nested_duplicate,
        "nested nonfinite constant NaN": raw_json(plan("nan", tools=[{"x": float("nan")}])),
        "nested nonfinite constant Infinity": raw_json(plan("inf", tools=[{"x": float("inf")}])),
        "nested overflow exponent": overflow_payload.replace(b'"x":0', b'"x":1e400'),
        "nested overflow integer": overflow_payload.replace(b'"x":0', b'"x":' + b'9' * 320),
        "too deeply nested JSON": overflow_payload.replace(
            b'"x":0', b'"x":' + b'[' * 130 + b'0' + b']' * 130,
        ),
        "illegal UTF-8": text_raw.replace(PRIVATE_SYNTAX_MARKER.encode(), b"bad-\xff-prompt"),
        "UTF-16 BOM": text_raw.decode().encode("utf-16"),
        "malformed syntax containing synthetic private marker": text_raw.replace(
            raw_json(PRIVATE_SYNTAX_MARKER), PRIVATE_SYNTAX_MARKER.encode(),
        ),
        "nonobject raw body": b"[]",
    }
    for label, body in malformed.items():
        assert_malformed(base, "/decide/v2", label, body)


def malformed_feedback(base, event):
    raw = raw_json(event)
    actual = raw_json(event["actual"])
    duplicate_actual = b'{"backend_id":"unapproved",' + actual[1:]
    for label, body in [
        ("duplicate feedback event ID", b'{"event_id":"duplicate-first",' + raw[1:]),
        ("escaped duplicate feedback ID", br'{"event\u005fid":"duplicate-first",' + raw[1:]),
        ("duplicate actual backend", raw.replace(actual, duplicate_actual)),
        ("nonfinite feedback latency", raw_json({**event, "latency_ms": float("inf")})),
    ]:
        assert_malformed(base, "/feedback/v2", label, body)


def scenario(runtime: str, folder: Path):
    state = folder / f"{runtime}-v2-state.json"
    trace = folder / f"{runtime}-v2-trace.jsonl"
    # Disabled by default, and explicit opt-in without gateway auth cannot boot.
    with launch(runtime, state, trace) as base:
        assert "outcomes_v2" not in call(base, "/healthz")[1]["capabilities"]
        assert call(base, "/decide/v2", plan())[0] == 404
        assert call(base, "/feedback/v2", {})[0] == 404
    no_auth = subprocess.run(
        COMMANDS[runtime] + ["--outcomes-v2", "--port", "0"], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10,
    )
    assert no_auth.returncode != 0, no_auth.stdout.decode(errors="replace")

    with launch(runtime, state, trace, extra=V2) as base:
        assert "outcomes_v2" in call(base, "/healthz")[1]["capabilities"]
        assert call(base, "/decide/v2", plan(), token="bad")[0] == 401
        assert call(base, "/feedback/v2", {}, token="bad")[0] == 401
        # Seed a legacy session, then verify v2 never repins/updates it.
        # Explicit compatibility assertion: v1 still uses its legacy JSON
        # parser, even though ambiguous duplicate keys are discouraged.
        legacy = raw_json(row("existing", request_id="legacy-last"))
        status, _, headers = call_raw(base, "/decide", b'{"request_id":"legacy-first",' + legacy[1:])
        assert status == 200 and cap(headers) and headers.get("X-Request-Id") == "legacy-last"
        # V2 outcome receipts must not alter already-existing legacy modeled
        # pricing coverage; an attempt receipt is not an accepted v1 report.
        status, _, headers = call(base, "/decide", row(
            "existing", turn=2, usage={"input_tokens": 120, "output_tokens": 12},
        ))
        assert status == 200 and cap(headers)
        before = state.read_bytes()
        prior_stats = call(base, "/stats")[1]
        assert prior_stats["cost_estimate"]["available"] is True
        assert prior_stats["cost_estimate"]["usage_rows"] == 1
        malformed_plans(base)  # none may consume the one available plan slot
        for invalid in (
            row("existing", request_id="r-1"), plan(request_id="invalid id"),
            plan(observed_usage={"cache_read_tokens": 1}), {"requests": [plan()]},
            plan(scope="caller-controlled"),
        ):
            assert call(base, "/decide/v2", invalid)[0] == 400
        deny = plan()
        deny["constraints"] = {"allowed_pairs": []}
        assert call(base, "/decide/v2", deny)[0] == 422

        inferred = plan()
        inferred.pop("workload")
        inferred["client_id"] = "private-client-marker-must-not-persist"
        # Brackets and quotes inside JSON strings are content, not nesting.
        inferred["messages"][0]["content"] += (' literal [{"quoted": "\\"}] ' * 140)
        status, decision, headers = call(base, "/decide/v2", inferred)
        assert status == 200 and cap(headers), (runtime, status, decision)
        assert headers.get("X-Request-Id") == "r-1"
        assert decision["session_learning"] is False and decision["reused_session"] is False
        primary = {"model_id": decision["model_id"], "backend_id": decision["backend_id"]}
        assert primary in (PAIR_A, PAIR_B)
        fallback = PAIR_B if primary == PAIR_A else PAIR_A
        assert len(decision["decision_id"]) >= 24
        assert {(c["model_id"], c["backend_id"]) for c in decision["candidates"]} == {
            (PAIR_A["model_id"], PAIR_A["backend_id"]),
            (PAIR_B["model_id"], PAIR_B["backend_id"]),
        }

        failed = outcome(decision, primary)
        malformed_feedback(base, failed)  # must not consume its event or attempt
        status, receipt, headers = call(base, "/feedback/v2", failed)
        assert status == 200 and receipt == {"replayed": False, "learning_applied": False}
        assert cap(headers)
        succeeded = outcome(
            decision, fallback, event_id="event-2", attempt_id="attempt-2", outcome="succeeded",
            usage={"input_tokens": 80, "output_tokens": 9, "cache_read_tokens": 20,
                   "cache_write_tokens": 0, "cache_miss_tokens": 80},
            latency_ms=120,
        )
        assert call(base, "/feedback/v2", succeeded)[:2] == (
            200, {"replayed": False, "learning_applied": False},
        )
        assert call(base, "/feedback/v2", dict(reversed(list(succeeded.items()))))[:2] == (
            200, {"replayed": True, "learning_applied": False},
        )

        for event, code in (
            ({**succeeded, "latency_ms": 121}, "event_conflict"),
            ({**succeeded, "event_id": "other-id"}, "attempt_conflict"),
            ({**succeeded, "request_id": "wrong"}, "request_conflict"),
            ({**succeeded, "attempt_id": "unauthorized", "event_id": "unauthorized",
              "actual": {"model_id": "gpt-frontier-class", "backend_id": "openai"}}, "unauthorized_pair"),
        ):
            assert call(base, "/feedback/v2", event)[:2] == (409, {"error": code})
        assert call(base, "/feedback/v2", {**succeeded, "prompt": SECRET_PROMPT})[0] == 400
        assert call(base, "/feedback/v2", {**succeeded, "scope": "caller-controlled"})[0] == 400
        assert call(base, "/feedback/v2", {**succeeded, "decision_id": "unknown"})[:2] == (
            404, {"error": "decision_not_found"}
        )
        assert call(base, "/decide/v2", plan("r-2"))[:2] == (503, {"error": "ledger_capacity"})
        assert state.read_bytes() == before, "v2 planning/attempt feedback mutated v1 durable affinity"
        after_stats = call(base, "/stats")[1]
        assert after_stats["fingerprints"] == prior_stats["fingerprints"]
        assert after_stats["volatile_clients"] == prior_stats["volatile_clients"]
        assert after_stats["decisions"] == prior_stats["decisions"]
        assert after_stats["cost_estimate"] == prior_stats["cost_estimate"]
        assert after_stats["estimated_cost_usd"] == prior_stats["estimated_cost_usd"]

    with launch(runtime, state, trace, extra=V2) as base:
        assert call(base, "/feedback/v2", succeeded)[:2] == (404, {"error": "decision_not_found"})
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    plans = [event for event in events if event["event"] == "outcome_plan"]
    attempts = [event for event in events if event["event"] == "outcome"]
    assert len(plans) == 1 and len(attempts) == 2, events
    assert plans[0]["planned"] == failed["actual"]
    assert attempts[1]["actual"] == succeeded["actual"]
    assert attempts[1]["planned"] != attempts[1]["actual"]
    assert attempts[1]["learning_applied"] is False
    assert all("text" not in event and "session_id" not in event for event in plans + attempts)
    assert SECRET_PROMPT not in trace.read_text()
    assert PRIVATE_SYNTAX_MARKER[:10] not in trace.read_text()
    assert PRIVATE_SYNTAX_MARKER[:10] not in state.read_text()
    assert "private-client-marker-must-not-persist" not in trace.read_text()
    assert "private-client-marker-must-not-persist" not in state.read_text()

    expiry_state = folder / f"{runtime}-expiry.json"
    expiry_trace = folder / f"{runtime}-expiry-trace.jsonl"
    with launch(runtime, expiry_state, expiry_trace, extra=V2 + ("--outcomes-ttl-s", ".2")) as base:
        status, decision, _ = call(base, "/decide/v2", plan("expire"))
        assert status == 200
        actual = {"model_id": decision["model_id"], "backend_id": decision["backend_id"]}
        time.sleep(.35)
        assert call(base, "/feedback/v2", outcome(decision, actual))[:2] == (
            404, {"error": "decision_not_found"}
        )
        assert call(base, "/decide/v2", plan("replacement"))[0] == 200
        assert not expiry_state.exists(), "stateless v2 wrote a session snapshot"
    # The operator fleet flag and v2 can run simultaneously: symbolic default
    # cards must not leak into a custom-fleet allowlist or outcome ledger.
    fleet_path = ROOT / "docs/fleet-config.example.json"
    custom = {"model_id": "example/local-small", "backend_id": "local-region-a"}
    with launch(runtime, folder / f"{runtime}-fleet-state.json",
                folder / f"{runtime}-fleet-trace.jsonl",
                extra=V2 + ("--fleet-config", str(fleet_path))) as base:
        health = call(base, "/healthz")[1]
        assert health["models"] == 2 and health["backends"] == 2
        payload = plan("custom-fleet")
        payload["constraints"] = {"allowed_pairs": [PAIR_A]}
        assert call(base, "/decide/v2", payload)[:2] == (400, {"error": "invalid_plan"})
        payload["constraints"] = {"allowed_pairs": [custom]}
        status, decision, headers = call(base, "/decide/v2", payload)
        assert status == 200 and cap(headers)
        assert (decision["model_id"], decision["backend_id"]) == (
            custom["model_id"], custom["backend_id"])
        assert call(base, "/feedback/v2", outcome(decision, custom, outcome="succeeded"))[:2] == (
            200, {"replayed": False, "learning_applied": False},
        )
    return runtime


def main():
    with tempfile.TemporaryDirectory(prefix="llmrouter-v2-http-") as tmp:
        folder = Path(tmp)
        for runtime in COMMANDS:
            scenario(runtime, folder)
    print("OUTCOME V2 HTTP: both CLI sidecars pass opt-in, auth, strict pairs, raw JSON rejection, actual/fallback, replay, capacity, expiry, restart and no-learning checks")


if __name__ == "__main__":
    main()
