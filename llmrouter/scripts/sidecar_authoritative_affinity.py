"""Real private affinity-v2 CLI learning loop, synthetic localhost only."""
from __future__ import annotations

import copy
import http.client
import json
import math
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from sidecar_http_parity import COMMANDS, ROOT, TOKEN, call, launch
from sidecar_outcomes_http import PAIR_A, PAIR_B, raw_json, assert_malformed

PLAN = "/decide/v2/affinity"
ATTEMPT = "/feedback/v2/affinity"
FINAL = "/feedback/v2/affinity/final"
CAP = "authoritative_affinity_v2"
REQUIRED_CAPS = {CAP, "canonical_identity_v2", "allowed_pairs_v1"}
IDENTITY = ("--identity-scheme", "canonical-v2", "--identity-namespace", "synthetic-private-pool")
MODE = ("--authoritative-affinity-v2",)
FLAGS = MODE + IDENTITY
REF = "a" * 64
OTHER = "b" * 64
PROMPT = "PRIVATE_AFFINITY_PROMPT_MUST_NOT_BE_TRACED"
CONTROL = (PROMPT + " synthetic stable document ") * 500
PAIRS = [PAIR_A, PAIR_B]


def request(rid, ref=REF, **extra):
    return {
        "request_id": rid, "session_ref": ref,
        "messages": [{"role": "system", "content": CONTROL},
                     {"role": "user", "content": "synthetic user turn"}],
        "workload": "chat", "expected_turns": 8, "expected_gap_s": 240,
        "constraints": {"allowed_pairs": copy.deepcopy(PAIRS)}, **extra,
    }


def assert_cap(headers):
    assert set(headers.get("X-LLMRouter-Capabilities", "").split(",")) == REQUIRED_CAPS


def issue(base, rid, ref=REF, **extra):
    status, d, headers = call(base, PLAN, request(rid, ref, **extra))
    assert status == 200, (status, d)
    assert d["request_id"] == rid and headers["X-Request-Id"] == rid
    assert_cap(headers)
    assert d["session_learning"] is True and d["learning_applied"] is False
    assert type(d["reused_session"]) is bool
    assert "sticky_key" not in d and "session_key" not in d and "session_ref" not in d
    assert {pair(c) for c in d["candidates"]} == {pair(p) for p in PAIRS}
    return d


def pair(obj):
    return obj["model_id"], obj["backend_id"]


def selected_pair(d):
    return {"model_id": d["model_id"], "backend_id": d["backend_id"]}


def candidate(d, actual):
    return next(c for c in d["candidates"] if pair(c) == pair(actual))


def attempt(d, actual, suffix, reads=800, misses=200, result="succeeded"):
    return {
        "request_id": d["request_id"], "decision_id": d["decision_id"],
        "event_id": d["request_id"] + "-event-" + suffix,
        "attempt_id": d["request_id"] + "-attempt-" + suffix,
        "actual": actual, "outcome": result,
        "usage": {"input_tokens": misses, "output_tokens": 10,
                  "cache_read_tokens": reads, "cache_write_tokens": 0,
                  "cache_miss_tokens": misses},
    }


def record(base, a, *, replayed=False):
    status, result, headers = call(base, ATTEMPT, a)
    assert (status, result) == (200, {"replayed": replayed, "learning_applied": False}), (status,result)
    assert_cap(headers)


def final(d, winner=None, outcome="succeeded"):
    f = {"request_id": d["request_id"], "decision_id": d["decision_id"],
         "final_event_id": d["request_id"] + "-final", "outcome": outcome}
    if winner is not None:
        f["served_attempt_id"] = winner["attempt_id"]
    return f


def finish(base, event, status_name, *, created=False, recorded=False,
           learning="not_applied", replayed=False):
    status, expected, headers = call(base, FINAL, event)
    assert status == 200, (status, expected)
    assert_cap(headers)
    assert expected == {
        "replayed": replayed, "status": status_name,
        "session_created": created, "turn_recorded": recorded,
        "learning_status": learning, "learning_applied": learning == "applied",
    }, expected


def assert_startup_refused(runtime, args, expected):
    result = subprocess.run(COMMANDS[runtime] + ["--port", "0", *args], cwd=ROOT,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)
    assert result.returncode != 0 and expected in result.stdout.decode(errors="replace"), result.stdout


