"""Predeclared synthetic tariff and cache scenarios for the matched replay.

Every rate, minimum, TTL and virtual time here is made up for the fixture.
None is a provider's price or behavior, and no card is chosen by its outcome.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
import math
from typing import Any, Mapping

Record = dict[str, Any]
TTL_SECONDS = {"5m": 300, "1h": 3600}
RATE_FIELDS = ("input_per_mtok", "output_per_mtok", "cache_read_per_mtok",
               "cache_write_5m_per_mtok", "cache_write_1h_per_mtok")
COUNTERS = ("input_tokens", "cache_read_tokens", "cache_write_tokens",
            "cache_write_1h_tokens", "output_tokens")


@dataclass(frozen=True)
class Backend:
    """What one fixture backend charges per million tokens, and its one cache lifetime."""

    rates: Mapping[str, float]
    ttl: str | None  # a key of TTL_SECONDS; None: this backend caches nothing


@dataclass(frozen=True)
class Scenario:
    summary: str
    primary: Backend
    alternate: Backend
    turn_at_s: tuple[int, int, int, int]
    min_cacheable_tokens: int = 32
    # Sessions whose prefix the alternate backend holds at virtual time 0.
    prewarmed: tuple[str, ...] = ()

    @property
    def backends(self) -> dict[str, Backend]:
        return {"local-primary": self.primary, "local-alternate": self.alternate}

    def at_s(self, case: Record) -> int:
        """Virtual time of a case. The outage comes with the last turn."""
        turn = 4 if case["expect_failure"] else int(case["case_id"].rsplit("-t", 1)[1])
        return self.turn_at_s[turn - 1]

    def card(self) -> Record:
        """The whole declaration, for the manifest."""
        return {
            "summary": self.summary,
            "backends": {name: {"rates": dict(b.rates), "ttl": b.ttl}
                         for name, b in self.backends.items()},
            "turn_at_s": list(self.turn_at_s),
            "min_cacheable_tokens": self.min_cacheable_tokens,
            "prewarmed": {"local-alternate": list(self.prewarmed)},
        }


def _rates(input_: float, output: float, read: float, write_5m: float, write_1h: float) -> Record:
    return dict(zip(RATE_FIELDS, (input_, output, read, write_5m, write_1h)))


_CACHING = _rates(1.0, 2.0, 0.1, 1.25, 2.0)

SCENARIOS: dict[str, Scenario] = {
    "equal-neutral": Scenario(
        "Every input bucket costs the same on both backends, so no route can win on cost.",
        primary=Backend(_rates(1.0, 2.0, 1.0, 1.0, 1.0), "5m"),
        alternate=Backend(_rates(1.0, 2.0, 1.0, 1.0, 1.0), "5m"),
        turn_at_s=(0, 60, 120, 180)),
    "warm-expensive-cold-cheap": Scenario(
        "The backend at twice the price already holds both long prefixes; the cheap one is cold.",
        primary=Backend(_CACHING, "5m"),
        alternate=Backend(_rates(2.0, 4.0, 0.2, 2.5, 4.0), "5m"),
        turn_at_s=(0, 60, 120, 180), prewarmed=("s01", "s02")),
    "mixed-ttl": Scenario(
        "5m against 1h entries, with other read and write rates, and a pause of 20 minutes after turn 2.",
        primary=Backend(_CACHING, "5m"),
        alternate=Backend(_rates(1.0, 2.0, 0.05, 1.25, 2.0), "1h"),
        turn_at_s=(0, 120, 1320, 1440)),
    "below-minimum": Scenario(
        "Every prefix is under the minimum of one backend, and the other caches nothing.",
        primary=Backend(_CACHING, "5m"),
        alternate=Backend(_rates(0.8, 2.0, 0.8, 0.8, 0.8), None),
        turn_at_s=(0, 60, 120, 180), min_cacheable_tokens=4096),
    "hidden-expiry": Scenario(
        "Each turn comes after the 5m entry expired, so the caching backend charges its write premium every time.",
        primary=Backend(_CACHING, "5m"),
        alternate=Backend(_rates(1.1, 2.0, 1.1, 1.1, 1.1), None),
        turn_at_s=(0, 600, 1200, 1800)),
}


def scenario_fleet(base: Record, scenario: Scenario) -> Record:
    """The fixture fleet with the rates of the scenario, as the sidecar and the SDK get them."""
    fleet = copy.deepcopy(base)
    fleet["schema"] = "llmrouter-fleet-v2"
    model, = fleet["models"]
    model.update({k: scenario.primary.rates[k] for k in ("input_per_mtok", "output_per_mtok")})
    ttls = {b.ttl for b in scenario.backends.values()} - {None}
    model["cache"].update({
        "read_mult": _ratio(scenario.primary, "cache_read_per_mtok"),
        "write_mult_5m": _ratio(scenario.primary, "cache_write_5m_per_mtok"),
        "write_mult_1h": _ratio(scenario.primary, "cache_write_1h_per_mtok"),
        "min_cacheable_tokens": scenario.min_cacheable_tokens,
        "ttl_options": sorted(ttls | {"5m"}, key=TTL_SECONDS.__getitem__),
    })
    for backend in fleet["backends"]:
        if backend["backend_id"] in scenario.backends:
            backend["cost_factor"] = 1  # the exact pair rates below hold instead
    fleet["pair_tariffs"] = [
        {"model_id": model["model_id"], "backend_id": name, **backend.rates}
        for name, backend in scenario.backends.items()
    ]
    return fleet


def _ratio(backend: Backend, name: str) -> float:
    return backend.rates[name] / backend.rates["input_per_mtok"]


@dataclass
class Clock:
    """Virtual seconds, shared by the providers of one policy run. The sidecar and the SDK never see it."""

    now_s: float = 0


@dataclass
class CacheMeter:
    """Usage hook of a `LocalProvider`: one lifetime per backend, renewed by each read."""

    ttl_s: int | None
    min_tokens: int
    clock: Clock
    expires: dict[str, float] = field(default_factory=dict)

    @classmethod
    def of(cls, scenario: Scenario, backend: str, clock: Clock, prefixes: Mapping[str, str]) -> "CacheMeter":
        """`prefixes`: the prefix ID of each session, to start with the prewarmed ones."""
        ttl = scenario.backends[backend].ttl
        meter = cls(TTL_SECONDS[ttl] if ttl else None, scenario.min_cacheable_tokens, clock)
        if backend == "local-alternate" and meter.ttl_s:
            meter.expires = {prefixes[session]: meter.ttl_s for session in scenario.prewarmed}
        return meter

    def __call__(self, prefix_id: str, prefix_tokens: int, total_input: int) -> Record:
        read = write = 0
        if self.ttl_s and prefix_tokens >= self.min_tokens:
            if self.clock.now_s < self.expires.get(prefix_id, -math.inf):
                read = prefix_tokens
            else:
                write = prefix_tokens
            self.expires[prefix_id] = self.clock.now_s + self.ttl_s
        return {"input_tokens": total_input - read - write, "cache_read_tokens": read,
                "cache_write_tokens": write,
                "cache_write_1h_tokens": write if self.ttl_s == TTL_SECONDS["1h"] else 0}


def fixture_charge(rates: Mapping[str, Any], call: Mapping[str, Any]) -> float | None:
    """Synthetic USD of one logged fixture call. None: a counter or a rate is missing or invalid.

    The fixture answers a 503 before any inference and logs zeros for it, so
    that charge is a known zero. A 503 with usage breaks that contract, and
    another status says nothing about its charge: neither has a known one.
    """
    if call.get("status") not in (200, 503):
        return None
    counts = [call.get(k) for k in COUNTERS]
    prices = [rates.get(k) for k in RATE_FIELDS]
    if any(type(n) is not int or n < 0 for n in counts):
        return None
    if any(type(p) not in (int, float) or p < 0 for p in prices):
        return None
    if call["status"] == 503 and any(counts):
        return None
    ordinary, read, write, write_1h, output = counts
    if write_1h > write:
        return None
    input_, out, read_rate, write_5m_rate, write_1h_rate = prices
    try:
        if not all(map(math.isfinite, prices)):
            return None
        # The 1h writes are a part of the writes: each token is charged once.
        total = math.fsum((ordinary * input_, read * read_rate, (write - write_1h) * write_5m_rate,
                           write_1h * write_1h_rate, output * out)) / 1_000_000
    except OverflowError:  # an int past the range of a float, or a sum past it
        return None
    return total if math.isfinite(total) else None
