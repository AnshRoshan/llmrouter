/**
 * Pricing and cache semantics — ported 1:1 from the Python package.
 *
 * The two facts the price registry must encode and most routers get wrong:
 *   1. Cache discount is PER MODEL, not per provider.
 *   2. Anthropic charges a cache WRITE premium (1.25x / 2.0x); OpenAI
 *      pre-GPT-5.6 charges none. This single field decides whether a
 *      mid-session model switch is cheap or expensive.
 */
import { DeploymentClass } from "./types.js";
export class CacheSemantics {
    readMult;
    writeMult5m;
    writeMult1h;
    minCacheableTokens;
    ttlOptions;
    ttlRefreshesOnHit;
    supportsMixedTtl;
    maxBreakpoints;
    explicitCacheKeyParam;
    constructor(
    /** Cache read as a multiple of base input price. */
    readMult = 0.10, 
    /** 5-minute cache write multiplier. 1.0 = no write premium (OpenAI). */
    writeMult5m = 1.25, 
    /** 1-hour cache write multiplier. */
    writeMult1h = 2.0, 
    /** Below this prefix length no cache entry is created at all. */
    minCacheableTokens = 1024, 
    /** Which TTL tiers exist. Do not model what the provider lacks. */
    ttlOptions = ["5m"], ttlRefreshesOnHit = true, supportsMixedTtl = false, maxBreakpoints = 4, explicitCacheKeyParam = null) {
        this.readMult = readMult;
        this.writeMult5m = writeMult5m;
        this.writeMult1h = writeMult1h;
        this.minCacheableTokens = minCacheableTokens;
        this.ttlOptions = ttlOptions;
        this.ttlRefreshesOnHit = ttlRefreshesOnHit;
        this.supportsMixedTtl = supportsMixedTtl;
        this.maxBreakpoints = maxBreakpoints;
        this.explicitCacheKeyParam = explicitCacheKeyParam;
    }
    writeMult(ttl) {
        return ttl === "1h" ? this.writeMult1h : this.writeMult5m;
    }
    canCache(prefixTokens) {
        return prefixTokens >= this.minCacheableTokens;
    }
}
/** One explicit model/backend tariff. Rates are absolute USD per million tokens,
 * not multipliers; an included ordinary input tier can coexist with paid caching. */