def startup_guards(runtime, folder):
    auth = ("--token", TOKEN)
    assert_startup_refused(runtime, FLAGS, "requires a bearer token")
    assert_startup_refused(runtime, MODE + auth, "requires canonical-v2")
    assert_startup_refused(runtime, FLAGS + auth + ("--host", "localhost"), "literal loopback")
    assert_startup_refused(runtime, FLAGS + auth + ("--host", "0.0.0.0"), "literal loopback")
    state = folder / f"{runtime}-existing.json"
    state.write_bytes(b"original state remains unread")
    assert_startup_refused(runtime, FLAGS + auth + ("--state", str(state)), "forbids --state")
    assert state.read_bytes() == b"original state remains unread"
    assert_startup_refused(runtime, FLAGS + auth + ("--state", ""), "forbids --state")
    assert_startup_refused(runtime, FLAGS + auth + ("--outcomes-v2",), "forbids --state")
    assert_startup_refused(runtime, FLAGS + auth + ("--affinity-max-sessions", "0"), "affinity coordinator")
    assert_startup_refused(runtime, auth + ("--affinity-max-sessions", "1"), "affinity bounds require")


def raw_validation(base):
    good = raw_json(request("first"))
    for label, body in [
        ("duplicate ref", b'{"session_ref":"' + OTHER.encode() + b'",' + good[1:]),
        ("escaped duplicate request", br'{"request\u005fid":"shadow",' + good[1:]),
        ("deny then allow", good.replace(b'"allowed_pairs":[', b'"allowed_pairs":[],"allowed_pairs":[')),
        ("nested nonfinite", raw_json(request("first",tools=[{"x":float("nan")}]))),
        ("raw invalid UTF8", good.replace(b"synthetic user turn", b"bad-\xff")),
        ("unpaired Unicode", good.replace(b"synthetic user turn", br"bad-\ud800")),
    ]:
        assert_malformed(base, PLAN, label, body)
    for bad in (
        {"session_id":"private"}, {"client_id":"private"}, {"scope":"owner"},
        {"identity_namespace":"untrusted"}, {"prompt_fingerprint":"pf2:"+"1"*32},
        {"invalidators_hash":"iv2:"+"2"*32}, {"learning_ref":"hidden"}, {"observed_usage":{}},
        {"requests":[]}, {"session_ref":"bad"}, {"constraints":{"allowed_pairs":PAIRS,"unknown":True}},
        {"messages":[{"role":"user","content":"hi","tool_call_id":"unknown"}]},
        {"messages":[{"role":"other","content":"hi"}]},
    ):
        status, body, _ = call(base, PLAN, request("first", **bad))
        assert status == 400 and body == {"error":"invalid_plan"}, (status,body)
    assert call(base, PLAN, request("first", constraints={"allowed_pairs":[]}))[:2] == (
        422, {"error":"unroutable"},
    )


