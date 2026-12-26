"""Black-box opt-in v2 outcome endpoint test for both real sidecar CLIs."""
from __future__ import annotations

import json
import subprocess
import tempfile
import time
from pathlib import Path

from sidecar_http_parity import COMMANDS, ROOT, call, launch, row

PAIR_A = {"model_id": "gpt-mini-class", "backend_id": "openai"}
PAIR_B = {"model_id": "claude-haiku-class", "backend_id": "anthropic"}
SECRET_PROMPT = "raw-v2-prompt-must-never-be-traced " * 200
V2 = ("--outcomes-v2", "--outcomes-max-decisions", "1")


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
        status, _, headers = call(base, "/decide", row("existing"))
        assert status == 200 and cap(headers)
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
    print("OUTCOME V2 HTTP: both CLI sidecars pass opt-in, auth, strict pairs, actual/fallback, replay, capacity, expiry, restart and no-learning checks")


if __name__ == "__main__":
    main()
