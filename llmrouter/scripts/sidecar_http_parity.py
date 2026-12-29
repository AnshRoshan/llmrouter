"""Cross-runtime HTTP regression suite, executed by the parity CI job.

Launches the actual Python and Node CLI sidecars using ephemeral loopback
ports and isolated durable state files. All observations are synthetic; no
provider keys or network calls beyond localhost are used.
"""
from __future__ import annotations

import contextlib
import json
import math
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[2]
COMMANDS = {
    "python": [sys.executable, "-m", "llmrouter", "serve"],
    "node": ["node", str(ROOT / "npm/llmrouter/dist/cli.js"), "serve"],
}
TOKEN = "offline-synthetic-sidecar-test"
MODEL = "gpt-mini-class"
SESSION = "parity-feedback"
LONG = "synthetic document context " * 250


def call(base: str, path: str, body: Any = None, *, token: str = TOKEN):
    data = None if body is None else json.dumps(body).encode()
    headers = {"authorization": f"Bearer {token}", "content-type": "application/json"}
    req = urllib.request.Request(base + path, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read()), resp.headers
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read()), err.headers


@contextlib.contextmanager
def launch(runtime: str, state: Path | None, trace: Path | None,
           *, extra: tuple[str, ...] = ()) -> Iterator[str]:
    # Close the reservation immediately before starting the CLI; each test
    # uses a separate port, state file, and trace file.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    cmd = COMMANDS[runtime] + [
        "--host", "127.0.0.1", "--port", str(port),
        "--token", TOKEN,
    ]
    if state is not None:
        cmd += ["--state", str(state)]
    if trace is not None:
        cmd += ["--trace", str(trace), "--trace-redact"]
    cmd += list(extra)
    with tempfile.TemporaryFile() as log:
        p = subprocess.Popen(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        try:
            ready = False
            for _ in range(100):
                if p.poll() is not None:
                    break
                try:
                    if call(base, "/healthz")[0] == 200:
                        ready = True
                        break
                except (OSError, TimeoutError):
                    pass
                time.sleep(0.05)
            if not ready:
                log.seek(0)
                raise RuntimeError(f"{runtime} CLI did not start: {log.read().decode(errors='replace')}")
            yield base
        finally:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()


def row(
    session: str = SESSION, *, turn: int = 1,
    usage: dict[str, Any] | None = None, **extra: Any,
) -> dict[str, Any]:
    messages = [{"role": "user", "content": LONG}]
    if turn > 1:
        messages += [
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": f"continue turn {turn}"},
        ]
    out = {
        "messages": messages, "session_id": session, "workload": "chat",
        "constraints": {"allowed_models": [MODEL]},
        **extra,
    }
    if usage is not None:
        out["observed_usage"] = usage
    return out


def load_state(state: Path) -> dict[str, Any]:
    return json.loads(state.read_text())["sessions"]


def feedback(state: Path, *, hits: float, weight: float, turns: int, session: str = SESSION):
    item = load_state(state)[f"sid:{session}"]
    assert item["turns_seen"] == turns, item
    assert item["turns_seen_semantics"] == "recorded", item
    assert math.isclose(item["ewma_hits"], hits, abs_tol=1e-12), item
    assert math.isclose(item["ewma_total"], weight, abs_tol=1e-12), item
    if weight:
        assert math.isclose(item["observed_cache_hit_rate"], hits / weight, abs_tol=1e-12), item
    else:
        assert item["observed_cache_hit_rate"] is None, item
    return (round(item["ewma_hits"], 12), round(item["ewma_total"], 12))


def checked_decision(result: tuple, *, reused: bool, rid: str | None = None):
    status, data, headers = result
    assert status == 200, (status, data)
    assert data["model_id"] == MODEL, data
    assert data["backend_id"] == "openai", data
    assert data["reused_session"] is reused, data
    assert headers.get("X-Request-Id") == rid, headers
    assert "allowed_pairs_v1" in headers.get("X-LLMRouter-Capabilities", "").split(",")
    return {key: data[key] for key in ("model_id", "backend_id", "workload", "reused_session")}


def scenario(runtime: str, folder: Path) -> list:
    state = folder / f"{runtime}-state.json"
    trace = folder / f"{runtime}-trace.jsonl"
    results: list = []
    with launch(runtime, state, trace) as base:
        assert call(base, "/healthz", token="wrong")[0] == 401
        health = call(base, "/healthz")[1]
        assert "allowed_pairs_v1" in health["capabilities"]
        strict = {"allowed_pairs": [{"model_id": MODEL, "backend_id": "openai"}]}
        status, data, pair_headers = call(base, "/decide", row("strict-pair", constraints=strict))
        assert status == 200
        assert pair_headers.get("X-LLMRouter-Capabilities") == "allowed_pairs_v1"
        assert {(c["model_id"], c["backend_id"]) for c in data["candidates"]} == {(MODEL, "openai")}
        assert call(base, "/decide", row("empty-pair", constraints={"allowed_pairs": []}))[0] == 422
        assert call(base, "/decide", row("mismatched-model", constraints={
            **strict, "allowed_models": ["claude-haiku-class"],
        }))[0] == 422
        for bad in (None, [{"model_id": MODEL, "backend_id": "anthropic"}],
                    [{"model_id": MODEL, "backend_id": "openai"}, {"model_id": "missing", "backend_id": "openai"}]):
            assert call(base, "/decide", row("invalid-pair", constraints={"allowed_pairs": bad}))[0] == 400
        results.append(checked_decision(call(base, "/decide?test=1", row(
            usage={"cache_read_tokens": 100}, request_id=0,
        )), reused=False, rid="0"))
        # First-turn observed_usage is un-attributable and must be ignored.
        results.append(feedback(state, hits=0, weight=0, turns=1))

        results.append(checked_decision(call(base, "/decide", row(
            turn=2, usage={"cache_read_tokens": 90, "cache_write_tokens": 10},
            request_id="mixed-hit",
        )), reused=True, rid="mixed-hit"))
        results.append(feedback(state, hits=.27, weight=.3, turns=2))

        # A later miss must be folded exactly once, even through a batch.
        status, data, batch_headers = call(base, "/decide", {"requests": [
            row(turn=3, usage={"cache_read_tokens": 0, "cache_write_tokens": 100}),
            row("batch-new", usage={"cache_read_tokens": 999}),
        ]})
        assert status == 200 and len(data["decisions"]) == 2, (status, data)
        assert batch_headers.get("X-LLMRouter-Capabilities") == "allowed_pairs_v1"
        assert data["decisions"][0]["reused_session"] is True
        assert data["decisions"][1]["reused_session"] is False
        results.append(feedback(state, hits=.189, weight=.51, turns=3))
        results.append(feedback(state, hits=0, weight=0, turns=1, session="batch-new"))

        # A malformed later row cannot poison preceding session affinity, even
        # if the first row would have been valid and selected a model.
        invalid = [
            {"cache_read_tokens": -1}, {"cache_read_tokens": 1.5},
            {"cache_read_tokens": "10"}, {"cache_read_tokens": True},
            {"cache_read_tokens": 2 ** 53}, [], False,
            {"cache_write_1h_tokens": 2, "cache_write_tokens": 1},
        ]
        before = state.read_bytes()
        for index, usage in enumerate(invalid):
            status, data, _ = call(base, "/decide", {"requests": [
                row(f"invalid-batch-must-not-pin-{index}"),
                row(turn=4, usage=usage),
            ]})
            assert status == 400 and "error" in data, (runtime, status, data)
            assert state.read_bytes() == before
        for bad in [
            {"requests": "not an array", **row()},
            row(request_id="unsafe\r\nX-Forged: yes"),
            row(request_id="unsafe\n"),
            {"requests": [row("uncommitted"), {"messages": "bad"}]},
            {"requests": [row("uncommitted"), row("invalid-scalar", messages=[
                {"role": "user", "content": "bad\ud800"},
            ])]},
            {"requests": [row("uncommitted"), row("unknown-pair", constraints={
                "allowed_pairs": [{"model_id": MODEL, "backend_id": "missing"}],
            })]},
        ]:
            status, data, _ = call(base, "/decide", bad)
            assert status == 400 and "error" in data, (runtime, status, data)
            assert state.read_bytes() == before
        assert call(base, "/healthz")[0] == 200

    with launch(runtime, state, trace) as base:
        # Restart must have restored the batch-created session and both EWMA
        # samples; never rely on the sidecar's in-memory objects.
        results.append(checked_decision(call(base, "/decide", row(
            turn=4, usage={"cache_read_tokens": 100, "cache_write_tokens": 0},
        )), reused=True))
        results.append(feedback(state, hits=.4323, weight=.657, turns=4))
        results.append(checked_decision(call(base, "/decide", row(
            "batch-new", turn=2,
        )), reused=True))
        results.append(feedback(state, hits=0, weight=0, turns=2, session="batch-new"))
        # Automatic-cache misses are learning evidence, not a second billing
        # bucket. Omitted write tokens must not imply a perfect hit rate.
        results.append(checked_decision(call(base, "/decide", row(
            turn=5, usage={"input_tokens": 80, "output_tokens": 12,
                           "cache_read_tokens": 20, "cache_write_tokens": 0,
                           "cache_miss_tokens": 80},
        )), reused=True))
        results.append(feedback(state, hits=.36261, weight=.7599, turns=5))
        # Explicit cache writes with a 1h subset use separate modeled rates.
        claude = {"allowed_models": ["claude-haiku-class"]}
        status, _, _ = call(base, "/decide", row("write-tier", constraints=claude))
        assert status == 200
        status, _, _ = call(base, "/decide", row(
            "write-tier", turn=2, constraints=claude,
            usage={"input_tokens": 100, "output_tokens": 5, "cache_read_tokens": 200,
                   "cache_write_tokens": 100, "cache_write_1h_tokens": 40},
        ))
        assert status == 200
        results.append(feedback(state, hits=.2, weight=.3, turns=2, session="write-tier"))

    events = [json.loads(line) for line in trace.read_text().splitlines()]
    usage = [event for event in events if event["event"] == "usage"]
    # Only actual legacy observations for a known session are traced, once.
    assert len(usage) == 5, usage
    assert all("request_id" not in event for event in usage), usage
    assert not any(LONG in json.dumps(event) for event in events), events
    auto = next(event for event in usage if event["input_tokens"] == 80)
    tier = next(event for event in usage if event["model_id"] == "claude-haiku-class")
    # Independently compute bundled-model rate expectations. Miss metadata
    # must not be charged, and 1h writes are a subset of total writes.
    assert math.isclose(auto["cost_usd"], (80 * .75 + 20 * .075 + 12 * 3) / 1e6,
                        abs_tol=1e-12), auto
    assert math.isclose(tier["cost_usd"], (100 + 200 * .1 + 60 * 1.25
                                          + 40 * 2 + 5 * 5) / 1e6,
                        abs_tol=1e-12), tier
    return results


def json_depth_guard(runtime: str, folder: Path) -> None:
    """Exercise a valid-shape deep body, not just schema failure on empty data."""
    from sidecar_outcomes_http import call_raw

    state = folder / f"{runtime}-depth-state.json"
    quoted = '[{"escaped": "\\\"[]}"}]' * 150

    def payload(levels: int, session: str, **extra) -> bytes:
        # Keep the true JSON nesting independent from Python JSON serialization.
        # The root object adds one level to the nested arrays in ignored metadata.
        base = json.dumps(row(session, messages=[{"role": "user", "content": quoted}],
                              **extra)).encode("utf-8")[:-1]
        return base + b',"ignored_nested_metadata":' + b"[" * levels + b"0" + b"]" * levels + b"}"

    with launch(runtime, state, None) as base:
        status, _, _ = call_raw(base, "/decide", payload(127, "depth-boundary"))
        assert status == 200, (runtime, status)
        snapshot = state.read_bytes()
        for levels, session in ((128, "depth-boundary"), (100_000, "deep-new")):
            raw = payload(levels, session, observed_usage={"cache_read_tokens": 100, "cache_write_tokens": 50})
            status, result, _ = call_raw(base, "/decide", raw)
            assert status == 400 and "invalid JSON" in result["error"], (runtime, levels, status, result)
            assert state.read_bytes() == snapshot, (runtime, levels)
        assert call(base, "/healthz")[0] == 200
        status, data, _ = call_raw(base, "/decide", payload(127, "deep-new"))
        assert status == 200 and data["reused_session"] is False, (runtime, status, data)
    print(f"HTTP JSON DEPTH {runtime}: exact 128 bound, quoted delimiters, ignored 129/100000 depths, unchanged state/recovery PASS")



def expected_turn_horizon(runtime: str, folder: Path) -> None:
    """Explicit zero must not acquire the six-turn chat prior under pressure."""
    fixture = json.loads((ROOT / "llmrouter/tests/fixtures/expected-turn-horizon.json").read_text())
    fleet = folder / f"{runtime}-horizon-fleet.json"
    fleet.write_text(json.dumps(fixture["fleet"]))
    for scheme in ("legacy-v1", "canonical-v2"):
        extra = ("--fleet-config", str(fleet), "--outcomes-v2")
        if scheme == "canonical-v2":
            extra += ("--identity-scheme", scheme, "--identity-namespace", "synthetic/horizon")
        with launch(runtime, None, None, extra=extra) as base:
            for path in ("/decide", "/decide/v2"):
                for case in fixture["cases"]:
                    request = {**fixture["request"], **case["fields"],
                               "session_id": f"horizon-{path == '/decide/v2'}-{case['id']}",
                               "request_id": f"horizon-{case['id']}"}
                    before = call(base, "/stats")[1]
                    status, data, _ = call(base, path, request)
                    assert status == case["status"], (runtime, scheme, path, case, status, data)
                    if status != 200:
                        assert call(base, "/stats")[1] == before, (runtime, scheme, path, case)
                        continue
                    assert data["reused_session"] is False
                    assert (data["model_id"], data["backend_id"]) == (case["model_id"], case["backend_id"])
                    candidates = {c["model_id"]: c for c in data["candidates"]}
                    assert set(candidates) == set(fixture["candidate_cost_usd"])
                    for model, cost in fixture["candidate_cost_usd"].items():
                        assert math.isclose(candidates[model]["cost_usd"], cost, abs_tol=1e-12)
                    assert any("budget pacing" in r for r in candidates["synthetic-premium"]["reasons"]) is case["premium_pacing"]
                    if path == "/decide/v2":
                        assert data["session_learning"] is False
                        assert call(base, "/stats")[1] == before
    print(f"HTTP TURN HORIZON {runtime}: v1/stateless v2, both identity schemes, modeled budget/invalid inputs PASS")

def rule_f_lineage(runtime: str, folder: Path) -> None:
    """Actual v1 CLI: measured old cache identity must not train the new one."""
    fixture = json.loads((ROOT / "llmrouter/tests/fixtures/rule-f-lineage.json").read_text())
    expected = fixture["expected"]
    fleet = folder / f"{runtime}-rule-f-fleet.json"
    fleet.write_text(json.dumps(fixture["fleet"]))
    for scheme in ("legacy-v1", "canonical-v2"):
        state = folder / f"{runtime}-{scheme}-rule-f-state.json"
        trace = folder / f"{runtime}-{scheme}-rule-f-trace.jsonl"
        extra = ("--fleet-config", str(fleet))
        if scheme == "canonical-v2":
            extra += ("--identity-scheme", scheme, "--identity-namespace", "rule-f-fixture")
        with launch(runtime, state, trace, extra=extra) as base:
            def plan(session, turn, changed, usage, hits, weight, affinity, cost=None, drift=False):
                request = {
                    "messages": [{"role": "system", "content": "s" * fixture["system_chars"]},
                                 {"role": "user", "content": fixture["user_text"]}],
                    "workload": "chat", "session_id": session,
                    "expected_gap_s": fixture["gap_s"],
                    "request_id": f"{session}-{turn}",
                    "tools": fixture["new_tools" if changed else "old_tools"],
                    "constraints": {"require_tools": True, "allowed_pairs": [
                        {"model_id": "fixture", "backend_id": "b"}]},
                }
                if usage is not None:
                    request["observed_usage"] = fixture[usage]
                status, data, headers = call(base, "/decide", request)
                assert status == 200, (runtime, scheme, session, turn, status, data)
                assert (data["model_id"], data["backend_id"]) == ("fixture", "b")
                assert data["reused_session"] is (turn > 1)
                assert headers["X-Request-Id"] == request["request_id"]
                assert "allowed_pairs_v1" in headers["X-LLMRouter-Capabilities"].split(",")
                assert any("Rule F" in reason for reason in data["reasons"]) is drift
                candidate, = data["candidates"]
                assert math.isclose(candidate["affinity"], affinity, abs_tol=1e-12), candidate
                if cost is not None:
                    assert math.isclose(candidate["cost_usd"], cost, abs_tol=1e-12), candidate
                feedback(state, hits=hits, weight=weight, turns=turn, session=session)
                return candidate["cost_usd"]

            plan("case", 1, False, None, 0, 0, 0)
            plan("case", 2, False, "hit", .3, .3, expected["prior"])
            plan("case", 3, False, "hit", .51, .51, 1)
            # The third old-schema observation belongs to the preceding
            # completed request, not the changed request carrying it.
            plan("case", 4, True, "hit", 0, 0, 0, expected["new_cold_cost_usd"], drift=True)
            plan("case", 5, True, None, 0, 0, expected["prior"], expected["new_prior_cost_usd"])
            plan("case", 6, True, "miss", 0, .3, expected["prior"], expected["new_prior_cost_usd"])
            learned = plan("case", 7, True, "miss", 0, .51, 0, expected["new_cold_cost_usd"])

            plan("control", 1, True, None, 0, 0, 0)
            plan("control", 2, True, "miss", 0, .3, expected["prior"])
            fresh = plan("control", 3, True, "miss", 0, .51, 0, expected["new_cold_cost_usd"])
            assert learned == fresh
            estimate = call(base, "/stats")[1]["cost_estimate"]
            assert estimate["usage_rows"] == estimate["priced_rows"] == 7
            assert estimate["unpriced_rows"] == 0 and estimate["complete"] is True
            assert math.isclose(estimate["subtotal_usd"],
                                3 * expected["hit_charge_usd"] + 4 * expected["miss_charge_usd"],
                                abs_tol=1e-12)

        usage_rows = [event for line in trace.read_text().splitlines()
                      if (event := json.loads(line))["event"] == "usage"]
        assert len(usage_rows) == 7
        for event, kind in zip(usage_rows, ("hit",) * 3 + ("miss",) * 4):
            assert event["model_id"] == "fixture"
            assert "request_id" not in event  # no false current-request attribution
            assert all(event[key] == value for key, value in fixture[kind].items())
            assert math.isclose(event["cost_usd"], expected[kind + "_charge_usd"], abs_tol=1e-12)
    print(f"HTTP RULE F {runtime}: both identity schemes, cold drift, fresh prior, "
          "new zero-hit EWMA, matched cost and legacy billing preserved PASS")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="llmrouter-http-parity-") as tmp:
        folder = Path(tmp)
        py = scenario("python", folder)
        js = scenario("node", folder)
        assert py == js, (py, js)
        print("HTTP PARITY: Python and Node CLI sidecars agree on recorded turns, feedback, batch, validation, restart")
        json_depth_guard("python", folder)
        json_depth_guard("node", folder)
        expected_turn_horizon("python", folder)
        expected_turn_horizon("node", folder)
        rule_f_lineage("python", folder)
        rule_f_lineage("node", folder)
        # The broader stateful authorization/cost matrix uses the same real
        # CLI entrypoints and independently derived expected eligible sets.
        from sidecar_route_matrix import run as route_matrix
        route_matrix("python", folder)
        route_matrix("node", folder)


if __name__ == "__main__":
    main()
