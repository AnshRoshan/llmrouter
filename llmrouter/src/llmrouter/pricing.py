"""Pricing and cache semantics.

The multipliers below were verified on 2026-09-12 against primary documentation
(see the research dossier, SOURCES.md §G/§H). **Absolute $/token figures go stale
fast** — treat the bundled cards as defaults and override them.

Two facts that the price registry must encode and most routers get wrong:

1. Cache discount is **per model, not per provider**. OpenAI's discount is 50% on
   gpt-4o/4.1 and 90% on GPT-5.x. Branching on `provider` is a bug.
2. Anthropic charges a cache **write** premium (1.25× for 5m, 2.0× for 1h);
   OpenAI pre-GPT-5.6 charges **no write premium at all**. This single field is
   what decides whether a mid-session model switch is cheap or expensive.
3. (2026-10 landscape check) The **cache discount can dwarf the model-price
   gap**: DeepSeek bills cache hits ~30× under misses, Gemini's implicit cache
   is 90% off, Kimi ~80% off. A 5×-cheaper model with a cold cache can lose to
   a warm-cache expensive one — which is exactly the trade this package
   prices. See `research/11-market-landscape-2026.md`.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Mapping, Sequence, TYPE_CHECKING

from .types import DeploymentClass

if TYPE_CHECKING:
    from .adapters import Usage


@dataclass(frozen=True)
class CacheSemantics:
    """How one model's prompt cache behaves. Per model, never per provider."""

    read_mult: float = 0.10
    """Cache read as a multiple of base input price. 0.10 = 90% off."""

    write_mult_5m: float = 1.25
    """5-minute cache write multiplier. 1.0 means no write premium (OpenAI)."""

    write_mult_1h: float = 2.00
    """1-hour cache write multiplier."""

    min_cacheable_tokens: int = 1024
    """Below this prefix length no cache entry is created, so affinity is moot."""

    ttl_options: tuple[str, ...] = ("5m",)
    """Which TTL tiers exist. Do not model what the provider lacks."""

    ttl_refreshes_on_hit: bool = True
    """Anthropic: True. An active session never expires on the 5m tier."""

    supports_mixed_ttl: bool = False
    """Anthropic: True, with the constraint that longer TTL must precede shorter."""

    max_breakpoints: int = 4

    invalidating_fields: frozenset[str] = frozenset()
    """Request fields that are part of the cache key. Changing them mid-session
    costs a full prefix rewrite — see Rule F."""

    explicit_cache_key_param: str | None = None
    """OpenAI exposes `prompt_cache_key` so the provider does affinity routing
    for you. Anthropic has no equivalent."""

    def write_mult(self, ttl: str) -> float:
        if ttl == "1h":
            return self.write_mult_1h
        return self.write_mult_5m

    def can_cache(self, prefix_tokens: int) -> bool:
        return prefix_tokens >= self.min_cacheable_tokens


@dataclass(frozen=True)
class PairTariff:
    """Complete flat USD/Mtok rate override for one exact configured pair.

    These are operator-supplied decision assumptions, not billing observations.
    In particular, zero is a real rate and is not the absence of a tariff.
    """

    model_id: str
    backend_id: str
    input_per_mtok: float
    output_per_mtok: float
    cache_read_per_mtok: float
    cache_write_5m_per_mtok: float
    cache_write_1h_per_mtok: float

    def __post_init__(self) -> None:
        if (type(self.model_id) is not str or not self.model_id
                or type(self.backend_id) is not str or not self.backend_id):
            raise ValueError("pair tariff requires exact nonempty identifiers")
        rates = (self.input_per_mtok, self.output_per_mtok, self.cache_read_per_mtok,
                 self.cache_write_5m_per_mtok, self.cache_write_1h_per_mtok)
        if any(type(rate) not in (int, float) or not 0 <= rate <= 1_000_000_000
               for rate in rates):
            raise ValueError("pair tariff rates must be between zero and 1e9 USD/Mtok")


