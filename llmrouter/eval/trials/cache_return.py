"""Synthetic cache re-entry trial; no external input, model execution or live pricing."""
import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

# Source-checkout tool: use the actual adjacent routing engine, not an installed version.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
from llmrouter import (BackendRegistry, BackendSpec, CacheSemantics, Constraints,
                       Message, PriceCard, PriceRegistry, Router, RoutingRequest, WorkloadClass)


@dataclass(frozen=True)
class Event:
    # A synthetic cache change and its optional reporting time, not a billed attempt.
    at: int
    route: str
    matched: int
    accepted: int | None


class World:
    """One model of a sliding TTL for a single, unchanged, cacheable prefix."""
    def __init__(self, work, events):
        self.ttl = work["ttlSeconds"]
        self.history = [Event(*row) for row in [*work["initial"], *events]]

    def latest(self, t, route, *, visible):
        changes = (e for e in self.history if e.route == route and e.at <= t)
        if visible:
            changes = (e for e in changes if e.accepted is not None and e.accepted <= t)
        # A late, older report must not overwrite a newer visible observation.
        return max(changes, key=lambda e: e.at, default=None)

    def matching(self, t, route, *, visible):
        last = self.latest(t, route, visible=visible)
        if last is not None and t - last.at < self.ttl:
            return last.matched
        # Expired evidence is unknown; the fixture's virtual cache really did expire.
        return None if visible else 0


def cost(work, route, matched):
    rates = work["ratesNanoUsdPerToken"][route]
    return matched * rates["read"] + (work["prefixTokens"] - matched) * rates["write"]


def view_at(work, world, t, eligible):
    return {r: world.matching(t, r, visible=True) for r in eligible}


def evidence_pick(work, view, unknown_match=0):
    # Missing evidence gets a *planning assumption*, never a reported observation.
    return min(view, key=lambda r: cost(work, r, unknown_match if view[r] is None else view[r]),
               default=None)


class RecordedRouter:
    """Real SDK decisions/legacy prediction pin; no delivery or cache feedback."""
    def __init__(self, work):
        self.pairs = {r: (f"fixture-model-{r}", f"fixture-backend-{r}")
                      for r in work["ratesNanoUsdPerToken"]}
        cards, backends = {}, []
        for r, (m, b) in self.pairs.items():
            rates = work["ratesNanoUsdPerToken"][r]
            # Base input 3 and 1 USD/M respectively; fictional write is 1.25x.
            ordinary = rates["write"] / 1250
            cards[m] = PriceCard(m, ordinary, 0., quality_prior={"chat": .8},
                                p50_latency_ms=100, cache=CacheSemantics(
                                    read_mult=rates["read"] / 1000 / ordinary,
                                    write_mult_5m=1.25))
            backends.append(BackendSpec(b, models=(m,)))
        self.router = Router(PriceRegistry(cards), BackendRegistry(backends))
        self.messages = (Message("system", "x" * (4 * work["prefixTokens"])), Message("user", "next"))
        self.previous_time = None

    def pick(self, eligible, t):
        if not eligible:
            return None
        req = RoutingRequest(self.messages, session_id="trial", workload=WorkloadClass.CHAT,
                             expected_turns=4, expected_gap_s=(
                                 None if self.previous_time is None else t - self.previous_time),
                             constraints=Constraints(allowed_pairs=frozenset(self.pairs[r] for r in eligible)))
        self.previous_time = t
        d = self.router.decide(req, at_utc=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=t))
        self.router.note_decision(req, d)
        return next(r for r in eligible if self.pairs[r] == (d.model_id, d.backend_id))


POLICIES = ("fixed-A", "prefer-A", "nominal-cold-price", "recorded-router", "experimental-evidence")


