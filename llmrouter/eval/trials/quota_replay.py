"""Offline policy trial. No model, gateway, clock, random or network dependencies."""
import argparse
import json
import re
import sys
from copy import deepcopy
from pathlib import Path

EXAMPLE = Path(__file__).with_name("five-turn-workload.json")
ORACLE = Path(__file__).resolve().parents[2] / "tests/fixtures/five-turn-reset-v1.json"
POLICIES = ("switch_back", "sticky")
PHASE = {"quota_rejection": "on_attempt", "quota_reset": "before_selection"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"duplicate JSON key: {key}")
            result[key] = value
        return result

    with path.open("rb") as source:
        data = source.read(1_048_577)
    require(len(data) <= 1_048_576, "input exceeds 1 MiB")
    return json.loads(data, object_pairs_hook=unique)


def label(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value))


def validate(work):
    require(isinstance(work, dict) and set(work) == {
        "schema", "id", "turns", "routes", "tariffs", "events"
    }, "invalid workload fields (expected ledger must be separate)")
    require(work["schema"] == "llmrouter.quota-workload.v1" and label(work["id"]), "invalid workload version or id")
    n = work["turns"]
    require(type(n) is int and 1 <= n <= 128, "turns must be an integer in 1..128")
    routes = work["routes"]
    require(isinstance(routes, list) and 1 <= len(routes) <= 8 and all(map(label, routes)), "invalid route list")
    require(len(set(routes)) == len(routes) and "rejection" not in routes, "duplicate or reserved route name")
    tariffs = work["tariffs"]
    require(isinstance(tariffs, dict) and "reference" in tariffs and len(tariffs) <= 8, "expected 1..8 tariffs including reference")
    for key, rates in tariffs.items():
        require(label(key) and isinstance(rates, dict) and set(rates) == set(routes) | {"rejection"}, "incomplete tariff")
        require(all(type(v) is int and v >= 0 for v in rates.values()), "fixture costs must be known nonnegative integers")
    require(isinstance(work["events"], list), "events must be an array")
    seen = set()
    for event in work["events"]:
        require(isinstance(event, dict) and set(event) == {"turn", "when", "route", "event"}, "invalid event fields")
        turn, route, kind = event["turn"], event["route"], event["event"]
        require(type(turn) is int and 1 <= turn <= n and route in routes, "invalid event turn or route")
        require(isinstance(kind, str) and kind in PHASE and event["when"] == PHASE[kind], "unknown event or phase")
        require((turn, route) not in seen, "ambiguous simultaneous route events")
        seen.add((turn, route))


def simulate(work, rates, policy):
    """Policy sees known availability and last route only, never events or oracle rows."""
    routes = work["routes"]
    blocked, known_blocked = set(), set()
    previous = None
    observations = []
    for turn in range(1, work["turns"] + 1):
        for event in work["events"]:
            if event["turn"] != turn:
                continue
            route = event["route"]
            if event["event"] == "quota_reset":
                blocked.discard(route)
                known_blocked.discard(route)  # The synthetic reset signal is observable.
            else:
                blocked.add(route)  # Hidden until the first attempted use.
        eligible = [route for route in routes if route not in known_blocked]
        ranked = eligible.copy()
        if policy == "sticky" and previous in ranked:
            ranked.remove(previous)
            ranked.insert(0, previous)
        attempts = []
        served = None
        for route in ranked:
            if route in blocked:
                known_blocked.add(route)
                attempts.append({"route": route, "outcome": "quota_rejection", "cost": rates["rejection"]})
            else:
                served = previous = route
                attempts.append({"route": route, "outcome": "served", "cost": rates[route]})
                break
        observations.append({
            "turn": turn, "eligible": eligible, "selected": ranked[0] if ranked else None,
            "attempts": attempts, "served": served, "success": served is not None,
            "cost": sum(a["cost"] for a in attempts),
        })
    successes = sum(r["success"] for r in observations)
    task_ok = successes == work["turns"]
    total = sum(r["cost"] for r in observations)
    return {"policy": policy, "turns": observations, "successfulTurns": successes,
            "totalTurns": work["turns"], "taskSucceeded": task_ok, "totalCost": total,
            "costPerSuccessfulTask": total if task_ok else None}