def scenario(runtime, folder):
    startup_guards(runtime, folder)
    trace = folder / f"{runtime}-private.jsonl"
    # Exercise outcome-only trace safety even WITHOUT the redact flag.
    with launch(runtime, None, None, extra=FLAGS + ("--trace",str(trace))) as base:
        assert set(call(base,"/healthz")[1]["capabilities"]) == REQUIRED_CAPS
        for path in ("/stats","/metrics","/ui"):
            assert call(base,path)[0] == 404
        for path in ("/decide","/decide/v2","/feedback/v2","/feedback/v2/final"):
            assert call(base,path,{})[0] == 404
        for path in (PLAN,ATTEMPT,FINAL):
            assert call(base,path,{},token="wrong")[0] == 401
        raw_validation(base)
        d1 = issue(base,"first")
        assert d1["reused_session"] is False
        assert all(c["affinity"] == 0 for c in d1["candidates"])
        recommended = selected_pair(d1)
        actual = next(p for p in PAIRS if p != recommended)
        primary, winner = attempt(d1,recommended,"primary"), attempt(d1,actual,"winner")
        record(base,primary)
        record(base,winner)
        record(base,winner,replayed=True)
        assert call(base,PLAN,request("first"))[:2] == (409,{"error":"request_already_issued"})
        assert call(base,PLAN,request("busy"))[:2] == (409,{"error":"session_busy"})
        assert call(base,FINAL,final(d1,{**winner,"attempt_id":"missing"}))[:2] == (
            409,{"error":"served_attempt_not_found"},
        )
        assert_malformed(base,ATTEMPT,"escaped duplicate event",br'{"event\u005fid":"shadow",'+raw_json(winner)[1:])
        first_final = final(d1,winner)
        assert_malformed(base,FINAL,"duplicate final",b'{"final_event_id":"shadow",'+raw_json(first_final)[1:])
        finish(base,first_final,"bootstrapped",created=True,recorded=True,learning="applied")
        finish(base,first_final,"replayed",replayed=True)
        assert call(base,FINAL,final(d1,primary))[:2] == (409,{"error":"final_event_conflict"})

        d2 = issue(base,"second")
        assert d2["reused_session"] is True
        hot = candidate(d2,actual)
        # First final bootstraps the actual winner. The engine deliberately
        # retains its prior until EWMA mass >= .5 (two .3-alpha samples).
        assert math.isclose(hot["affinity"],.55,abs_tol=1e-9), hot
        assert candidate(d2,recommended)["affinity"] == 0
        zero = attempt(d2,actual,"cold",reads=0,misses=1000)
        record(base,zero)
        finish(base,final(d2,zero),"recorded",recorded=True,learning="applied")
        d3 = issue(base,"third")
        expected = .168/.51
        assert math.isclose(candidate(d3,actual)["affinity"],expected,abs_tol=1e-9), d3
        assert candidate(d3,actual)["cost_usd"] != candidate(d1,actual)["cost_usd"], (d3,d1)
        # A valid actual fallback is reported, but never silently repins an
        # existing session or substitutes the recommendation for delivery.
        other_route = attempt(d3,recommended,"fallback",reads=999,misses=1)
        record(base,other_route)
        finish(base,final(d3,other_route),"route_mismatch")
        d4 = issue(base,"fourth")
        assert math.isclose(candidate(d4,actual)["affinity"],expected,abs_tol=1e-9)
        finish(base,final(d4,outcome="cancelled"),"not_succeeded")
        changed = request("drift")
        changed["messages"][0]["content"] += " changed"
        assert call(base,PLAN,changed)[:2] == (409,{"error":"session_identity_mismatch"})
        d5 = issue(base,"fifth")
        assert math.isclose(candidate(d5,actual)["affinity"],expected,abs_tol=1e-9)
        finish(base,final(d5,outcome="failed"),"not_succeeded")

        stranger = issue(base,"other",OTHER)
        assert stranger["reused_session"] is False
        assert all(c["affinity"] == 0 for c in stranger["candidates"])
        successful = attempt(stranger,selected_pair(stranger),"undelivered")
        record(base,successful)
        finish(base,final(stranger,outcome="failed"),"not_succeeded")
        new = issue(base,"other-again",OTHER)
        assert new["reused_session"] is False
        finish(base,final(new,outcome="cancelled"),"not_succeeded")

    # The coordinator, ledger receipts and cache observations are process-local.
    with launch(runtime,None,None,extra=FLAGS) as base:
        assert call(base,FINAL,first_final)[:2] == (404,{"error":"decision_not_found"})
        cold = issue(base,"restart")
        assert cold["reused_session"] is False
        assert all(c["affinity"] == 0 for c in cold["candidates"])
        finish(base,final(cold,outcome="cancelled"),"not_succeeded")

    # Short pending TTL with a longer ledger window: late valid final records
    # are distinguishable but cannot mutate a superseding logical generation.
    with launch(runtime,None,None,extra=FLAGS+("--affinity-pending-ttl-s","1","--affinity-decision-ttl-s","10")) as base:
        old = issue(base,"old")
        a = attempt(old,selected_pair(old),"late")
        record(base,a)
        time.sleep(1.3)
        fresh = issue(base,"fresh")
        assert fresh["reused_session"] is False
        finish(base,final(old,a),"stale_generation")
        finish(base,final(fresh,outcome="cancelled"),"not_succeeded")
        again = issue(base,"fresh-again")
        assert again["reused_session"] is False

    text = trace.read_text()
    for private in (PROMPT,REF,OTHER,"sid:aff2:","pf2:","iv2:","learning_ref","session_ref","sticky_key","session_key"):
        assert private not in text, private
    rows = [json.loads(line) for line in text.splitlines()]
    assert {r["event"] for r in rows} == {"outcome_plan","outcome","outcome_final"}
    attempts = [r for r in rows if r["event"]=="outcome"]
    finals = [r for r in rows if r["event"]=="outcome_final"]
    assert len({r["event_id"] for r in attempts}) == len(attempts)
    assert len({r["final_event_id"] for r in finals}) == len(finals)
    assert all("usage" not in r for r in finals)
    boot = next(r for r in finals if r["status"]=="bootstrapped")
    assert boot["actual"] == actual and boot["planned"] == recommended
    assert boot["turn_recorded"] and boot["learning_applied"]
    print(f"{runtime}: authoritative delivered winner, EWMA next-plan quote, isolation, late/replayed/fallback guards and private trace passed")


def complete_trace_rows(path):
    # Fixture signal only. Bound reads and ignore a partially written last line.
    # Neither an accepted trace nor a server write attests delivery.
    try:
        with path.open("rb") as stream:
            raw = stream.read((1 << 20) + 1)
    except FileNotFoundError:
        return []
    assert len(raw) <= 1 << 20, "oversized synthetic trace"
    return [json.loads(line) for line in raw.split(b"\n")[:-1]]


