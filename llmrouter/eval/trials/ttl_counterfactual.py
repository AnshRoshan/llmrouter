"""Built-in exact-pair TTL counterfactual: fictional lifecycle, no dispatch."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
# Source checkout, including when invoked with Python's isolated mode.
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "llmrouter" / "scripts"))
from cache_cost import effective_rates, ledger, partition  # noqa: E402
from compile_fleet_tariffs import compile_catalog, read_pinned, sha256  # noqa: E402
from llmrouter import Constraints, Message, Router, RoutingRequest, WorkloadClass  # noqa: E402
from llmrouter.fleet_config import parse_fleet_json  # noqa: E402

BASE = ROOT / "docs/fleet-catalog.base.example.json"
CATALOG = ROOT / "docs/fleet-catalog.example.json"
BASE_SHA = "5d0768b401d785526b6a98fe82ded5652c7f32214c11a7af456c0e3da8e03b3c"
CATALOG_SHA = "6fcaa4ae01f33b1a70715ce2397c1b3ad2e79995cc341403a11d0be3c4b4fc33"
AT = "2026-01-01T00:00:00Z"
PAIRS = (("example/cloud-large", "cloud-region-a"),
         ("example/cloud-large", "cloud-region-b"))
NO_TIER_PAIR = ("example/local-small", "local-region-a")
TTL_SECONDS = {"5m": 300, "1h": 3600}
ORDINARY, OUTPUT = 100, 500
# Each named scenario uses *identical* inputs/events in its two independent arms.
# The optional eviction is a counterfactual event, not an extra provider call.
SCENARIOS = (
    ("gap600", 4000, (0, 600), True, ()),
    ("gap600-eviction", 4000, (0, 600), True, (590,)),
    ("short-before", 4000, (0, 299), True, ()),
    ("short-at", 4000, (0, 300), True, ()),
    ("long-before", 4000, (0, 3599), True, ()),
    ("long-at", 4000, (0, 3600), True, ()),
    ("refresh-sliding", 4000, (0, 299, 300), True, ()),
    ("refresh-fixed", 4000, (0, 299, 300), False, ()),
    ("below-minimum", 1023, (0, 600), True, ()),
    ("at-minimum", 1024, (0, 600), True, ()),
)


def arm(card, rates, tier, prefix, times, refresh, evictions):
    """All one unchanged prefix at one tier; synthetic, initially empty cache."""
    if tier not in card.cache.ttl_options:
        return {"status": "unsupported_tier", "cacheApplicable": None,
                "totalForecastNanoUsd": None, "rows": []}
    cacheable = card.cache.can_cache(prefix)
    expiry = None
    pending = iter(evictions)
    eviction = next(pending, None)
    rows = []
    for at in times:
        # At an equal timestamp, eviction precedes the virtual request.
        while eviction is not None and eviction <= at:
            expiry = None
            eviction = next(pending, None)
        before = expiry
        hit = cacheable and expiry is not None and at < expiry
        read = prefix if hit else 0
        long_write = prefix if cacheable and not hit and tier == "1h" else 0
        tokens = partition(prefix, prefix + ORDINARY, OUTPUT, read, long_write,
                           True, card.cache)
        charge = ledger(tokens, rates)
        if charge["forecastNanoUsd"] is None:
            raise ValueError("compiled fixture has an unknown positive-token charge")
        if cacheable and (not hit or refresh):
            expiry = at + TTL_SECONDS[tier]
        rows.append({"atSeconds": at, "expiryBeforeSeconds": before,
                     "expiryAfterSeconds": expiry,
                     "cacheEvent": "read" if hit else "write" if cacheable else "ordinary_only",
                     **charge})
    return {"status": "simulated", "cacheApplicable": cacheable, "rows": rows,
            "totalForecastNanoUsd": sum(row["forecastNanoUsd"] for row in rows)}


def pair_record(pair):
    return dict(zip(("model_id", "backend_id"), pair))


def simulate(pair, card, rates, scenario):
    name, prefix, times, refresh, evictions = scenario
    arms = {tier: arm(card, rates, tier, prefix, times, refresh, evictions)
            for tier in TTL_SECONDS}
    short, long = (arms[tier]["totalForecastNanoUsd"] for tier in ("5m", "1h"))
    delta = None if short is None or long is None else long - short
    return {"pair": pair_record(pair), "scenario": name, "prefixTokens": prefix,
            "ordinarySuffixTokens": ORDINARY, "outputTokens": OUTPUT,
            "timesSeconds": list(times), "refreshOnReadAssumption": refresh,
            "evictionSeconds": list(evictions), "arms": arms,
            "longMinusShortNanoUsd": delta}


def actual_sdk(artifact, pair, stamp):
    """Separate existing decision-only recommendation, not a simulated outcome."""
    prices, backends = parse_fleet_json(artifact.decode("utf-8"))
    router = Router(prices, backends)
    request = RoutingRequest((Message("system", "x" * 16000), Message("user", "y" * 400)),
                             workload=WorkloadClass.CHAT, session_id="fixture-ttl",
                             expected_turns=2, expected_gap_s=600,
                             constraints=Constraints(allowed_pairs=frozenset((pair,))))
    decision = router.decide(request, at_utc=stamp)
    if ((decision.model_id, decision.backend_id) != pair
            or router.engine.estimate_prefix_tokens(request) != 4000
            or router.engine.estimate_total_tokens(request) != 4100):
        raise ValueError("existing scorer does not match the pinned probe")
    return {"pair": pair_record(pair), "prefixTokens": 4000, "inputTokens": 4100,
            "expectedGapSeconds": 600, "expectedTurns": 2,
            "ttlBySegment": {k.value: v for k, v in decision.ttl_by_segment.items()}}


def run():
    base = read_pinned(BASE, BASE_SHA, "base")
    catalog = read_pinned(CATALOG, CATALOG_SHA, "catalog")
    artifact, review = compile_catalog(base, catalog, AT)
    digest = sha256(artifact)
    if digest != review["compiled_fleet_sha256"]:
        raise ValueError("compiler artifact digest mismatch")
    prices, backends = parse_fleet_json(artifact.decode("utf-8"))
    stamp = datetime.fromisoformat(AT.replace("Z", "+00:00"))
    cases, sensitivity = [], []
    for pair in (*PAIRS, NO_TIER_PAIR):
        model, backend = pair
        spec = backends.spec(backend)
        if not spec.supports(model):
            raise ValueError("fixture does not configure exact pair")
        card, factor = prices.pair_price(model, backend, spec.cost_factor)
        if pair in PAIRS and (card.pair_tariff is None or factor != 1):
            raise ValueError("fixture expected absolute deployment tariff")
        rates = effective_rates(card, factor, stamp)
        pair_cases = [simulate(pair, card, rates, s)
                      for s in (SCENARIOS if pair in PAIRS else SCENARIOS[:1])]
        cases.extend(pair_cases)
        if pair in PAIRS:
            nominal, evicted = (case["longMinusShortNanoUsd"] for case in pair_cases[:2])
            sensitivity.append({"pair": pair_record(pair),
                                "nominalDeltaNanoUsd": nominal,
                                "evictionDeltaNanoUsd": evicted,
                                "conditionalRangeNanoUsd": [min(nominal, evicted), max(nominal, evicted)],
                                "worlds": ["gap600", "gap600-eviction"]})
    return {"schema": "llmrouter.ttl-counterfactual-report.v1",
            "evidence": "synthetic-fixed-workload-forecasts-not-billing",
            "asOfUtc": AT, "baseFleetSha256": BASE_SHA, "catalogSha256": CATALOG_SHA,
            "compiledFleetSha256": digest, "ttlSeconds": TTL_SECONDS,
            "assumptions": {"oneUnchangedPrefix": True, "initiallyCold": True,
                            "exactPairFixedAcrossArms": True, "physicalCacheResidency": "unknown",
                            "worldWeights": None, "sensitivityIsExhaustive": False},
            "cases": cases, "twoWorldSensitivity": sensitivity,
            "existingDecisionOnlyProbe": [actual_sdk(artifact, p, stamp) for p in PAIRS]}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.parse_args()
    try:
        output = json.dumps(run(), sort_keys=True, allow_nan=False, separators=(",", ":"))
    except (ValueError, OSError, OverflowError):
        print("TTL counterfactual: invalid pinned fixture or forecast", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