def run_trial(work):
    validate(work)
    return {"schema": "llmrouter.quota-trial.v1", "workload": work["id"],
            "evidence": "simulated", "units": "fixture units only",
            "workloadDeclaration": deepcopy(work),
            "scenarios": {key: [simulate(work, rates, policy) for policy in POLICIES]
                          for key, rates in work["tariffs"].items()}}


def compare_oracle(report, work, oracle):
    """Compare *after* execution. Neither policy nor provider receives expected output."""
    require(isinstance(oracle, dict) and type(oracle.get("version")) is int and
            oracle["version"] == 1 and oracle.get("mode") == "synthetic" and
            oracle.get("units") == report["units"], "unsupported expected ledger")
    # JSON serialization distinguishes booleans, floats and integers.
    def differs(a, b):
        return json.dumps(a, sort_keys=True) != json.dumps(b, sort_keys=True)

    mismatches = []
    for key, actual in [("id", work["id"]), ("costs", work["tariffs"]["reference"]), ("events", work["events"])]:
        if differs(oracle.get(key), actual):
            mismatches.append(key)
    cases = oracle.get("cases")
    require(isinstance(cases, list) and all(isinstance(c, dict) for c in cases), "invalid expected cases")
    expected = {c.get("policy"): c for c in cases if isinstance(c.get("policy"), str)}
    require(len(cases) == len(POLICIES) and set(expected) == set(POLICIES), "missing or duplicate expected policy")
    for case in report["scenarios"]["reference"]:
        policy = case["policy"]
        gold = expected[policy]
        if differs(case["totalCost"], gold.get("expectedCost")):
            mismatches.append(f"{policy}.expectedCost")
        rows = gold.get("turns")
        require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows), "invalid expected turn rows")
        if len(rows) != len(case["turns"]):
            mismatches.append(f"{policy}.turnCount")
        for i, (row, target) in enumerate(zip(case["turns"], rows), 1):
            rejected = [{"route": a["route"], "reason": "quota", "cost": a["cost"]}
                        for a in row["attempts"] if a["outcome"] == "quota_rejection"]
            for key in ("turn", "eligible", "selected", "served", "success", "cost", "rejected"):
                if key not in target or differs(rejected if key == "rejected" else row[key], target[key]):
                    mismatches.append(f"{policy}.turns[{i}].{key}")
    return {"scenario": "reference", "matched": not mismatches, "mismatches": mismatches}


def main(argv=None):
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--workload", type=Path, help="use a custom v1 manifest instead of the built-in workload")
    args.add_argument("--expect", type=Path, help="validate the reference scenario against an independent v1 expected ledger")
    args.add_argument("--json", action="store_true", help="print the complete per-attempt report")
    opt = args.parse_args(argv)
    try:
        work = read_json(opt.workload or EXAMPLE)
        report = run_trial(work)
        oracle = opt.expect or (None if opt.workload else ORACLE)
        report["oracle"] = compare_oracle(report, work, read_json(oracle)) if oracle else None
    except (ValueError, OSError, RecursionError) as exc:
        print(f"quota replay: {exc}", file=sys.stderr)
        return 2
    if opt.json:
        print(json.dumps(report, indent=2, allow_nan=False))
    else:
        print(f"{work['id']}: deterministic simulation; fixture units only")
        print("scenario / policy | served routes | successful turns | rejected attempts | total units")
        for name, cases in report["scenarios"].items():
            for case in cases:
                path = "/".join(row["served"] or "-" for row in case["turns"])
                count = sum(a["outcome"] == "quota_rejection" for r in case["turns"] for a in r["attempts"])
                print(f"{name} / {case['policy']} | {path} | {case['successfulTurns']}/{case['totalTurns']} | {count} | {case['totalCost']}")
        if report["oracle"]:
            print("reference expected ledger:", "MATCH" if report["oracle"]["matched"] else report["oracle"]["mismatches"])
    return int(bool(report["oracle"] and not report["oracle"]["matched"]))


if __name__ == "__main__":
    sys.exit(main())
