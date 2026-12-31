"""Optional pinned native Bifrost affinity regression over a synthetic 429 (#123).

Controlled arms are explicit sidecar policy interventions, not unchanged router
choices. The full native grant never changes; only the local mock's temporary
429 does. Fixed units are a stipulated synthetic ledger, not provider billing.
"""
import argparse
import base64
import contextlib
import copy
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import tempfile
import threading
import time

import smoke_bifrost as smoke
import telemetry_smoke as telemetry

MODEL_ID = "fixture-chat"
SCENARIOS = {
    "stay": ("a", "a", "a", "b", "b"),
    "switch": ("a", "a", "a", "a", "a"),
}
PAIRS = {(MODEL_ID, "backend-a"), (MODEL_ID, "backend-b")}
# Pinned default native affinity promotes the last served B after turn 3,
# even with a subsequent scripted A recommendation and unchanged A+B grant.
EXPECTED_ATTEMPTS = [
    [["a", 200]], [["a", 200]], [["a", 429], ["b", 200]], [["b", 200]], [["b", 200]],
]
TARIFF = {("a", 200): 3, ("b", 200): 2, ("a", 429): 0}
MARKER = "synthetic-quota-episode-turn-"


def charge_attempts(attempts):
    return sum(TARIFF[tuple(attempt)] for attempt in attempts)


def validate_affinity_arm(arm, rows):
    """Require exactly the observed pinned native ordering, not the scripted oracle."""
    assert len(rows) == 5
    assert [r["turn"] for r in rows] == list(range(1, 6))
    assert all(r["allowed"] == ["a", "b"] for r in rows)
    assert [r["selected"] for r in rows] == list(SCENARIOS[arm])
    assert [r["attempts"] for r in rows] == EXPECTED_ATTEMPTS
    assert [r["served"] for r in rows] == ["a", "a", "b", "b", "b"]
    assert [r["fallback"] for r in rows] == [False, False, True, False, False]
    assert all(r["client_status"] == 200 and r["units"] == charge_attempts(r["attempts"]) for r in rows)
    assert sum(r["units"] for r in rows) == 12
    assert sum(len(r["attempts"]) for r in rows) == 6


def summarize_arm(rows):
    return {
        "units": sum(r["units"] for r in rows),
        "physical_attempts": sum(len(r["attempts"]) for r in rows),
        "recommendations": [r["selected"] for r in rows],
        "served": [r["served"] for r in rows],
        "recommendation_vs_first_attempt_divergence_turns": [
            r["turn"] for r in rows if r["selected"] != r["attempts"][0][0]
        ],
        "recommendation_vs_served_divergence_turns": [r["turn"] for r in rows if r["selected"] != r["served"]],
        "fallback_header_vs_attempt_count_divergence_turns": [
            r["turn"] for r in rows if r["fallback"] != (len(r["attempts"]) == 2)
        ],
    }


def validate_pair(stay, switch):
    validate_affinity_arm("stay", stay)
    validate_affinity_arm("switch", switch)
    assert stay[:3] == switch[:3], "unmatched native lead-in"
    a, b = summarize_arm(stay), summarize_arm(switch)
    assert a["recommendation_vs_first_attempt_divergence_turns"] == []
    assert b["recommendation_vs_first_attempt_divergence_turns"] == [4, 5]
    assert a["recommendation_vs_served_divergence_turns"] == [3]
    assert b["recommendation_vs_served_divergence_turns"] == [3, 4, 5]
    assert a["fallback_header_vs_attempt_count_divergence_turns"] == []
    assert b["fallback_header_vs_attempt_count_divergence_turns"] == []


def offline_checks():
    """Test the actual receipt validator, including a formerly expected 14-unit arm."""
    matched = {}
    count = 0
    for arm, choices in SCENARIOS.items():
        rows = [
            {"turn": i + 1, "allowed": ["a", "b"], "selected": selected,
             "attempts": copy.deepcopy(attempts), "served": attempts[-1][0], "client_status": 200,
             "fallback": i == 2, "units": charge_attempts(attempts)}
            for i, (selected, attempts) in enumerate(zip(choices, EXPECTED_ATTEMPTS))
        ]
        validate_affinity_arm(arm, rows)
        matched[arm] = rows
        changes = [
            (2, "attempts", [["b", 200], ["a", 429]]),
            (2, "attempts", [["a", 503], ["b", 200]]),
            (2, "attempts", [["a", 429], ["a", 429], ["b", 200]]),
            (2, "attempts", [["b", 200]]),
            (2, "fallback", False),
            (2, "served", "a"),
            (2, "client_status", 429),
            (2, "selected", "b"),
            (2, "units", 3),
            (3, "allowed", ["b"]),
            (3, "turn", 3),
        ]
        for index, key, value in changes:
            wrong = copy.deepcopy(rows)
            wrong[index][key] = value
            try:
                validate_affinity_arm(arm, wrong)
            except (AssertionError, KeyError):
                count += 1
            else:
                raise AssertionError("incorrect synthetic witness passed")
    validate_pair(matched["stay"], matched["switch"])
    # The old stipulated switch-back would cost 14. Treat it as a changed
    # native behavior rather than silently substituting this synthetic outcome.
    old = copy.deepcopy(matched["switch"])
    for row in old[3:]:
        row.update(attempts=[["a", 200]], served="a", units=3)
    assert summarize_arm(old)["units"] == 14
    try:
        validate_pair(matched["stay"], old)
    except AssertionError:
        count += 1
    else:
        raise AssertionError("stipulated switch-back mislabeled as native affinity proof")
    return count


