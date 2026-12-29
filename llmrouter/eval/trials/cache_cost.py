"""Bounded offline candidate-cost diagnostic; no execution or policy changes."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from math import isclose, isfinite
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
from llmrouter import (Constraints, Message, Router, RoutingRequest, WorkloadClass,
                       prefix_cost)
from llmrouter.fleet_config import parse_fleet

LANES = ("ordinaryInput", "cacheRead", "cacheWrite5m", "cacheWrite1h", "output")
NANO_USD = 1_000_000_000


def count(n, *, minimum=0):
    if type(n) is not int or not minimum <= n <= 1_000_000:
        raise ValueError("invalid bounded fixture token/call count")
    return n


def total(values):
    values = tuple(values)
    return None if None in values else sum(values)


def difference(left, right):
    return None if left is None or right is None else left - right


def effective_rates(card, factor, stamp):
    # Resolve absolute vs factor-adjusted prices in the real shared SDK,
    # not by multiplying an absolute tariff by the backend factor again.
    prices_per_million = (card.input_cost(1_000_000, stamp),
                          card.cache_read_cost(1_000_000, stamp),
                          card.cache_write_cost(1_000_000, "5m", stamp),
                          card.cache_write_cost(1_000_000, "1h", stamp),
                          card.output_cost(1_000_000))
    result = {}
    for lane, native in zip(LANES, prices_per_million):
        price = native * factor * 1000
        # Only the built-in fixture's whole nano-dollar rates are supported.
        # Do not silently round a real operator tariff to this grid.
        if not isfinite(price) or price < 0 or not isclose(price, round(price), abs_tol=1e-8, rel_tol=0):
            raise ValueError("fixture rate must be exact whole nano-USD/token")
        result[lane] = {"nanoUsdPerToken": round(price),
                        "source": "declared" if card.pair_tariff is not None else "inferred"}
    return result


def ledger(tokens, rates):
    if len(tokens) != len(LANES):
        raise ValueError("fixture expects five disjoint token counts")
    lanes = {}
    for lane, n in zip(LANES, tokens):
        rate = rates[lane]["nanoUsdPerToken"]
        count(n)
        # No tokens billed in an unknown-rate bucket is a known zero.
        charge = 0 if n == 0 else None if rate is None else n * rate
        lanes[lane] = {"tokens": n, **rates[lane], "forecastNanoUsd": charge}
    charges = [row["forecastNanoUsd"] for row in lanes.values()]
    return {"lanes": lanes, "knownSubtotalNanoUsd": sum(c for c in charges if c is not None),
            "forecastNanoUsd": total(charges)}


def partition(prefix, inputs, outputs, match, long_write, bill_writes, cache):
    for n in (prefix, inputs, outputs, match, long_write):
        count(n)
    if prefix > inputs or match > prefix or long_write > prefix - match:
        raise ValueError("inconsistent prefix, read or write totals")
    if type(bill_writes) is not bool:
        raise ValueError("billWrites must be explicit boolean")
    cacheable = cache.can_cache(prefix) and bool(cache.ttl_options)
    if not cacheable:
        if match or long_write:
            raise ValueError("cache evidence/write tier contradicts cache minimum")
        return (inputs, 0, 0, 0, outputs)
    misses = prefix - match
    if long_write and (not bill_writes or "1h" not in cache.ttl_options
                       or (long_write < misses and not cache.supports_mixed_ttl)):
        raise ValueError("unsupported mixed/long write tier")
    if bill_writes:
        if misses > long_write and "5m" not in cache.ttl_options:
            raise ValueError("unsupported short write tier")
        return (inputs - prefix, match, misses - long_write, long_write, outputs)
    # Automatic-cache misses billed as ordinary input, never a second write.
    return (inputs - match, match, 0, 0, outputs)


def candidate(work, scenario, plan, card, rates):
    defaults = work["defaults"]
    prefix, inputs, outputs = (scenario.get(k, defaults[k]) for k in ("prefix", "input", "output"))
    calls = count(plan.get("calls", scenario.get("calls", defaults["calls"])), minimum=1)
    state = work["states"][plan["state"]]
    match = state["matching"]
    if match is None:
        if state["source"] != "unknown" or "assumeMatching" not in plan:
            raise ValueError("unknown reuse requires an explicit planning assumption")
        match = plan["assumeMatching"]
    elif "assumeMatching" in plan:
        raise ValueError("cannot override known fixture evidence with an assumption")
    bill_writes = plan.get("billWrites", True)
    long_write = plan.get("longWrite", 0)
    unknown = plan.get("unknownRate")
    if unknown is not None:
        # Diagnostic-only missing-rate sensitivity, not a partially valid fleet tariff.
        if unknown not in LANES:
            raise ValueError("unknown fixture lane")
        rates = {**rates, unknown: {"nanoUsdPerToken": None, "source": "unknown"}}
    first_tokens = partition(prefix, inputs, outputs, match, long_write, bill_writes, card.cache)
    can_cache = card.cache.can_cache(prefix) and bool(card.cache.ttl_options)
    future_tokens = partition(prefix, inputs, outputs, prefix if can_cache else 0, 0, bill_writes, card.cache)
    first, future = ledger(first_tokens, rates), ledger(future_tokens, rates)
    prefix_tokens = (first_tokens[0] - (inputs - prefix), *first_tokens[1:4], 0)
    first_prefix = ledger(prefix_tokens, rates)["forecastNanoUsd"]
    # Only intended successful calls are included in `calls`. One declared
    # extra failed attempt can precede the retry, with its own token counters.
    # It does not change the cache forecast; unknown billing is not zero.
    failed = None
    if "failedAttempt" in plan:
        counters = plan["failedAttempt"]
        failed = {"outcome": "assumed-failed", "forecastNanoUsd": None, "lanes": None}
        if counters is not None:
            failed.update(ledger(counters, rates))
            if (sum(counters[:4]) > inputs or sum(counters[1:4]) > prefix
                    or (not can_cache and any(counters[1:4]))
                    or (not bill_writes and any(counters[2:4]))
                    or (counters[2] and "5m" not in card.cache.ttl_options)
                    or (counters[3] and "1h" not in card.cache.ttl_options)
                    or (counters[2] and counters[3] and not card.cache.supports_mixed_ttl)):
                raise ValueError("failed-attempt counters contradict fixture prompt/cache mode")
    first_cost, future_cost = first["forecastNanoUsd"], future["forecastNanoUsd"]
    following = 0 if calls == 1 else None if future_cost is None else (calls - 1) * future_cost
    task = total((first_cost, following, failed["forecastNanoUsd"] if failed is not None else 0))
    return {"pair": {"model_id": card.model_id, "backend_id": plan["backend"]},
            "cacheEvidence": {"state": plan["state"], **state, "plannedMatching": match,
                              "planningAssumption": match if state["matching"] is None else None},
            "prefixTokens": prefix, "inputTokens": inputs, "assumedOutputTokens": outputs,
            "cacheEligible": can_cache, "billWrites": bill_writes, "first": first,
            "firstPrefixForecastNanoUsd": first_prefix, "followingPerCall": future,
            "expectedSuccessfulCalls": calls, "expectedAttempts": calls + int(failed is not None),
            "extraFailedAttempt": failed, "wholeTaskForecastNanoUsd": task}


def comparison(row, stay):
    def delta(k):
        return difference(row[k], stay[k]) if stay else None
    def cost(plan, stage):
        return plan[stage]["forecastNanoUsd"]
    return {"firstRequestDeltaNanoUsd": difference(cost(row, "first"), cost(stay, "first")) if stay else None,
            "firstPrefixDeltaNanoUsd": delta("firstPrefixForecastNanoUsd"),
            "followingPerCallSavingNanoUsd": difference(cost(stay, "followingPerCall"), cost(row, "followingPerCall")) if stay else None,
            "wholeTaskDeltaNanoUsd": delta("wholeTaskForecastNanoUsd")}


def forecast(work, scenario, prices, backend_rows, stamp):
    # In this one-model fixture each plan key names an authorized exact pair.
    # Configured backends without a plan are NOT authorized by catalog membership.
    rows = {}
    for backend, plan in scenario["plans"].items():
        model, factor = backend_rows[backend]
        card, effective_factor = prices.pair_price(model, backend, factor)
        rates = effective_rates(card, effective_factor, stamp)
        rows[backend] = candidate(work, scenario, {**plan, "backend": backend}, card, rates)
    stay = scenario.get("stay")
    return {"eligiblePairs": [r["pair"] for r in rows.values()],
            "requestedStayBackend": stay, "eligibleStayPair": rows[stay]["pair"] if stay in rows else None,
            "candidates": {k: {**row, "vsStay": comparison(row, rows.get(stay))} for k, row in rows.items()}}


def legacy_probe(work, prices, backends, backend_rows, stamp):
    """Actual unchanged scorer plus a same-input arithmetic control."""
    model = work["fleet"]["models"][0]["model_id"]
    defaults = work["defaults"]
    router = Router(prices, backends)
    prefix, inputs, output = (defaults[k] for k in ("prefix", "input", "output"))
    # Actual scorer's request estimates use 4 characters/token here.
    messages = (Message("system", "x" * (4 * prefix)), Message("user", "y" * (4 * (inputs - prefix))))
    def request(eligible):
        return RoutingRequest(messages, workload=WorkloadClass.CHAT, session_id="cost-probe",
                              expected_turns=6, expected_gap_s=30,
                              constraints=Constraints(allowed_pairs=frozenset((model, b) for b in eligible)))
    prime = request(("A",))
    router.note_decision(prime, router.decide(prime, at_utc=stamp))
    decision_req = request(("A", "B"))
    decision = router.decide(decision_req, at_utc=stamp)
    # The actual scorer defaults to 500 output tokens; learned/task multipliers
    # are neutral here. A recorded route is not cache or execution evidence.
    actual = {"prefixTokens": router.engine.estimate_prefix_tokens(decision_req),
              "inputTokens": router.engine.estimate_total_tokens(decision_req),
              "estimatedOutputTokens": 500, "cacheHitBasis": "inferred-by-existing-policy",
              "selectedPair": {"model_id": decision.model_id, "backend_id": decision.backend_id},
              "candidates": [{"model_id": c.model_id, "backend_id": c.backend_id,
                              "estimateTurnUsd": c.cost_usd, "separateSwitchPenaltyUsd": c.switch_cost_usd,
                              "score": c.score, "reasons": c.reasons} for c in decision.candidates]}
    card, factor = prices.pair_price(model, "A", backend_rows["A"][1])
    # Use explicit matching token/output assumptions for a separate helper
    # control, NOT the recorded-session score above.
    old_turn = router.engine.estimate_turn_cost(card, prefix, 0, output, stamp, total_tokens=inputs) * factor
    absolute_write = prefix_cost(card, prefix, 1, at_utc=stamp, cost_factor=factor)
    return {"actualPythonScorer": actual, "coldAHelperControl": {
        "inputTokens": inputs, "prefixTokens": prefix, "assumedOutputTokens": output,
        "estimatedTurnUsd": old_turn, "absolutePrefixWriteUsd": absolute_write,
        "incorrectIfAddedUsd": old_turn + absolute_write,
        "ordinaryPrefixUsdAlreadyInTurn": card.input_cost(prefix, stamp) * factor}}


def run():
    work = json.loads((HERE / "cache-cost-v1.json").read_text(encoding="utf-8"))
    if work["schema"] != "llmrouter.cache-cost-workload.v1":
        raise ValueError("incompatible built-in workload")
    prices, backends = parse_fleet(work["fleet"])
    stamp = datetime.fromisoformat(work["atUtc"])
    backend_rows = {b["backend_id"]: (b["models"][0], b.get("cost_factor", 1)) for b in work["fleet"]["backends"]}
    return {"schema": "llmrouter.cache-cost-report.v1", "evidence": "hypothetical-token-forecasts",
            "workload": work, "scenarios": {
                name: forecast(work, s, prices, backend_rows, stamp) for name, s in work["scenarios"].items()},
            "legacyHeuristicsNotBills": legacy_probe(work, prices, backends, backend_rows, stamp)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="show all forecast buckets and assumptions")
    args = parser.parse_args()
    report = run()
    if args.json:
        print(json.dumps(report, sort_keys=True, allow_nan=False))
    else:
        print("Hypothetical token costs (USD) | ? = unknown | - = no eligible stay comparator")
        for name, scenario in report["scenarios"].items():
            print(name + ":")
            for backend, row in scenario["candidates"].items():
                cost = row["wholeTaskForecastNanoUsd"]
                first = row["first"]["forecastNanoUsd"]
                delta = row["vsStay"]["wholeTaskDeltaNanoUsd"]
                fmt = lambda n: "?" if n is None else f"{n / NANO_USD:.6f}"
                print(f"  {backend}: first {fmt(first)}, task {fmt(cost)}, vs stay "
                      f"{'-' if scenario['eligibleStayPair'] is None else fmt(delta)}")
        h = report["legacyHeuristicsNotBills"]["coldAHelperControl"]
        print(f"Cold A legacy estimate + absolute write = {h['incorrectIfAddedUsd']:.6f} (not a bill; double-counts ordinary prefix).")