@dataclass(frozen=True)
class PriceCard:
    model_id: str
    input_per_mtok: float
    output_per_mtok: float
    cache: CacheSemantics = field(default_factory=CacheSemantics)
    context_window: int = 200_000
    supports_tools: bool = True
    supports_vision: bool = False
    deployment: DeploymentClass = DeploymentClass.API
    residency_tags: frozenset[str] = frozenset()
    # Quality prior per workload class, 0..1. Calibrate these on your own traffic;
    # the bundled values are placeholders, NOT benchmarks.
    quality_prior: Mapping[str, float] = field(default_factory=dict)
    p50_latency_ms: float = 800.0
    #: Price-per-task factors. Cognition's Fusion data shows a model costing 275%
    #: more per token can be 2% CHEAPER per task, because stronger models are more
    #: token-efficient and generate fewer rework rounds. `tokens x $/token` alone
    #: cannot express that, so these scale the effective cost.
    token_efficiency: float = 1.0
    """Tokens needed per unit of work, relative to a 1.0 baseline. <1 = more
    efficient, so fewer tokens per task and lower real cost."""
    rework_factor: float = 1.0
    """>1 means output often needs correction, multiplying downstream cost."""

    off_peak_input_mult: float = 1.0
    """Input-price multiplier outside `peak_windows_utc`. DeepSeek bills
    off-peak at half of peak; 1.0 = no time-of-day pricing. Input-side only —
    output pricing is not observed to vary by window."""

    peak_windows_utc: tuple[tuple[int, int], ...] = ()
    """Peak windows in minutes-since-midnight UTC, inclusive start / exclusive
    end. Outside ALL windows (and outside Mon-Fri when `peak_weekdays_only`)
    the off-peak multiplier applies. Empty tuple = flat pricing."""

    peak_weekdays_only: bool = True
    """True: weekends are always off-peak (DeepSeek's schedule)."""

    # Only present on an effective pair card returned by the registry.
    # Cache semantics/capabilities are still those of the base model.
    pair_tariff: PairTariff | None = None

    def __post_init__(self) -> None:
        tariff = self.pair_tariff
        if tariff is not None and (
            type(tariff) is not PairTariff or tariff.model_id != self.model_id
            or self.input_per_mtok != tariff.input_per_mtok
            or self.output_per_mtok != tariff.output_per_mtok
            or self.off_peak_input_mult != 1.0 or self.peak_windows_utc
        ):
            raise ValueError("effective pair card must use its complete flat tariff")

    def with_pair_tariff(self, tariff: PairTariff) -> PriceCard:
        if type(tariff) is not PairTariff or tariff.model_id != self.model_id:
            raise ValueError("pair tariff model does not match price card")
        return replace(
            self, input_per_mtok=tariff.input_per_mtok,
            output_per_mtok=tariff.output_per_mtok,
            off_peak_input_mult=1.0, peak_windows_utc=(), pair_tariff=tariff,
        )

    @property
    def task_cost_multiplier(self) -> float:
        """Effective cost per TASK relative to sticker price per token."""
        return self.token_efficiency * self.rework_factor

    def quality(self, workload: str) -> float:
        return float(self.quality_prior.get(workload, 0.5))

    # ---- time of day ----------------------------------------------------- #
    def is_peak(self, at_utc: datetime) -> bool:
        """True when `at_utc` (must be UTC) falls inside a peak window."""
        if not self.peak_windows_utc:
            return False
        if self.peak_weekdays_only and at_utc.weekday() >= 5:
            return False
        minute_of_day = at_utc.hour * 60 + at_utc.minute
        return any(start <= minute_of_day < end
                   for start, end in self.peak_windows_utc)

    def input_multiplier(self, at_utc: datetime | None = None) -> float:
        """Input-price multiplier at `at_utc`. `None` means "unknown / make it
        deterministic": callers who do not opt into time-of-day pricing get
        list price, never a silent discount."""
        if at_utc is None or not self.peak_windows_utc or self.is_peak(at_utc):
            return 1.0
        return self.off_peak_input_mult

    # ---- money ---------------------------------------------------------- #
    def effective_input_per_mtok(self, at_utc: datetime | None = None) -> float:
        return self.input_per_mtok * self.input_multiplier(at_utc)

    def input_cost(self, tokens: int, at_utc: datetime | None = None) -> float:
        return tokens / 1_000_000 * self.effective_input_per_mtok(at_utc)

    def output_cost(self, tokens: int) -> float:
        return tokens / 1_000_000 * self.output_per_mtok

    def cache_read_cost(self, tokens: int,
                        at_utc: datetime | None = None) -> float:
        if self.pair_tariff is not None:
            return tokens / 1_000_000 * self.pair_tariff.cache_read_per_mtok
        return self.input_cost(tokens, at_utc) * self.cache.read_mult

    def cache_write_cost(self, tokens: int, ttl: str = "5m",
                         at_utc: datetime | None = None) -> float:
        if self.pair_tariff is not None:
            rate = (self.pair_tariff.cache_write_1h_per_mtok if ttl == "1h"
                    else self.pair_tariff.cache_write_5m_per_mtok)
            return tokens / 1_000_000 * rate
        return self.input_cost(tokens, at_utc) * self.cache.write_mult(ttl)

    def usage_cost(self, usage: Usage,
                   at_utc: datetime | None = None) -> float:
        """Estimate token charges at this card's configured rates.

        The counters are observed, but rates/TTL tiers may be estimates:
        this is not a provider invoice. Cache misses used only for affinity
        are not billed twice. A reported 1h write count is a subset of total
        writes; when the provider omits the split, use the default write rate.
        """
        writes_1h = max(0, min(usage.cache_write_tokens,
                               usage.cache_write_1h_tokens or 0))
        return (
            self.input_cost(usage.input_tokens, at_utc)
            + self.cache_read_cost(usage.cache_read_tokens, at_utc)
            + self.cache_write_cost(usage.cache_write_tokens - writes_1h,
                                    at_utc=at_utc)
            + self.cache_write_cost(writes_1h, "1h", at_utc)
            + self.output_cost(usage.output_tokens)
        )