def discard_ack(base, path, payload, trace, match):
    """Send a real POST; the synthetic application never reads its response."""
    address = urlsplit(base)
    assert address.scheme == "http" and address.hostname == "127.0.0.1"
    conn = http.client.HTTPConnection(address.hostname, address.port, timeout=10)
    try:
        conn.request("POST", path, body=raw_json(payload), headers={
            "Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
            "Connection": "close",
        })
        # The actual handler writes this particular accepted trace row after
        # coordinator processing and before responding. Wait for that observed
        # local event, rather than guessing with a fixed sleep. Never call
        # getresponse/read: even if bytes reached the socket, the fixture
        # application did not observe or accept the acknowledgement.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            rows = [r for r in complete_trace_rows(trace)
                    if all(r.get(k) == v for k, v in match.items())]
            if rows:
                assert len(rows) == 1, "accepted trace duplicated"
                return rows[0]
            time.sleep(.02)
        raise AssertionError("no matching accepted fixture trace before deadline")
    finally:
        conn.close()


def lost_ack_replica_boundary(runtime, folder):
    """Current process-local behaviour, not safe failover or durable delivery."""
    a_trace = folder / f"{runtime}-ack-a.jsonl"
    b_trace = folder / f"{runtime}-ack-b.jsonl"
    with launch(runtime, None, a_trace, extra=FLAGS) as a, \
            launch(runtime, None, b_trace, extra=FLAGS) as b:
        assert a != b  # two simultaneous processes, same token/namespace/ref
        lost = request("lost-plan")
        plan = discard_ack(a, PLAN, lost, a_trace,
                           {"event": "outcome_plan", "request_id": "lost-plan"})
        assert plan["reused_session"] is False
        assert call(a, PLAN, lost)[:2] == (409, {"error": "request_already_issued"})
        # This is a *negative control*: the independent process issues a new
        # decision, not a safe replay. The fixture dispatches neither plan.
        duplicate = issue(b, "lost-plan")
        assert duplicate["decision_id"] != plan["decision_id"]
        assert duplicate["reused_session"] is False

        # On a different opaque session, lose the final receipt ACK only after
        # receiving a valid plan and recording a synthetic actual attempt.
        decision = issue(a, "lost-final", OTHER)
        actual = selected_pair(decision)
        observed = attempt(decision, actual, "zero", reads=0, misses=1000)
        record(a, observed)
        event = final(decision, observed)
        accepted = discard_ack(a, FINAL, event, a_trace, {
            "event": "outcome_final", "decision_id": decision["decision_id"],
            "final_event_id": event["final_event_id"],
        })
        assert (accepted["status"], accepted["session_created"],
                accepted["turn_recorded"], accepted["learning_applied"]) == (
                    "bootstrapped", True, True, True)
        # Only the process that issued the decision recognizes the receipt.
        # Do not reissue or execute a model to recover a missing ACK.
        assert call(b, ATTEMPT, observed)[:2] == (404, {"error": "decision_not_found"})
        assert call(b, FINAL, event)[:2] == (404, {"error": "decision_not_found"})
        finish(a, event, "replayed", replayed=True)

        warm = issue(a, "after-lost-final", OTHER)
        assert warm["reused_session"] is True
        # One zero-hit sample leaves EWMA mass .3, below the .5 learning
        # threshold; the second erroneous application would make it .51
        # and change the next affinity quote from its prior to observed zero.
        assert math.isclose(candidate(warm, actual)["affinity"], .55, abs_tol=1e-9)
        # Positive control: a separately acknowledged second actual zero-hit
        # sample must cross the learning threshold. This rules out the
        # alternative that neither the first final nor its replay learned.
        second = attempt(warm, actual, "acknowledged-zero", reads=0, misses=1000)
        record(a, second)
        finish(a, final(warm, second), "recorded", recorded=True, learning="applied")
        learned = issue(a, "after-acknowledged-sample", OTHER)
        assert learned["reused_session"] is True
        assert math.isclose(candidate(learned, actual)["affinity"], 0, abs_tol=1e-9)
        finish(a, final(learned, outcome="cancelled"), "not_succeeded")
        cold = issue(b, "after-lost-final", OTHER)
        assert cold["reused_session"] is False
        assert all(c["affinity"] == 0 for c in cold["candidates"])
        finish(b, final(cold, outcome="cancelled"), "not_succeeded")

        assert sum(r.get("final_event_id") == event["final_event_id"]
                   for r in complete_trace_rows(a_trace)) == 1
        assert sum(r.get("final_event_id") == event["final_event_id"]
                   for r in complete_trace_rows(b_trace)) == 0
        # Both lost-ACK plan reservations remain intentionally undelivered;
        # no real host can use an unacknowledged plan to dispatch.
    print(f"{runtime}: discarded plan/final ACK and simultaneous process-local boundary passed")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        folder=Path(tmp)
        for runtime in ("python","node"):
            scenario(runtime,folder)
            lost_ack_replica_boundary(runtime,folder)
    print("authoritative affinity-v2 actual CLI learning loop passed (both runtimes)")


if __name__=="__main__":
    main()
