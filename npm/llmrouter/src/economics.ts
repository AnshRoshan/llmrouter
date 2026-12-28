/**
 * Cache-aware cost algebra — the numbers ARE the spec.
 *
 * Ported from the verified research scripts and asserted identically in both
 * packages' test suites. If you change a formula here, change the test in
 * BOTH runtimes.
 *
 *   R*  = (c'·w' − c·r) / (c·r − c'·r')        — following reads after migration
 *   E*  = (W1h − W5m) / (W5m − r) = 0.652       — one expiry justifies 1h
 *   G*  = (W1h − W5m) / r × 5 = 37.5 min        — keepalive break-even
 */
import { PriceCard } from "./pricing.js";
import { SegmentKind } from "./types.js";

export const W_5M = 1.25;
export const W_1H = 2.0;
export const R_10 = 0.10;
export const EXPIRY_THRESHOLD_E_STAR = (W_1H - W_5M) / (W_5M - R_10); // 0.652...
export const KEEPALIVE_BREAK_EVEN_MIN = ((W_1H - W_5M) / R_10) * 5; // 37.5
export const TTL_5M_S = 300.0;

/** Effective USD/M rates for warm/cold prefix input. No read/write tier
 * applies below the card's cache minimum. Null assumes an eligible prefix. */
function prefixRates(card: PriceCard, prefixTokens: number | null,
  atUtc: Date | null = null, ttl: string = "5m",
  write1hTokens = 0, costFactor = 1): [number, number] {
  if (!Number.isFinite(costFactor) || costFactor < 0) {
    throw new Error("cost_factor must be finite and nonnegative");
  }
  if (!Number.isInteger(write1hTokens) || write1hTokens < 0 ||
    (write1hTokens !== 0 && (prefixTokens === null || write1hTokens > prefixTokens ||
      !card.cache.ttlOptions.includes("1h")))) {
    throw new Error("invalid 1h write token count for this prefix/card");
  }
  if (card.pairTariff !== null) {
    if (costFactor !== 1) throw new Error("absolute pair tariff requires a unit cost factor");
    const tariff = card.pairTariff;
    if (prefixTokens !== null && !card.cache.canCache(prefixTokens)) {
      return [tariff.inputPerMtok, tariff.inputPerMtok];
    }
    let write = ttl === "1h" ? tariff.cacheWrite1hPerMtok : tariff.cacheWrite5mPerMtok;
    if (write1hTokens !== 0 && prefixTokens !== null) {
      const fraction = write1hTokens / prefixTokens;
      write = (1 - fraction) * tariff.cacheWrite5mPerMtok + fraction * tariff.cacheWrite1hPerMtok;
    }
    return [tariff.cacheReadPerMtok, write];
  }
  const price = card.effectiveInputPerMtok(atUtc) * costFactor;
  if (prefixTokens !== null && !card.cache.canCache(prefixTokens)) return [price, price];
  let writeMult = card.cache.writeMult(ttl);
  if (write1hTokens !== 0 && prefixTokens !== null) {
    const fraction = write1hTokens / prefixTokens;
    writeMult = (1 - fraction) * card.cache.writeMult("5m") + fraction * card.cache.writeMult("1h");
  }
  return [price * card.cache.readMult, price * writeMult];
}

export interface MigrationPricing {
  curWrite1hTokens?: number;
  tgtWrite1hTokens?: number;
  curCostFactor?: number;
  tgtCostFactor?: number;
}

/** Modeled prefix cost; first turn is cold. Freeze rates at atUtc. */
export function prefixCost(
  card: PriceCard, prefixTokens: number, turns: number, ttl: string = "5m",
  atUtc: Date | null = null, write1hTokens = 0, costFactor = 1,
): number {
  if (turns <= 0) return 0.0;
  const [read, write] = prefixRates(card, prefixTokens, atUtc, ttl, write1hTokens, costFactor);
  return prefixTokens / 1e6 * (write + (turns - 1) * read);
}

/** Direct summation: switchAt turns on cur, remainder on tgt. */
export function sessionCostWithSwitch(
  cur: PriceCard, tgt: PriceCard, prefixTokens: number,
  totalTurns: number, switchAt: number, atUtc: Date | null = null,
): number {
  const stay = switchAt;
  const remaining = totalTurns - switchAt;
  if (stay < 0 || remaining < 0 || stay + remaining !== totalTurns) {
    throw new Error("switchAt=" + switchAt + " inconsistent with totalTurns=" + totalTurns);
  }
  return prefixCost(cur, prefixTokens, stay, "5m", atUtc) +
    prefixCost(tgt, prefixTokens, remaining, "5m", atUtc);
}