# --------------------------------------------------------------------------- #
# Bundled defaults
# --------------------------------------------------------------------------- #
# Cache semantics verified 2026-09-12 against primary docs.
ANTHROPIC_CACHE = CacheSemantics(
    read_mult=0.10,
    write_mult_5m=1.25,
    write_mult_1h=2.00,
    min_cacheable_tokens=1024,
    ttl_options=("5m", "1h"),
    ttl_refreshes_on_hit=True,
    supports_mixed_ttl=True,
    max_breakpoints=4,
    invalidating_fields=frozenset(
        {"model", "thinking", "tool_choice", "images", "output_config.effort"}
    ),
    explicit_cache_key_param=None,
)

# Haiku-class models have a higher cache floor.
ANTHROPIC_CACHE_SMALL = replace(ANTHROPIC_CACHE, min_cacheable_tokens=4096)

# Legacy OpenAI (gpt-4o / 4.1): automatic, 50% discount, NO write premium.
OPENAI_CACHE_LEGACY = CacheSemantics(
    read_mult=0.50,
    write_mult_5m=1.00,
    write_mult_1h=1.00,
    min_cacheable_tokens=1024,
    ttl_options=("5m",),
    ttl_refreshes_on_hit=True,
    supports_mixed_ttl=False,
    max_breakpoints=0,
    invalidating_fields=frozenset({"model"}),
    explicit_cache_key_param="prompt_cache_key",
)

# Current OpenAI (GPT-5.x): 90% discount, still no write premium pre-5.6.
OPENAI_CACHE_CURRENT = replace(OPENAI_CACHE_LEGACY, read_mult=0.10)

# GPT-5.6-era OpenAI: explicit cache-write pricing (three billing buckets:
# input / cache-read / cache-write), so a write premium now exists where
# legacy models had none. The 1.25× magnitude below is a PLACEHOLDER — the
# bucket exists but the exact multiplier was not verifiable from primary
# docs at write time; override it with the number on your invoice.
OPENAI_CACHE_WRITE = replace(OPENAI_CACHE_CURRENT, write_mult_5m=1.25)

# DeepSeek: automatic context caching, hit tokens ~30x cheaper than misses
# (read_mult ≈ 1/30), no write premium, caches form from 64-token prefixes.
# Their SGLang cache-aware load balancing is the canonical self-hosted
# analogue of this package's affinity layer.
DEEPSEEK_CACHE = CacheSemantics(
    read_mult=1 / 30,
    write_mult_5m=1.00,
    write_mult_1h=1.00,
    min_cacheable_tokens=64,
    ttl_options=("5m",),
    ttl_refreshes_on_hit=True,
    supports_mixed_ttl=False,
    max_breakpoints=0,
    invalidating_fields=frozenset({"model"}),
    explicit_cache_key_param=None,
)

# DeepSeek peak/off-peak billing: off-peak input is HALF of peak. Windows are
# 01:00-04:00 and 06:00-10:00 UTC, Mon-Fri (from the research dossier — verify
# against current docs before trusting); everything else, including all of
# Saturday and Sunday, is off-peak. Encoded in minutes-since-midnight UTC.
DEEPSEEK_OFF_PEAK_MULT = 0.5
DEEPSEEK_PEAK_WINDOWS_UTC = ((60, 240), (360, 600))