export class PairTariff {
    modelId;
    backendId;
    inputPerMtok;
    outputPerMtok;
    cacheReadPerMtok;
    cacheWrite5mPerMtok;
    cacheWrite1hPerMtok;
    constructor(modelId, backendId, inputPerMtok, outputPerMtok, cacheReadPerMtok, cacheWrite5mPerMtok, cacheWrite1hPerMtok) {
        this.modelId = modelId;
        this.backendId = backendId;
        this.inputPerMtok = inputPerMtok;
        this.outputPerMtok = outputPerMtok;
        this.cacheReadPerMtok = cacheReadPerMtok;
        this.cacheWrite5mPerMtok = cacheWrite5mPerMtok;
        this.cacheWrite1hPerMtok = cacheWrite1hPerMtok;
        if (typeof modelId !== "string" || !modelId || typeof backendId !== "string" || !backendId) {
            throw new Error("pair tariff requires model and backend IDs");
        }
        if (![inputPerMtok, outputPerMtok, cacheReadPerMtok, cacheWrite5mPerMtok, cacheWrite1hPerMtok]
            .every(rate => Number.isFinite(rate) && rate >= 0 && rate <= 1e9)) {
            throw new Error("pair tariff rates must be finite numbers between zero and 1e9");
        }
        Object.freeze(this);
    }
}
export class PriceCard {
    modelId;
    inputPerMtok;
    outputPerMtok;
    cache;
    contextWindow;
    supportsTools;
    supportsVision;
    deployment;
    residencyTags;
    qualityPrior;
    p50LatencyMs;
    tokenEfficiency;
    reworkFactor;
    offPeakInputMult;
    peakWindowsUtc;
    peakWeekdaysOnly;
    pairTariff;
    constructor(modelId, inputPerMtok, outputPerMtok, cache = new CacheSemantics(), contextWindow = 200_000, supportsTools = true, supportsVision = false, deployment = DeploymentClass.Api, residencyTags = new Set(), 
    /** Quality prior per workload class. Placeholders — calibrate on YOUR traffic. */
    qualityPrior = {}, p50LatencyMs = 800.0, 
    /** Price-per-task factors (Cognition's Fusion finding). */
    tokenEfficiency = 1.0, reworkFactor = 1.0, 
    /** Input-price multiplier outside peakWindowsUtc (DeepSeek: 0.5). */
    offPeakInputMult = 1.0, 
    /** Peak windows in minutes-since-midnight UTC, [start, end). */
    peakWindowsUtc = [], 
    /** True: weekends are always off-peak (DeepSeek's schedule). */
    peakWeekdaysOnly = true, 
    /** Optional flat pair tariff on an effective card, never a provider receipt. */
    pairTariff = null) {
        this.modelId = modelId;
        this.inputPerMtok = inputPerMtok;
        this.outputPerMtok = outputPerMtok;
        this.cache = cache;
        this.contextWindow = contextWindow;
        this.supportsTools = supportsTools;
        this.supportsVision = supportsVision;
        this.deployment = deployment;
        this.residencyTags = residencyTags;
        this.qualityPrior = qualityPrior;
        this.p50LatencyMs = p50LatencyMs;
        this.tokenEfficiency = tokenEfficiency;
        this.reworkFactor = reworkFactor;
        this.offPeakInputMult = offPeakInputMult;
        this.peakWindowsUtc = peakWindowsUtc;
        this.peakWeekdaysOnly = peakWeekdaysOnly;
        this.pairTariff = pairTariff;
        if (pairTariff !== null && (!(pairTariff instanceof PairTariff) || pairTariff.modelId !== modelId
            || inputPerMtok !== pairTariff.inputPerMtok || outputPerMtok !== pairTariff.outputPerMtok
            || offPeakInputMult !== 1 || peakWindowsUtc.length !== 0)) {
            throw new Error("pair tariff model/rates mismatch or non-flat tariff card");
        }
    }
    /** Preserve all model capabilities; override the five rates, not just input. */
    withPairTariff(tariff) {
        if (!(tariff instanceof PairTariff) || tariff.modelId !== this.modelId) {
            throw new Error("pair tariff model mismatch or invalid tariff");
        }
        return new PriceCard(this.modelId, tariff.inputPerMtok, tariff.outputPerMtok, this.cache, this.contextWindow, this.supportsTools, this.supportsVision, this.deployment, this.residencyTags, this.qualityPrior, this.p50LatencyMs, this.tokenEfficiency, this.reworkFactor, 1, [], this.peakWeekdaysOnly, tariff);
    }
    /** Effective cost per TASK relative to sticker price per token. */
    get taskCostMultiplier() {
        return this.tokenEfficiency * this.reworkFactor;
    }
    quality(workload) {
        return this.qualityPrior[workload] ?? 0.5;
    }
    /** True when atUtc (must be UTC) falls inside a peak window. */
    isPeak(atUtc) {
        if (this.peakWindowsUtc.length === 0)
            return false;
        if (this.peakWeekdaysOnly && (atUtc.getUTCDay() === 0 || atUtc.getUTCDay() === 6)) {
            return false;
        }
        const minuteOfDay = atUtc.getUTCHours() * 60 + atUtc.getUTCMinutes();
        return this.peakWindowsUtc.some(([start, end]) => start <= minuteOfDay && minuteOfDay < end);
    }
    /** Input-price multiplier at atUtc. null means "deterministic": callers
     *  who do not opt into time-of-day pricing get list price. */
    inputMultiplier(atUtc = null) {
        if (atUtc === null || this.peakWindowsUtc.length === 0 || this.isPeak(atUtc)) {
            return 1.0;
        }
        return this.offPeakInputMult;
    }
    effectiveInputPerMtok(atUtc = null) {
        return this.pairTariff?.inputPerMtok ?? this.inputPerMtok * this.inputMultiplier(atUtc);
    }
    inputCost(tokens, atUtc = null) {
        return (tokens / 1_000_000) * this.effectiveInputPerMtok(atUtc);
    }
    outputCost(tokens) {
        return (tokens / 1_000_000) * (this.pairTariff?.outputPerMtok ?? this.outputPerMtok);
    }
    cacheReadCost(tokens, atUtc = null) {
        if (this.pairTariff !== null)
            return (tokens / 1_000_000) * this.pairTariff.cacheReadPerMtok;
        return this.inputCost(tokens, atUtc) * this.cache.readMult;
    }
    cacheWriteCost(tokens, ttl = "5m", atUtc = null) {
        if (this.pairTariff !== null)
            return (tokens / 1_000_000) * (ttl === "1h"
                ? this.pairTariff.cacheWrite1hPerMtok : this.pairTariff.cacheWrite5mPerMtok);
        return this.inputCost(tokens, atUtc) * this.cache.writeMult(ttl);
    }
}
// Verified 2026-09-12 against primary docs.
export const ANTHROPIC_CACHE = new CacheSemantics(0.10, 1.25, 2.0, 1024, ["5m", "1h"], true, true, 4, null);
export const ANTHROPIC_CACHE_SMALL = new CacheSemantics(0.10, 1.25, 2.0, 4096, ["5m", "1h"], true, true, 4, null);
export const OPENAI_CACHE_LEGACY = new CacheSemantics(0.50, 1.0, 1.0, 1024, ["5m"], true, false, 0, "prompt_cache_key");
export const OPENAI_CACHE_CURRENT = new CacheSemantics(0.10, 1.0, 1.0, 1024, ["5m"], true, false, 0, "prompt_cache_key");
// GPT-5.6-era OpenAI: explicit cache-write pricing (input / cache-read /
// cache-write buckets). The 1.25x magnitude is a PLACEHOLDER — override with
// the number on your invoice.
export const OPENAI_CACHE_WRITE = new CacheSemantics(0.10, 1.25, 1.25, 1024, ["5m"], true, false, 0, "prompt_cache_key");
// DeepSeek: hit tokens ~30x cheaper than misses (readMult ~= 1/30), no write
// premium, caches form from 64-token prefixes.
export const DEEPSEEK_CACHE = new CacheSemantics(1 / 30, 1.0, 1.0, 64, ["5m"], true, false, 0, null);
// DeepSeek peak/off-peak billing: off-peak input is HALF of peak. Windows are
// 01:00-04:00 and 06:00-10:00 UTC, Mon-Fri; everything else (including all of
// Saturday and Sunday) is off-peak. Minutes-since-midnight UTC.
export const DEEPSEEK_OFF_PEAK_MULT = 0.5;
export const DEEPSEEK_PEAK_WINDOWS_UTC = [
    [60, 240], [360, 600],
];
// Gemini: implicit caching 90% off, 2048-token minimum prefix, 5m TTL.
export const GEMINI_CACHE = new CacheSemantics(0.10, 1.0, 1.0, 2048, ["5m"], true, false, 0, null);
// Kimi (Moonshot): billed cache-hit tier around 80% off list (0.20 tier).
export const KIMI_CACHE = new CacheSemantics(0.20, 1.0, 1.0, 1024, ["5m"], true, false, 0, null);
export const SELF_HOSTED_CACHE = new CacheSemantics(1.0, 1.0, 1.0, 512, [], false, false, 0, null);
/** Bundled defaults. $ figures are illustrative; multipliers are verified. */
export function defaultPriceCards() {
    const strong = { agent: 0.9, chat: 0.92, rag: 0.88, code: 0.9, batch: 0.85, vision: 0.9 };
    const mid = { agent: 0.75, chat: 0.85, rag: 0.78, code: 0.76, batch: 0.75, vision: 0.8 };
    const weak = { agent: 0.55, chat: 0.75, rag: 0.62, code: 0.58, batch: 0.6, vision: 0.45 };
    const cards = [
        new PriceCard("claude-opus-class", 15.0, 75.0, ANTHROPIC_CACHE, 200_000, true, true, DeploymentClass.Api, new Set(), strong, 1200),
        new PriceCard("claude-sonnet-class", 3.0, 15.0, ANTHROPIC_CACHE, 200_000, true, true, DeploymentClass.Api, new Set(), mid, 900),
        new PriceCard("claude-haiku-class", 1.0, 5.0, ANTHROPIC_CACHE_SMALL, 200_000, true, false, DeploymentClass.Api, new Set(), weak, 500),
        new PriceCard("gpt-frontier-class", 5.0, 20.0, OPENAI_CACHE_CURRENT, 200_000, true, true, DeploymentClass.Api, new Set(), strong, 1000),
        new PriceCard("gpt-legacy-class", 2.5, 10.0, OPENAI_CACHE_LEGACY, 200_000, true, false, DeploymentClass.Api, new Set(), mid, 800),
        new PriceCard("gpt-mini-class", 0.75, 3.0, OPENAI_CACHE_CURRENT, 200_000, true, false, DeploymentClass.Api, new Set(), weak, 450),
        // 2026-10 additions: the cache-economics leaders. Bundled but NOT wired
        // into the default backends (which serve only the claude*/gpt* prefixes) —
        // they become candidates the moment you register a backend for them.
        new PriceCard("deepseek-class", 0.30, 1.20, DEEPSEEK_CACHE, 128_000, true, false, DeploymentClass.Api, new Set(), weak, 900, 1.0, 1.0, DEEPSEEK_OFF_PEAK_MULT, DEEPSEEK_PEAK_WINDOWS_UTC, true),
        new PriceCard("gemini-class", 1.50, 7.50, GEMINI_CACHE, 1_000_000, true, true, DeploymentClass.Api, new Set(), mid, 700),
        new PriceCard("kimi-class", 0.75, 3.50, KIMI_CACHE, 256_000, true, false, DeploymentClass.Api, new Set(), weak, 850),
    ];
    return new Map(cards.map((c) => [c.modelId, c]));
}
/**
 * Mutable registry so prices can be hot-swapped.
 * NOTE the explicit `=== undefined`: an EMPTY map means "start from nothing" —
 * the `cards || defaults` idiom silently resurrected the bundled cards in the
 * Python package once already (the falsy-trap bug in the research log).
 */