/** R*: following prefix reads AFTER the migration request needed for payback.
 * Each model has separate warm and cold prices; no whole-request cost claim. */
export function breakEvenTurns(cur: PriceCard, tgt: PriceCard,
  prefixTokens: number | null = null, atUtc: Date | null = null,
  currentCold = false, pricing: MigrationPricing = {}): number {
  const [curRead, curWrite] = prefixRates(cur, prefixTokens, atUtc, "5m",
    pricing.curWrite1hTokens, pricing.curCostFactor);
  const [tgtRead, tgtWrite] = prefixRates(tgt, prefixTokens, atUtc, "5m",
    pricing.tgtWrite1hTokens, pricing.tgtCostFactor);
  const saving = curRead - tgtRead;
  if (saving <= 0) return Number.POSITIVE_INFINITY;
  return (tgtWrite - (currentCold ? curWrite : curRead)) / saving;
}

export interface SwitchVerdict {
  shouldSwitch: boolean;
  breakEvenTurns: number;
  turnsRemaining: number;
  oneTimeCostUsd: number;
  perTurnSavingUsd: number;
  reason: string;
}

/** One-way prefix amortization: turnsRemaining INCLUDES the migration
 * request; following reads count from the next request. Freeze pricing at
 * the decision timestamp and use the per-pair cost factor and recommended
 * 1h write tokens (remaining tokens use 5m). Following turns assume warm
 * reads; future expiry/rate changes and non-prefix/task cost are not modeled.
 * Preserve the no-oscillation lock. */
export function evaluateSwitch(
  cur: PriceCard, tgt: PriceCard, prefixTokens: number,
  turnsRemaining: number, alreadySwitched: boolean = false,
  atUtc: Date | null = null, currentCold = false, pricing: MigrationPricing = {},
): SwitchVerdict {
  if (alreadySwitched) {
    return {
      shouldSwitch: false, breakEvenTurns: 0, turnsRemaining,
      oneTimeCostUsd: 0, perTurnSavingUsd: 0,
      reason: "no-oscillation lock: session already migrated once",
    };
  }
  const [curRead, curWrite] = prefixRates(cur, prefixTokens, atUtc, "5m",
    pricing.curWrite1hTokens, pricing.curCostFactor);
  const [tgtRead, tgtWrite] = prefixRates(tgt, prefixTokens, atUtc, "5m",
    pricing.tgtWrite1hTokens, pricing.tgtCostFactor);
  const saving = curRead - tgtRead;
  if (saving <= 0) {
    return {
      shouldSwitch: false, breakEvenTurns: Number.POSITIVE_INFINITY, turnsRemaining,
      oneTimeCostUsd: 0, perTurnSavingUsd: 0,
      reason: "target is not cheaper per warm prefix turn",
    };
  }
  const overhead = tgtWrite - (currentCold ? curWrite : curRead);
  const rStar = overhead / saving;
  const scale = prefixTokens / 1e6;
  const oneTime = scale * overhead, perTurn = scale * saving;
  const following = Math.max(0, turnsRemaining - 1);
  const recovered = following * saving;
  const paysBack = recovered >= overhead || Math.abs(recovered - overhead) <=
    1e-12 * Math.max(Math.abs(recovered), Math.abs(overhead));
  if (turnsRemaining > 0 && paysBack) {
    return {
      shouldSwitch: true, breakEvenTurns: rStar, turnsRemaining,
      oneTimeCostUsd: oneTime, perTurnSavingUsd: perTurn,
      reason: "amortizes in " + rStar.toFixed(2) + " following turns, " + following + " left after migration",
    };
  }
  return {
    shouldSwitch: false, breakEvenTurns: rStar, turnsRemaining,
    oneTimeCostUsd: oneTime, perTurnSavingUsd: perTurn,
    reason: "stranded: needs " + rStar.toFixed(2) + " following turns, only " + following + " left after migration",
  };
}

/** How many times a 5m cache is expected to expire over the session. */
export function expectedExpiries(
  sessionDurationS: number, gapS: number, ttlS: number = TTL_5M_S,
): number {
  if (gapS <= ttlS || sessionDurationS <= 0) return 0.0;
  return Math.max(0, sessionDurationS / gapS - 1);
}