# Gemini: implicit caching, 90% off cached tokens (raised from 75%), 2048-token
# minimum prefix, 5m TTL that refreshes on hit. Explicit caching adds a storage
# fee and is a different lever — model it via a custom CacheSemantics.
GEMINI_CACHE = CacheSemantics(
    read_mult=0.10,
    write_mult_5m=1.00,
    write_mult_1h=1.00,
    min_cacheable_tokens=2048,
    ttl_options=("5m",),
    ttl_refreshes_on_hit=True,
    supports_mixed_ttl=False,
    max_breakpoints=0,
    invalidating_fields=frozenset({"model"}),
    explicit_cache_key_param=None,
)

# Kimi (Moonshot): billed cache-hit tier around 80% off list. Moonshot's
# cache pricing is documented inconsistently across models (K3 ~$0.30/M hit
# on a $3/M input = 0.10; K2.6 $0.15 on $0.75 = 0.20) — this card encodes
# the 0.20 tier; verify against your invoice before trusting the $.
KIMI_CACHE = CacheSemantics(
    read_mult=0.20,
    write_mult_5m=1.00,
    write_mult_1h=1.00,
    min_cacheable_tokens=1024,
    ttl_options=("5m",),
    ttl_refreshes_on_hit=True,
    supports_mixed_ttl=False,
    max_breakpoints=0,
    invalidating_fields=frozenset({"model"}),
    explicit_cache_key_param=None,
)

# Self-hosted (vLLM APC): compute optimization, not a billed tier. No write
# premium, and reads are not separately priced — the saving is throughput.
SELF_HOSTED_CACHE = CacheSemantics(
    read_mult=1.0,
    write_mult_5m=1.0,
    write_mult_1h=1.0,
    min_cacheable_tokens=512,
    ttl_options=(),
    ttl_refreshes_on_hit=False,
    supports_mixed_ttl=False,
    max_breakpoints=0,
    invalidating_fields=frozenset({"model"}),
)


def default_price_cards() -> dict[str, PriceCard]:
    """Bundled defaults.

    ⚠ The $/token figures are illustrative starting points. Override with your
    contracted rates — the *cache multipliers* are the part that was verified.
    Quality priors are placeholders to be replaced by calibration on your traffic.
    """
    # "vision" must appear in every prior: a vision request scored against a card
    # with no vision entry would silently fall back to the 0.5 neutral default.
    strong = {"agent": 0.90, "chat": 0.92, "rag": 0.88, "code": 0.90,
              "batch": 0.85, "vision": 0.90}
    mid = {"agent": 0.75, "chat": 0.85, "rag": 0.78, "code": 0.76,
           "batch": 0.75, "vision": 0.80}
    weak = {"agent": 0.55, "chat": 0.75, "rag": 0.62, "code": 0.58,
            "batch": 0.60, "vision": 0.45}

    return {
        "claude-opus-class": PriceCard(
            "claude-opus-class", 15.0, 75.0, ANTHROPIC_CACHE,
            quality_prior=strong, p50_latency_ms=1200, supports_vision=True,
        ),
        "claude-sonnet-class": PriceCard(
            "claude-sonnet-class", 3.0, 15.0, ANTHROPIC_CACHE,
            quality_prior=mid, p50_latency_ms=900, supports_vision=True,
        ),
        "claude-haiku-class": PriceCard(
            "claude-haiku-class", 1.0, 5.0, ANTHROPIC_CACHE_SMALL,
            quality_prior=weak, p50_latency_ms=500,
        ),
        "gpt-frontier-class": PriceCard(
            "gpt-frontier-class", 5.0, 20.0, OPENAI_CACHE_CURRENT,
            quality_prior=strong, p50_latency_ms=1000, supports_vision=True,
        ),
        "gpt-legacy-class": PriceCard(
            "gpt-legacy-class", 2.5, 10.0, OPENAI_CACHE_LEGACY,
            quality_prior=mid, p50_latency_ms=800,
        ),
        "gpt-mini-class": PriceCard(
            "gpt-mini-class", 0.75, 3.0, OPENAI_CACHE_CURRENT,
            quality_prior=weak, p50_latency_ms=450,
        ),
        # 2026-10 additions: the cache-economics leaders. These cards are
        # bundled but NOT wired into the default backends (see Router.pure /
        # _cloud_backends, which serve only the claude*/gpt* prefixes) — they
        # become candidates the moment you register a backend for them, so
        # adding them changes no decision by itself.
        "deepseek-class": PriceCard(
            "deepseek-class", 0.30, 1.20, DEEPSEEK_CACHE,
            quality_prior=weak, p50_latency_ms=900, context_window=128_000,
            off_peak_input_mult=DEEPSEEK_OFF_PEAK_MULT,
            peak_windows_utc=DEEPSEEK_PEAK_WINDOWS_UTC,
        ),
        "gemini-class": PriceCard(
            "gemini-class", 1.50, 7.50, GEMINI_CACHE,
            quality_prior=mid, p50_latency_ms=700, supports_vision=True,
            context_window=1_000_000,
        ),
        "kimi-class": PriceCard(
            "kimi-class", 0.75, 3.50, KIMI_CACHE,
            quality_prior=weak, p50_latency_ms=850, context_window=256_000,
        ),
    }