export class PriceRegistry {
    cards;
    pairTariffs = new Map();
    constructor(cards, pairTariffs = []) {
        this.cards = cards === undefined ? defaultPriceCards() : cards;
        for (const card of this.cards.values()) {
            if (card.pairTariff !== null)
                throw new Error("effective pair card cannot be a base model card");
        }
        for (const tariff of pairTariffs) {
            if (!(tariff instanceof PairTariff) || !this.cards.has(tariff.modelId)) {
                throw new Error("pair tariff requires a registered model");
            }
            let byBackend = this.pairTariffs.get(tariff.modelId);
            if (!byBackend)
                this.pairTariffs.set(tariff.modelId, byBackend = new Map());
            if (byBackend.has(tariff.backendId))
                throw new Error("duplicate pair tariff");
            byBackend.set(tariff.backendId, tariff);
        }
    }
    get hasPairTariffs() { return this.pairTariffs.size !== 0; }
    /** Resolve one exact pair's effective price. An absolute override has no
     * backend or time-of-day multiplier; unlisted pairs keep the v1 arithmetic. */
    pairPrice(modelId, backendId, baseCostFactor = 1) {
        const base = this.require(modelId);
        if (base.pairTariff !== null)
            throw new Error("effective pair card cannot be a base model card");
        const tariff = this.pairTariffs.get(modelId)?.get(backendId);
        return tariff === undefined ? [base, baseCostFactor] : [base.withPairTariff(tariff), 1];
    }
    register(card) {
        if (card.pairTariff !== null)
            throw new Error("effective pair card cannot be a base model card");
        this.cards.set(card.modelId, card);
    }
    unregister(modelId) {
        this.cards.delete(modelId);
    }
    get(modelId) {
        return this.cards.get(modelId);
    }
    require(modelId) {
        const card = this.cards.get(modelId);
        if (!card)
            throw new Error(`no price card for model ${modelId}`);
        return card;
    }
    all() {
        return [...this.cards.values()];
    }
    ids() {
        return [...this.cards.keys()];
    }
    get size() {
        return this.cards.size;
    }
}