def simulate(work, scenario, policy):
    world = World(work, scenario.get("events", []))
    router = RecordedRouter(work) if policy == "recorded-router" else None
    failed = {(t, r): price for t, r, price in scenario.get("failures", [])}
    rows = []
    for t, pool in work["schedules"][scenario["schedule"]]:
        eligible = list(pool)
        view = view_at(work, world, t, eligible)
        if router is not None:
            route = router.pick(eligible, t)
        elif policy == "fixed-A":
            route = "A" if "A" in eligible else None
        elif policy == "prefer-A":
            route = min(eligible, default=None)
        elif policy == "nominal-cold-price":
            route = min(eligible, key=lambda r: cost(work, r, 0), default=None)
        elif policy == "experimental-evidence":
            route = evidence_pick(work, view)
        else:
            raise ValueError("unknown trial policy")
        attempts = []
        served = None
        charge = 0  # An abstention has no attempt, not a successful zero-cost turn.
        if route is not None:
            if (t, route) in failed:
                charge = failed[t, route]
                attempts.append({"route": route, "outcome": "failed", "prefixNanoUsd": charge})
            else:
                hits = world.matching(t, route, visible=False)
                charge = cost(work, route, hits)
                attempts.append({"route": route, "outcome": "served", "readTokens": hits,
                                 "writtenTokens": work["prefixTokens"] - hits, "prefixNanoUsd": charge})
                served = route
                world.history.append(Event(t, route, work["prefixTokens"], t))
        rows.append({"time": t, "eligible": eligible, "visibleMatchingTokens": view,
                     "selected": route, "attempts": attempts, "served": served, "prefixNanoUsd": charge})
    total = None if any(row["prefixNanoUsd"] is None for row in rows) else sum(row["prefixNanoUsd"] for row in rows)
    return {"turns": rows, "totalPrefixNanoUsd": total,
            "completed": all(row["served"] is not None for row in rows)}


def snapshots(work):
    # Independent last-turn what-ifs. Looking at t=301 must not warm the t=539 fixture.
    spec = work["snapshots"]
    report = {}
    for name, events in spec["worlds"].items():
        world = World(work, spec["commonEvents"] + events)
        rows = []
        for t in spec["times"]:
            view = view_at(work, world, t, "AB")
            evidence = {r: world.latest(t, r, visible=True) for r in view}
            rows.append({"time": t, "visibleMatchingTokens": view,
                         "evidenceAgeSeconds": {r: t - e.at if e else None for r, e in evidence.items()},
                         "selected": evidence_pick(work, view),
                         "selectedIfUnknownFullyWarm": evidence_pick(work, view, work["prefixTokens"]),
                         "ifChosenPrefixNanoUsd": {r: cost(work, r, world.matching(t, r, visible=False))
                                                    for r in "AB"}})
        report[name] = rows
    return report


def run():
    work = json.loads((HERE / "cache-return-v1.json").read_text(encoding="utf-8"))
    if work["schema"] != "llmrouter.cache-return-workload.v1":
        raise ValueError("incompatible built-in workload")
    return {"schema": "llmrouter.cache-return-report.v1", "evidence": "simulated-prefix-only",
            "workload": work, "sessions": {
                name: {p: simulate(work, scenario, p) for p in POLICIES}
                for name, scenario in work["sessions"].items()}, "hypotheticalSnapshots": snapshots(work)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="include every simulated attempt and snapshot")
    args = parser.parse_args()
    report = run()
    if args.json:
        print(json.dumps(report, sort_keys=True, allow_nan=False))
    else:
        print("Synthetic prefix-only USD | * = incomplete task | ? = unknown charge")
        print("scenario", *POLICIES, sep="\t")
        for name, cases in report["sessions"].items():
            cells = []
            for p in POLICIES:
                charge = cases[p]["totalPrefixNanoUsd"]
                cells.append(("?" if charge is None else f"{charge / 1e9:.5f}") +
                             ("" if cases[p]["completed"] else "*"))
            print(name, *cells, sep="\t")
        print("Decision at t=301 (missing evidence planned as cold):",
              ", ".join(f"{name}: {rows[0]['selected']}" for name, rows in report["hypotheticalSnapshots"].items()))