class Provider(smoke.Handler):
    def do_POST(self):
        with self.server.event_lock:
            self.server.post_arrivals += 1
        try:
            raw, request = smoke.read_json(self)
            assert smoke.fixture_json(raw) == request
            assert self.path.endswith("/chat/completions")
            assert not request.get("stream") and request["model"] == smoke.MODEL
            assert self.headers.get("Authorization") == "Bearer " + smoke.PROVIDER_KEYS[self.server.kind]
            assert smoke.TOKEN not in json.dumps(dict(self.headers.items()))
            turn = int(request["messages"][-1]["content"].removeprefix(MARKER))
            assert 1 <= turn <= 5
            suffix = self.server.kind[-1]
            code = 429 if suffix == "a" and turn == 3 else 200
            with self.server.event_lock:
                assert len(self.server.events) < 12
                event = {"turn": turn, "backend": suffix, "status": code, "sent": False,
                         "messages": request["messages"]}
                self.server.events.append(event)
        except (AssertionError, KeyError, ValueError):
            self.server.invalid += 1
            return self.send({"error": "invalid synthetic provider request"}, 400)
        if code == 429:
            self.send({"error": {"message": "synthetic provider quota rejection",
                                 "type": "rate_limit_error", "code": "rate_limit_exceeded"}},
                      code=429, headers={"Retry-After": "0"})
        else:
            self.send({"id": "mock", "object": "chat.completion", "created": 1, "model": smoke.MODEL,
                       "choices": [{"index": 0, "message": {"role": "assistant", "content": self.server.kind},
                                    "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
        self.wfile.flush()
        with self.server.event_lock:
            event["sent"] = True


class Sidecar(smoke.Handler):
    def do_POST(self):
        # Real baseline uses the original tap's unchanged HTTP relay into the
        # actual CLI; the experimental controls return only a scripted pair.
        if self.server.forward_endpoint is not None:
            return super().do_POST()
        self.server.post_arrivals += 1
        assert self.server.post_arrivals <= 5 and self.path == "/decide"
        raw, request = smoke.read_json(self)
        assert smoke.fixture_json(raw) == request
        self.server.calls.append(request)
        self.server.received_headers.append({k.lower(): v for k, v in self.headers.items()})
        assert self.headers.get("Authorization") == "Bearer " + smoke.TOKEN
        turn = int(request["messages"][-1]["content"].removeprefix(MARKER))
        assert turn == len(self.server.calls) and 1 <= turn <= 5
        selected = SCENARIOS[self.server.arm][turn - 1]
        decision = {"model_id": MODEL_ID, "backend_id": "backend-" + selected, "error": None}
        self.server.forwarded_responses.append((200, "allowed_pairs_v1", decision))
        return self.send(decision, headers={"X-LLMRouter-Capabilities": "allowed_pairs_v1"})


@contextlib.contextmanager
def listener(kind, handler, events, event_lock, arm=None, endpoint=None):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.kind, srv.events, srv.event_lock, srv.invalid = kind, events, event_lock, 0
    srv.arm = arm
    srv.calls, srv.received_headers, srv.forwarded_responses, srv.raw_posts = [], [], [], []
    srv.post_arrivals, srv.get_arrivals = 0, 0
    srv.forward_endpoint, srv.capture_forwarded = endpoint, True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join()


def episode(port, side, a, b, events, arm, trace, emit):
    rows, request_ids, session_ids = [], set(), set()
    session = "synthetic-quota-session-" + arm
    messages = [{"role": "system", "content": "synthetic fixed prior context"}]
    for turn in range(1, 6):
        messages.append({"role": "user", "content": MARKER + str(turn)})
        before = len(events)
        prior_calls, prior_decisions = len(side.calls), len(side.forwarded_responses)
        status, body, headers = smoke.req(port, messages, session=session, key=smoke.VK_FULL, metadata=True)
        new = events[before:]
        # Immediately emit independent physical arrivals and actual response
        # status, even if the gateway did not perform the expected fallback.
        try:
            observed_marker = smoke.fixture_json(body)["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            observed_marker = None
        if observed_marker not in ("mock-a", "mock-b"):
            observed_marker = None
        observed_pair = side.forwarded_responses[-1][2] if len(side.forwarded_responses) > prior_decisions else {}
        observed_grant = side.calls[-1].get("constraints", {}).get("allowed_pairs", []) if len(side.calls) > prior_calls else []
        emit({"arm": arm, "turn": turn, "observed_attempts": [[e["backend"], e["status"]] for e in new],
              "client_status": status, "observed_client_marker": observed_marker,
              "observed_selected": observed_pair.get("backend_id"), "observed_grant": observed_grant,
              "new_sidecar_calls": len(side.calls)-prior_calls,
              "new_sidecar_responses": len(side.forwarded_responses)-prior_decisions})
        assert side.post_arrivals == len(side.calls) == len(side.forwarded_responses) == turn
        assert a.invalid == b.invalid == 0
        assert a.post_arrivals + b.post_arrivals == len(events)
        tap = side.calls[-1]
        assert tap["messages"] == messages
        allowed = tap["constraints"]["allowed_pairs"]
        assert len(allowed) == 2 and {(p["model_id"], p["backend_id"]) for p in allowed} == PAIRS
        assert tap["constraints"]["allowed_models"] == [MODEL_ID]
        assert re.fullmatch("[0-9a-f]{64}", tap["session_id"])
        assert re.fullmatch("[0-9a-f]{64}", tap["request_id"])
        assert tap["request_id"] not in request_ids
        request_ids.add(tap["request_id"])
        session_ids.add(tap["session_id"])
        assert len(session_ids) == 1
        assert side.received_headers[-1].get("authorization") == "Bearer " + smoke.TOKEN
        assert session not in json.dumps(tap)
        assert smoke.VK_FULL not in json.dumps(side.received_headers[-1])
        code, proof, selected = side.forwarded_responses[-1]
        assert code == 200 and "allowed_pairs_v1" in [p.strip() for p in (proof or "").split(",")]
        assert selected["error"] is None and (selected["model_id"], selected["backend_id"]) in PAIRS
        suffix = selected["backend_id"][-1]
        assert 1 <= len(new) <= 2 and all(e["turn"] == turn and e["messages"] == messages for e in new)
        # Server-side flush follows response generation; wait briefly for that
        # bookkeeping, independently of the client receipt already observed.
        end = time.monotonic() + 1
        while not all(e["sent"] for e in new) and time.monotonic() < end:
            time.sleep(.005)
        assert all(e["sent"] for e in new)
        result = smoke.fixture_json(body)
        assert status == 200
        served = result["choices"][0]["message"]["content"]
        assert served in ("mock-a", "mock-b")
        assert headers.get("x-bifrost-routing-info-provider") == served
        assert headers.get("x-bifrost-routing-info-model") == smoke.MODEL
        assert tuple(result["usage"][k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")) == (1, 1, 2)
        attempts = [[e["backend"], e["status"]] for e in new]
        assert attempts[-1] == [served[-1], 200]
        fallback = headers.get("x-bifrost-routing-info-is-fallback", "").lower() == "true"
        if trace is not None:
            saved = smoke.decision_rows(trace)
            assert len(saved) == turn and saved[-1]["request_id"] == tap["request_id"]
            assert (saved[-1]["model_id"], saved[-1]["backend_id"]) == (MODEL_ID, selected["backend_id"])
        row = {"turn": turn, "allowed": ["a", "b"], "selected": suffix, "attempts": attempts,
               "served": served[-1], "client_status": status, "fallback": fallback, "units": charge_attempts(attempts)}
        emit({"arm": arm, **row})
        rows.append(row)
        messages.append({"role": "assistant", "content": served})
    assert len(events) == sum(len(row["attempts"]) for row in rows)
    emit({"arm": arm, "unique_request_ids": len(request_ids), "distinct_session_ids": len(session_ids)})
    if arm in SCENARIOS:
        validate_affinity_arm(arm, rows)
    return rows


def run_arm(binary, plugin, arm, emit):
    with contextlib.ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="bifrost-quota-smoke-")))
        events, lock = [], threading.Lock()
        a, b = (stack.enter_context(listener("mock-" + suffix, Provider, events, lock)) for suffix in ("a", "b"))
        endpoint = trace = None
        if arm == "baseline":
            fleet = json.loads((smoke.HERE / "fixtures" / "local-fleet.json").read_text())
            # Same model/card, A more expensive by the same 3:2 ratio as
            # the stipulated unit ledger. Actual estimates remain distinct.
            fleet["backends"][0]["cost_factor"] = 3
            fleet["backends"][1]["cost_factor"] = 2
            path = root / "quota-fleet.json"
            path.write_text(json.dumps(fleet))
            endpoint, trace = stack.enter_context(smoke.actual_cli(root, path))
        side = stack.enter_context(listener("sidecar", Sidecar, events, lock, arm=arm, endpoint=endpoint))
        config = telemetry.config_for(root, smoke.url(side) + "/decide", plugin, a, b)
        config["plugins"][0] = {"name": "telemetry", "enabled": False}
        assert config["plugins"][1] == {"name": "semantic_cache", "enabled": False}
        assert all(p["network_config"]["max_retries"] == 0 for p in config["providers"].values())
        (root / "config.json").write_text(json.dumps(config))
        before_config = (root / "config.json").read_bytes()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root), "TMPDIR": str(root),
               "LLMROUTER_TOKEN": smoke.TOKEN, "LLMROUTER_ID_KEY": base64.b64encode(b"synthetic-test-only-identity-key").decode()}
        with socket.socket() as res:
            res.bind(("127.0.0.1", 0))
            port = res.getsockname()[1]
        with (root / "host.log").open("w+") as log:
            child = subprocess.Popen([str(binary), "-host", "127.0.0.1", "-port", str(port), "-app-dir", str(root)],
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env)
            try:
                end = time.monotonic() + 35
                while time.monotonic() < end:
                    assert child.poll() is None
                    try:
                        with smoke.OPEN_LOCAL.open(f"http://127.0.0.1:{port}/health", timeout=1):
                            break
                    except (OSError, TimeoutError):
                        time.sleep(.2)
                else:
                    raise TimeoutError("native gateway readiness unavailable")
                rows = episode(port, side, a, b, events, arm, trace, emit)
                assert (root / "config.json").read_bytes() == before_config
            finally:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
            assert len(events) == sum(len(row["attempts"]) for row in rows)
            assert a.invalid == b.invalid == 0 and a.post_arrivals + b.post_arrivals == len(events)
            assert all(e["sent"] for e in events)
    return rows


def sha256_pin(path, expected):
    assert path.is_file() and 0 < path.stat().st_size <= 1 << 30
    assert re.fullmatch("[0-9a-f]{64}", expected)
    with path.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == expected


def main():
    if not __debug__:
        raise SystemExit("verification must not disable assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--baseline", action="store_true",
                        help="run the separate unchanged Python CLI observational episode, not the matched arms")
    for component in ("bifrost", "plugin"):
        parser.add_argument("--" + component, type=Path)
        parser.add_argument("--" + component + "-sha256")
    args = parser.parse_args()
    count = offline_checks()
    if args.self_test:
        if any((args.bifrost, args.plugin, args.bifrost_sha256, args.plugin_sha256, args.baseline)):
            parser.error("use only --self-test")
        print(f"offline receipt controls (no gateway): PASS; {count} mismatches rejected")
        return
    if not all((args.bifrost, args.plugin, args.bifrost_sha256, args.plugin_sha256)):
        parser.error("both independently recorded pinned binaries and hashes required")
    telemetry.require_loopback_only()
    # A namespace with an administratively down loopback is not sufficient.
    with socket.socket() as listener_socket:
        listener_socket.bind(("127.0.0.1", 0))
        listener_socket.listen()
        with socket.create_connection(listener_socket.getsockname(), timeout=2):
            accepted, _ = listener_socket.accept()
            accepted.close()
    sha256_pin(args.bifrost, args.bifrost_sha256)
    sha256_pin(args.plugin, args.plugin_sha256)
    signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError("bounded native witness timed out")))
    signal.alarm(155)
    emit = lambda row: print(json.dumps(row, sort_keys=True), flush=True)
    try:
        if args.baseline:
            baseline = run_arm(args.bifrost.resolve(), args.plugin.resolve(), "baseline", emit)
            emit({"result": "baseline observation (not matched to scripted arms)",
                  "baseline": summarize_arm(baseline),
                  "native_grant": "full A+B throughout; only synthetic provider availability changes"})
        else:
            stay, switch = (run_arm(args.bifrost.resolve(), args.plugin.resolve(), arm, emit)
                            for arm in ("stay", "switch"))
            validate_pair(stay, switch)
            emit({"result": "PASS pinned native affinity regression", "matched_native_429_lead_in": True,
                  "arms": {"stay": summarize_arm(stay), "switch": summarize_arm(switch)},
                  "native_grant": "full A+B throughout; only synthetic provider availability changes",
                  "counterfactual_arms": "scripted pair interventions; not unchanged router decisions",
                  "stipulated_policy_units_not_native": {"stay": 12, "switch": 14}})
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    main()