/** Pick a TTL for one prefix segment. `exposuresS` = gap + generation time. */
export function chooseTtlForPrefix(
  sem: { ttlOptions: readonly string[]; canCache(t: number): boolean },
  prefixTokens: number, exposuresS: number, ttlS: number = TTL_5M_S,
): string {
  if (!sem.ttlOptions.includes("1h")) return "5m";
  if (!sem.canCache(prefixTokens)) return "5m";
  return exposuresS > ttlS * EXPIRY_THRESHOLD_E_STAR * 2 ? "1h" : "5m";
}

/** Segments worth protecting across a human-sized gap. */
export const LONG_TTL_SEGMENTS: ReadonlySet<SegmentKind> = new Set([
  SegmentKind.Tools, SegmentKind.System, SegmentKind.Retrieved,
]);

/** Per-breakpoint TTL: system/tools/retrieved at 1h, history at 5m. */
export function chooseTtlBySegment(
  sem: { supportsMixedTtl: boolean; ttlOptions: readonly string[]; canCache(t: number): boolean },
  segmentTokens: ReadonlyMap<SegmentKind, number>,
  expectedGapS: number, expectedGenerationS: number = 0, ttlS: number = TTL_5M_S,
): Map<SegmentKind, string> {
  const out = new Map<SegmentKind, string>();
  if (!sem.supportsMixedTtl || !sem.ttlOptions.includes("1h")) {
    for (const k of segmentTokens.keys()) out.set(k, "5m");
    return out;
  }
  const exposures = expectedGapS + expectedGenerationS;
  for (const [kind, tokens] of segmentTokens) {
    if (LONG_TTL_SEGMENTS.has(kind) && sem.canCache(tokens)) {
      out.set(kind, exposures > ttlS ? "1h" : "5m");
    } else {
      out.set(kind, "5m");
    }
  }
  return out;
}

export interface Breakpoint {
  kind: SegmentKind;
  tokens: number;
  ttl: string;
  offset: number;
}

const PREFIX_ORDER: readonly SegmentKind[] = [
  SegmentKind.Tools, SegmentKind.System, SegmentKind.Retrieved,
  SegmentKind.History, SegmentKind.User,
];

/**
 * Build the cache_control breakpoint list. Invariants:
 *   * at most `maxBreakpoints`
 *   * longer TTL must PRECEDE shorter (a real proxy shipped this bug)
 *   * segments under minCacheableTokens are skipped
 */
export function emitBreakpoints(
  sem: { canCache(t: number): boolean; maxBreakpoints: number },
  segmentTokens: ReadonlyMap<SegmentKind, number>,
  ttlBySegment: ReadonlyMap<SegmentKind, string>,
): Breakpoint[] {
  const present = PREFIX_ORDER.filter((k) => segmentTokens.has(k));
  const rank = (k: SegmentKind) => (ttlBySegment.get(k) === "1h" ? 0 : 1);
  const ranked = [...present].sort(
    (a, b) => rank(a) - rank(b) || PREFIX_ORDER.indexOf(a) - PREFIX_ORDER.indexOf(b),
  );

  const out: Breakpoint[] = [];
  let offset = 0;
  let seenShort = false;
  for (const kind of ranked) {
    const tokens = segmentTokens.get(kind)!;
    let ttl = ttlBySegment.get(kind) ?? "5m";
    if (!sem.canCache(tokens)) {
      offset += tokens;
      continue;
    }
    if (out.length >= sem.maxBreakpoints) {
      offset += tokens;
      continue;
    }
    if (ttl === "5m") seenShort = true;
    else if (seenShort) ttl = "5m"; // 1h after 5m is rejected/downgraded
    out.push({ kind, tokens, ttl, offset });
    offset += tokens;
  }
  assertTtlOrdering(out);
  return out;
}

/** Property baked into the emitter: no 1h after a 5m. */
export function assertTtlOrdering(breakpoints: readonly Breakpoint[]): void {
  let seenShort = false;
  for (const bp of breakpoints) {
    if (bp.ttl === "5m") seenShort = true;
    else if (seenShort) {
      throw new Error(
        `1h breakpoint for ${bp.kind} appears after a 5m breakpoint; ` +
          "the provider will reject or downgrade this request",
      );
    }
  }
}

export function keepaliveCostMultiplier(gapMinutes: number): number {
  return (gapMinutes / 5.0) * R_10;
}

export function keepaliveBeatsUpgrade(gapMinutes: number): boolean {
  return keepaliveCostMultiplier(gapMinutes) < W_1H - W_5M;
}