class PriceRegistry:
    """Mutable registry so prices can be hot-swapped without a restart.

    Thread-safety note: dict assignment is atomic under the GIL, and we only ever
    replace whole entries, so reads never see a half-written card.
    """

    def __init__(
        self, cards: Mapping[str, PriceCard] | None = None,
        pair_tariffs: Sequence[PairTariff] = (),
    ) -> None:
        # Explicit `is None`: an EMPTY mapping means "start from nothing" —
        # the falsy-or-default idiom here silently resurrected the bundled
        # cards and was exactly the registry bug class the research log warns
        # about.
        self._cards: dict[str, PriceCard] = dict(
            default_price_cards() if cards is None else cards
        )
        if any(card.pair_tariff is not None for card in self._cards.values()):
            raise ValueError("effective pair card cannot be registered as a model card")
        self._pair_tariffs: dict[tuple[str, str], PairTariff] = {}
        for tariff in pair_tariffs:
            if type(tariff) is not PairTariff or tariff.model_id not in self._cards:
                raise ValueError("pair tariff must reference a configured model")
            pair = (tariff.model_id, tariff.backend_id)
            if pair in self._pair_tariffs:
                raise ValueError("duplicate exact pair tariff")
            self._pair_tariffs[pair] = tariff

    @property
    def has_pair_tariffs(self) -> bool:
        return bool(self._pair_tariffs)

    def pair_price(
        self, model_id: str, backend_id: str, base_cost_factor: float,
    ) -> tuple[PriceCard, float]:
        """Return effective card and effective backend factor for a pair.

        A complete tariff already includes the deployment-specific prices;
        applying the legacy backend's factor again would double-adjust them.
        This method makes no eligibility or authorization decision.
        """
        base = self.require(model_id)
        if base.pair_tariff is not None:
            raise ValueError("effective pair card cannot be registered as a model card")
        tariff = self._pair_tariffs.get((model_id, backend_id))
        return (base, base_cost_factor) if tariff is None else (base.with_pair_tariff(tariff), 1.0)

    def register(self, card: PriceCard) -> None:
        if card.pair_tariff is not None:
            raise ValueError("effective pair card cannot be registered as a model card")
        self._cards[card.model_id] = card

    def register_many(self, cards: Mapping[str, PriceCard]) -> None:
        """Bulk registration (local fleets, generated catalogs)."""
        if any(card.pair_tariff is not None for card in cards.values()):
            raise ValueError("effective pair card cannot be registered as a model card")
        self._cards.update(cards)

    def unregister(self, model_id: str) -> None:
        self._cards.pop(model_id, None)

    def get(self, model_id: str) -> PriceCard | None:
        return self._cards.get(model_id)

    def require(self, model_id: str) -> PriceCard:
        card = self._cards.get(model_id)
        if card is None:
            raise KeyError(f"no price card for model {model_id!r}")
        return card

    def all(self) -> tuple[PriceCard, ...]:
        return tuple(self._cards.values())

    def ids(self) -> tuple[str, ...]:
        return tuple(self._cards)

    def __len__(self) -> int:
        return len(self._cards)

    def __contains__(self, model_id: object) -> bool:
        return model_id in self._cards


__all__ = [
    "CacheSemantics",
    "PriceCard",
    "PairTariff",
    "PriceRegistry",
    "default_price_cards",
    "ANTHROPIC_CACHE",
    "ANTHROPIC_CACHE_SMALL",
    "OPENAI_CACHE_LEGACY",
    "OPENAI_CACHE_CURRENT",
    "OPENAI_CACHE_WRITE",
    "DEEPSEEK_CACHE",
    "DEEPSEEK_OFF_PEAK_MULT",
    "DEEPSEEK_PEAK_WINDOWS_UTC",
    "GEMINI_CACHE",
    "KIMI_CACHE",
    "SELF_HOSTED_CACHE",
]
