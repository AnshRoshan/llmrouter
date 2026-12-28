"""Cache-aware cost algebra.

Mirrored in the TypeScript decision engine. Tests assert the same-number
examples and cross-provider migration correction (issue #46).

Notation used throughout:
    c, c'   base input $/token, current model / target model
    w, w'   cache-write multiplier (tier-dependent)
    r, r'   cache-read multiplier, current / target model
    S       tokens in the shared prefix
    N/T     inclusive turns, R = following reads AFTER the migration turn
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import isfinite

from .pricing import CacheSemantics, PriceCard
from .types import SegmentKind

# Verified constants (2026-09-12, primary docs).
W_5M = 1.25
W_1H = 2.00
R_10 = 0.10

#: Expiry threshold for the 1-hour upgrade: E* = 0.75 / 1.15 = 0.652.
#: Any single expected expiry during the session makes 1h cheaper than 5m.
EXPIRY_THRESHOLD_E_STAR = (W_1H - W_5M) / (W_5M - R_10)

#: Gap (minutes) at which keepalive pinging costs the same as the 1h upgrade.
KEEPALIVE_BREAK_EVEN_MIN = (W_1H - W_5M) / R_10 * 5  # 37.5

#: Default 5-minute TTL in seconds.
TTL_5M_S = 300.0


# --------------------------------------------------------------------------- #
# Session prefix cost
# --------------------------------------------------------------------------- #
def _prefix_rates(card: PriceCard, prefix_tokens: int | None,
                  at_utc: datetime | None = None,
                  ttl: str = "5m", *,
                  write_1h_tokens: int = 0,
                  cost_factor: float = 1.0) -> tuple[float, float]:
    """Effective USD/M for a warm read and a first cold write.

    Without an eligible reusable prefix, both are ordinary input. None
    denotes the legacy helper's assumption that the prefix is eligible.
    """
    if not isfinite(cost_factor) or cost_factor < 0:
        raise ValueError("cost_factor must be finite and nonnegative")
    if (not isinstance(write_1h_tokens, int) or write_1h_tokens < 0
            or (write_1h_tokens and (prefix_tokens is None
                                    or write_1h_tokens > prefix_tokens
                                    or "1h" not in card.cache.ttl_options))):
        raise ValueError("invalid 1h write token count for this prefix/card")
    tariff = card.pair_tariff
    if tariff is not None and cost_factor != 1.0:
        raise ValueError("pair tariff already includes deployment rates")
    price = card.effective_input_per_mtok(at_utc) * cost_factor
    if prefix_tokens is not None and not card.cache.can_cache(prefix_tokens):
        return price, price
    if tariff is not None:
        write = (tariff.cache_write_1h_per_mtok if ttl == "1h"
                 else tariff.cache_write_5m_per_mtok)
        if write_1h_tokens:
            fraction = write_1h_tokens / prefix_tokens
            write = ((1 - fraction) * tariff.cache_write_5m_per_mtok
                     + fraction * tariff.cache_write_1h_per_mtok)
        return tariff.cache_read_per_mtok, write
    write_mult = card.cache.write_mult(ttl)
    if write_1h_tokens:
        # Model the recommended 1h segments and 5m remainder, not an
        # actual provider's cache layout or bill.
        fraction = write_1h_tokens / prefix_tokens
        write_mult = ((1 - fraction) * card.cache.write_mult("5m")
                      + fraction * card.cache.write_mult("1h"))
    return price * card.cache.read_mult, price * write_mult


def prefix_cost(card: PriceCard, prefix_tokens: int, turns: int, ttl: str = "5m",
                *, at_utc: datetime | None = None,
                write_1h_tokens: int = 0,
                cost_factor: float = 1.0) -> float:
    """Modeled prefix cost over `turns` turns; freeze rates at the stamp.

    Turn 1 is cold; turns 2..N assume warm reads only if cache-eligible.
    With write_1h_tokens > 0, mix 1h and 5m writes; otherwise use ttl.
    The backend cost factor scales both. This is modeled prefix arithmetic,
    not a whole-task or invoice estimate.
    """
    if turns <= 0:
        return 0.0
    read, write = _prefix_rates(card, prefix_tokens, at_utc, ttl,
                                write_1h_tokens=write_1h_tokens, cost_factor=cost_factor)
    return prefix_tokens / 1_000_000 * (write + (turns - 1) * read)


def session_cost_with_switch(
    cur: PriceCard,
    tgt: PriceCard,
    prefix_tokens: int,
    total_turns: int,
    switch_at: int,
    *,
    at_utc: datetime | None = None,
) -> float:
    """Direct summation: `switch_at` turns on cur, the remainder on tgt.

    Convention: switch_at=k means turns 1..k are on cur and k+1..N on tgt.
    The first request on each leg is cold. Rates are frozen at at_utc.
    """
    stay = switch_at
    remaining = total_turns - switch_at
    if stay < 0 or remaining < 0 or stay + remaining != total_turns:
        raise ValueError(
            f"switch_at={switch_at} inconsistent with total_turns={total_turns}"
        )
    return (prefix_cost(cur, prefix_tokens, stay, at_utc=at_utc)
            + prefix_cost(tgt, prefix_tokens, remaining, at_utc=at_utc))


def break_even_turns(cur: PriceCard, tgt: PriceCard,
                     prefix_tokens: int | None = None, *,
                     at_utc: datetime | None = None,
                     current_cold: bool = False,
                     cur_write_1h_tokens: int = 0,
                     tgt_write_1h_tokens: int = 0,
                     cur_cost_factor: float = 1.0,
                     tgt_cost_factor: float = 1.0) -> float:
    """R*: following reads AFTER the migration request needed for payback.

        R* = (target_cold - current_first) / (current_read - target_read)

    Each model has its own effective input price/cache multipliers; if the
    prefix is below that model's minimum, use ordinary input for both rates.
    Pair rates use the backend cost factor, with cold writes weighted by
    the recommended 1h token count (zero by default). Current_first is
    usually a read (warm), but if known invalidated it is a cold write.
    Return inf when the target is not cheaper per recurring prefix read. This is a prefix-only model, not whole-request savings.
    """
    cur_read, cur_write = _prefix_rates(cur, prefix_tokens, at_utc,
                                        write_1h_tokens=cur_write_1h_tokens,
                                        cost_factor=cur_cost_factor)
    tgt_read, tgt_write = _prefix_rates(tgt, prefix_tokens, at_utc,
                                        write_1h_tokens=tgt_write_1h_tokens,
                                        cost_factor=tgt_cost_factor)
    saving = cur_read - tgt_read
    if saving <= 0:
        return float("inf")
    return (tgt_write - (cur_write if current_cold else cur_read)) / saving

@dataclass(frozen=True)
class SwitchVerdict:
    should_switch: bool
    break_even_turns: float
    turns_remaining: int
    one_time_cost_usd: float
    per_turn_saving_usd: float
    reason: str


def evaluate_switch(
    cur: PriceCard,
    tgt: PriceCard,
    prefix_tokens: int,
    turns_remaining: int,
    already_switched: bool = False,
    *,
    at_utc: datetime | None = None,
    current_cold: bool = False,
    cur_write_1h_tokens: int = 0,
    tgt_write_1h_tokens: int = 0,
    cur_cost_factor: float = 1.0,
    tgt_cost_factor: float = 1.0,
) -> SwitchVerdict:
    """Evaluate one-way prefix amortization in an INCLUSIVE request horizon.

    The migration request itself is counted in turns_remaining. For a warm
    current prefix, keeping it over N requests costs N*current_read; switching
    costs target_write + (N-1)*target_read. With current_cold, compare the
    current first write instead. R* denotes following reads, not N. Rates are
    frozen at the decision timestamp. Each pair's backend factor scales
    its rates; recommended 1h tokens use that tier, the remainder 5m.
    Following turns assume warm reads. Future rates/expiry, non-prefix
    tokens and quality/latency/task efficiency are not modeled here.
    """
    if already_switched:
        return SwitchVerdict(False, 0.0, turns_remaining, 0.0, 0.0,
                             "no-oscillation lock: session already migrated once")

    cur_read, cur_write = _prefix_rates(cur, prefix_tokens, at_utc,
                                        write_1h_tokens=cur_write_1h_tokens,
                                        cost_factor=cur_cost_factor)
    tgt_read, tgt_write = _prefix_rates(tgt, prefix_tokens, at_utc,
                                        write_1h_tokens=tgt_write_1h_tokens,
                                        cost_factor=tgt_cost_factor)
    saving = cur_read - tgt_read
    if saving <= 0:
        return SwitchVerdict(False, float("inf"), turns_remaining, 0.0, 0.0,
                             "target is not cheaper per warm prefix turn")

    overhead = tgt_write - (cur_write if current_cold else cur_read)
    r_star = overhead / saving
    scale = prefix_tokens / 1_000_000
    one_time = scale * overhead
    per_turn = scale * saving

    following = max(0, turns_remaining - 1)
    recovered = following * saving
    # Compare the direct monetary difference, allowing only floating-point
    # roundoff at exact payback (e.g. .3-.25), not a whole-turn approximation.
    pays_back = recovered >= overhead or abs(recovered - overhead) <= (
        1e-12 * max(abs(recovered), abs(overhead)))
    if turns_remaining > 0 and pays_back:
        return SwitchVerdict(True, r_star, turns_remaining, one_time, per_turn,
                             f"amortizes in {r_star:.2f} following turns, {following} left after migration")
    return SwitchVerdict(False, r_star, turns_remaining, one_time, per_turn,
                         f"stranded: needs {r_star:.2f} following turns, only {following} left after migration")

# --------------------------------------------------------------------------- #
# TTL tier policy
# --------------------------------------------------------------------------- #
def expected_expiries(
    session_duration_s: float,
    gap_s: float,
    ttl_s: float = TTL_5M_S,
) -> float:
    """How many times a 5m cache is expected to expire.

    `gap_s` should be `expected_gap_s + expected_generation_s`: Anthropic measures
    the lifetime from the START of the request, so generation time is charged
    against the window. A 240s stream leaves only ~60s for the follow-up.
    """
    if gap_s <= ttl_s or session_duration_s <= 0:
        return 0.0
    return max(0.0, session_duration_s / gap_s - 1)


def choose_ttl_for_prefix(
    sem: CacheSemantics,
    prefix_tokens: int,
    expected_exposures_s: float,
    ttl_s: float = TTL_5M_S,
) -> str:
    """Pick a TTL for a single prefix segment.

    `expected_exposures_s` = expected idle gap + expected generation time.
    """
    if "1h" not in sem.ttl_options:
        return "5m"
    if not sem.can_cache(prefix_tokens):
        return "5m"  # nothing will be cached either way; take the cheaper write
    # One expected expiry is enough to justify the upgrade (E* = 0.652).
    return "1h" if expected_exposures_s > ttl_s * EXPIRY_THRESHOLD_E_STAR * 2 else "5m"


#: Which prompt segments are worth protecting across a human-sized gap.
LONG_TTL_SEGMENTS = frozenset(
    {SegmentKind.TOOLS, SegmentKind.SYSTEM, SegmentKind.RETRIEVED}
)


def choose_ttl_by_segment(
    sem: CacheSemantics,
    segment_tokens: dict[SegmentKind, int],
    expected_gap_s: float,
    expected_generation_s: float = 0.0,
    ttl_s: float = TTL_5M_S,
) -> dict[SegmentKind, str]:
    """Per-breakpoint TTL: system/tools/retrieved at 1h, conversation history at 5m.

    This is the highest-value cache lever available and almost nobody ships it.
    Conversation history is append-only and read once before it grows, so paying
    2× to cache text that changes every turn is pure waste.
    """
    if not sem.supports_mixed_ttl or "1h" not in sem.ttl_options:
        return {k: "5m" for k in segment_tokens}

    exposures = expected_gap_s + expected_generation_s
    out: dict[SegmentKind, str] = {}
    for kind, tokens in segment_tokens.items():
        if kind in LONG_TTL_SEGMENTS and sem.can_cache(tokens):
            out[kind] = "1h" if exposures > ttl_s else "5m"
        else:
            out[kind] = "5m"
    return out


@dataclass(frozen=True)
class Breakpoint:
    kind: SegmentKind
    tokens: int
    ttl: str
    offset: int


def emit_breakpoints(
    sem: CacheSemantics,
    segment_tokens: dict[SegmentKind, int],
    ttl_by_segment: dict[SegmentKind, str],
) -> tuple[Breakpoint, ...]:
    """Build the cache_control breakpoint list, enforcing the hard constraints.

    Invariants (violating any of these silently breaks caching or gets the
    request rejected):
      * at most `max_breakpoints` breakpoints
      * **longer TTL must precede shorter TTL** in prefix order — this is the bug
        that shipped in a real proxy: injected default 5m blocks caused later
        `ttl: "1h"` blocks to be stripped
      * segments under `min_cacheable_tokens` are skipped entirely
      * prefix order is tools → system → retrieved → history → user
    """
    order = [
        SegmentKind.TOOLS,
        SegmentKind.SYSTEM,
        SegmentKind.RETRIEVED,
        SegmentKind.HISTORY,
        SegmentKind.USER,
    ]
    ranked = sorted(
        (k for k in order if k in segment_tokens),
        # longer TTL first, then canonical prefix order
        key=lambda k: (0 if ttl_by_segment.get(k, "5m") == "1h" else 1, order.index(k)),
    )

    out: list[Breakpoint] = []
    offset = 0
    seen_short = False
    for kind in ranked:
        tokens = segment_tokens[kind]
        ttl = ttl_by_segment.get(kind, "5m")
        if not sem.can_cache(tokens):
            offset += tokens
            continue
        if len(out) >= sem.max_breakpoints:
            offset += tokens
            continue
        if ttl == "5m":
            seen_short = True
        elif seen_short:
            # A 1h entry after a 5m entry is rejected/downgraded — downgrade it.
            ttl = "5m"
        out.append(Breakpoint(kind=kind, tokens=tokens, ttl=ttl, offset=offset))
        offset += tokens

    _assert_ttl_ordering(out)
    return tuple(out)


def _assert_ttl_ordering(breakpoints: tuple[Breakpoint, ...]) -> None:
    """Property test baked into the emitter: no 1h after a 5m."""
    seen_short = False
    for bp in breakpoints:
        if bp.ttl == "5m":
            seen_short = True
        elif seen_short:
            raise AssertionError(
                f"1h breakpoint for {bp.kind.value} appears after a 5m breakpoint; "
                "the provider will reject or downgrade this request"
            )


# --------------------------------------------------------------------------- #
# Keepalive
# --------------------------------------------------------------------------- #
def keepalive_cost_multiplier(gap_minutes: float) -> float:
    """Cost of pinging every 5 min across a gap, in units of base input price.

    Cheaper than the 1h upgrade below ~37.5 minutes. Off by default: a ping is a
    real API call and needs a background timer per live session.
    """
    return (gap_minutes / 5.0) * R_10


def keepalive_beats_upgrade(gap_minutes: float) -> bool:
    return keepalive_cost_multiplier(gap_minutes) < (W_1H - W_5M)


__all__ = [
    "W_5M",
    "W_1H",
    "R_10",
    "EXPIRY_THRESHOLD_E_STAR",
    "KEEPALIVE_BREAK_EVEN_MIN",
    "TTL_5M_S",
    "LONG_TTL_SEGMENTS",
    "prefix_cost",
    "session_cost_with_switch",
    "break_even_turns",
    "evaluate_switch",
    "SwitchVerdict",
    "expected_expiries",
    "choose_ttl_for_prefix",
    "choose_ttl_by_segment",
    "emit_breakpoints",
    "Breakpoint",
    "keepalive_cost_multiplier",
    "keepalive_beats_upgrade",
]
