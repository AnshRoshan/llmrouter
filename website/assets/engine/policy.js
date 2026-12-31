/**
 * The decision layer: pure, no I/O, deterministic.
 *
 *   score(model, backend) = w_q · quality
 *                         − w_c · cost      (× pair multiplier × pacing)
 *                         − w_l · latency
 *                         − w_s · switch_cost   ← the term nobody has
 *                         + w_a · affinity_bonus
 *   subject to: residency ∧ budget ∧ context_window ∧ tool_support
 *
 * Port of the Python PolicyEngine; the two runtimes must agree on decisions.
 */
import { nowMonotonic } from "./clock.js";
import { affinityPrior, pickBackend, SessionPolicy, SessionStore, } from "./affinity.js";
import { CANONICAL_V2, DEFAULT_IDENTITY, identityConfig } from "./canonical_identity.js";
import { chooseTtlBySegment, evaluateSwitch, prefixCost, } from "./economics.js";
import { extractFeatures } from "./learning.js";
import { resolvePairLatencies } from "./latency_snapshot.js";
import { GAP_PRIOR, TURNS_PRIOR, WorkloadResolver, } from "./signals.js";
import { Decision, SegmentKind, WorkloadClass, WorkloadSource, } from "./types.js";
import { RequestValidationError, validateAllowedPairShape } from "./types.js";
/** A normal, expected constraint outcome, not an internal engine failure. */
export class NoEligibleRouteError extends Error {
    emptyPairs;
    constructor(emptyPairs, detail) {
        super(detail);
        this.emptyPairs = emptyPairs;
    }
}
/** Count code points like Python's len, not UTF-16 units, without a
 * per-character array allocation. Strings without high surrogates have
 * exactly one code point per UTF-16 unit; otherwise count surrogate pairs.
 * Lone surrogates count once, as they did with string iteration. */
function textChars(value) {
    const n = value.length;
    if (!/[\uD800-\uDBFF]/.test(value))
        return n;
    let count = n;
    for (let i = 0; i + 1 < n; i++) {
        const high = value.charCodeAt(i);
        if (high >= 0xD800 && high <= 0xDBFF) {
            const low = value.charCodeAt(i + 1);
            if (low >= 0xDC00 && low <= 0xDFFF) {
                count--;
                i++;
            }
        }
    }
    return count;
}
const TEXT_BLOCK_TYPES = new Set(["text", "input_text", "output_text"]);
const TOOL_CALL_TYPES = new Set(["tool_use", "tool_call", "function_call", "function"]);
const TOOL_RESULT_TYPES = new Set(["tool_result", "tool_output", "function_call_output"]);
const NON_TEXT_BLOCK_TYPES = new Set([
    "image", "image_url", "input_image", "audio", "input_audio", "audio_url",
    "video", "input_video", "document", "file", "input_file", "binary",
]);
const KNOWN_BLOCK_TYPES = new Set([
    ...TEXT_BLOCK_TYPES, ...TOOL_CALL_TYPES, ...TOOL_RESULT_TYPES, ...NON_TEXT_BLOCK_TYPES,
]);
const CONTROL_ROLES = new Set(["system", "developer"]);
const INPUT_ROLES = new Set(["user", "tool", "function"]);
function asObject(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value)
        ? value : undefined;
}
function compactText(value) {
    return value == null ? "" : typeof value === "string" ? value : JSON.stringify(value) ?? "";
}
/** Distinguish typed tool-result block arrays from literal JSON output. */
function isContentArray(values) {
    const pending = [...values];
    while (pending.length > 0) {
        const value = pending.pop();
        const kind = asObject(value)?.type;
        if (typeof kind === "string" && KNOWN_BLOCK_TYPES.has(kind))
            return true;
        if (Array.isArray(value))
            for (const item of value)
                pending.push(item);
    }
    return false;
}
// Match the existing HTTP/request projection bound in scale, including for
// direct legacy SDK graphs. Keep this separate from identity/quality features.
const MAX_NESTED_RESULT_SLOTS = 10 * 1024 * 1024;
/** Eligibility only: known image blocks inside typed result-content arrays.
 * Do not descend arbitrary JSON result objects, tool arguments or new aliases. */
function nestedResultHasImages(req) {
    if (req.messages.every(message => typeof message.content === "string"))
        return false;
    let remaining = MAX_NESTED_RESULT_SLOTS;
    const active = new Set();
    let needsVision = false;
    const stack = [];
    function reserve(values) {
        const length = values.length;
        if (!Number.isSafeInteger(length) || length < 0 || length > remaining) {
            throw new Error("nested result capability scan exceeds bounds");
        }
        remaining -= length;
        // The normal array iterator and indexed reads have the same semantics.
        // Allow other (e.g. cross-realm) direct SDK iterators only while their
        // bounded observed elements agree with the indexed content.
        const iterate = values[Symbol.iterator];
        if (typeof iterate !== "function")
            throw new Error("nested result capability scan inconsistent iteration");
        return { values, length, index: 0, iterator: iterate === Array.prototype[Symbol.iterator] ? null : iterate.call(values) };
    }
    function read(frame) {
        const value = frame.values[frame.index++];
        if (frame.iterator) {
            const item = frame.iterator.next();
            if (item.done || !Object.is(item.value, value))
                throw new Error("nested result capability scan inconsistent iteration");
        }
        return value;
    }
    function finish(frame) {
        if (frame.values.length !== frame.length || (frame.iterator && !frame.iterator.next().done)) {
            throw new Error("nested result capability scan inconsistent iteration");
        }
    }
    function enter(value) {
        if (!Array.isArray(value))
            return;
        if (active.has(value))
            throw new Error("cyclic nested result capability input");
        // A shared array consumes slots per occurrence, as the estimator expands
        // each visit. Only a repeated identity on the active path is a cycle.
        const frame = reserve(value);
        active.add(value);
        stack.push(frame);
    }
    const resultContent = (block) => Object.hasOwn(block, "content") ? block.content : block.output;
    for (const message of req.messages) {
        if (!Array.isArray(message.content))
            continue;
        const outer = reserve(message.content);
        while (outer.index < outer.length) {
            const block = asObject(read(outer));
            if (!block || typeof block.type !== "string" || !TOOL_RESULT_TYPES.has(block.type))
                continue;
            enter(resultContent(block));
            while (stack.length > 0) {
                const frame = stack[stack.length - 1];
                if (frame.index >= frame.length) {
                    finish(frame);
                    stack.pop();
                    active.delete(frame.values);
                    continue;
                }
                const value = read(frame);
                if (Array.isArray(value)) {
                    enter(value);
                    continue;
                }
                const child = asObject(value);
                if (!child || typeof child.type !== "string")
                    continue;
                if (child.type === "image" || child.type === "image_url")
                    needsVision = true;
                else if (TOOL_RESULT_TYPES.has(child.type))
                    enter(resultContent(child));
            }
        }
        finish(outer);
    }
    // The subsequent text estimator still visits the rest of the structure.
    return needsVision;
}
/** Text-only heuristic: count known tool-call text and nested result text,
 * not raw modality representations. Plain structured tool output and call
 * arguments are approximated as compact JSON; actual provider usage wins. */
function estimateText(message) {
    if (typeof message.content === "string")
        return message.content;
    const parts = [];
    const pending = Array.from(message.content, (value) => ({ value, mode: "block" })).reverse();
    while (pending.length > 0) {
        const { value, mode } = pending.pop();
        if (value == null)
            continue;
        if (typeof value === "string") {
            if (value)
                parts.push(value);
            continue;
        }
        if (Array.isArray(value)) {
            if (mode === "result_block" || isContentArray(value)) {
                for (let i = value.length - 1; i >= 0; i--)
                    pending.push({ value: value[i], mode: "result_block" });
            }
            else
                parts.push(compactText(value));
            continue;
        }
        const block = asObject(value);
        if (block === undefined) {
            parts.push(compactText(value));
            continue;
        }
        const kind = block.type;
        if (typeof kind === "string" && TEXT_BLOCK_TYPES.has(kind)) {
            if (typeof block.text === "string" && block.text)
                parts.push(block.text);
        }
        else if (typeof kind === "string" && TOOL_CALL_TYPES.has(kind)) {
            const fn = asObject(block.function) ?? {};
            const name = block.name || fn.name;
            if (typeof name === "string" && name)
                parts.push(name);
            const args = Object.hasOwn(block, "input") ? block.input
                : Object.hasOwn(block, "arguments") ? block.arguments : fn.arguments;
            if (args != null) {
                const text = compactText(args);
                if (text)
                    parts.push(text);
            }
        }
        else if (typeof kind === "string" && TOOL_RESULT_TYPES.has(kind)) {
            pending.push({ value: Object.hasOwn(block, "content") ? block.content : block.output, mode: "result" });
        }
        else if (typeof kind === "string" && NON_TEXT_BLOCK_TYPES.has(kind)) {
            continue;
        }
        else if (mode === "result" || (mode === "result_block" && kind == null)) {
            parts.push(compactText(value));
        }
    }
    return parts.join("\n");
}
/** Conservative contiguous message prefix before the newest input group.
 * Leading controls may be stable; trailing system/developer inputs are not. */
function prefixBoundary(messages) {
    let leading = 0;
    while (leading < messages.length && CONTROL_ROLES.has(messages[leading].role))
        leading++;
    for (let i = messages.length - 1; i >= leading; i--) {
        const role = messages[i].role;
        if (CONTROL_ROLES.has(role))
            continue;
        let boundary = i;
        if (INPUT_ROLES.has(role)) {
            while (boundary > leading && (INPUT_ROLES.has(messages[boundary - 1].role)
                || CONTROL_ROLES.has(messages[boundary - 1].role)))
                boundary--;
        }
        return boundary;
    }
    return leading;
}
export const DEFAULT_WEIGHTS = {
    quality: 1.0,
    cost: 1.0,
    latency: 0.0002,
    switchCost: 1.0,
    affinity: 0.10,
    minQuality: 0.0,
    qualityCostTradeoff: 1.0,
};
export const DEFAULT_CONFIG = {
    weights: DEFAULT_WEIGHTS,
    minPrefixTokensForAffinity: 500,
    estTokensPerChar: 0.25,
    contextHeadroomTokens: 4096,
};
export class PolicyEngine {
    prices;
    backends;
    resolver;
    config;
    sessions;
    /** Total decisions made since construction — the /metrics decisions counter
     *  (Python's Router tracks the same counter on its side of the facade). */
    decisionCount = 0;
    identity;
    /** Offline-trained quality heads (optional). When set, the quality term is
     *  prior + shrunk learned delta, identical to the Python engine. */
    qualityModel = null;
    constructor(prices, backends, resolver = new WorkloadResolver(), config = DEFAULT_CONFIG, sessions = null, qualityModel = null, identity = DEFAULT_IDENTITY) {
        this.prices = prices;
        this.backends = backends;
        this.resolver = resolver;
        this.config = config;
        this.identity = identityConfig(identity.scheme, identity.namespace);
        if (this.identity.scheme === CANONICAL_V2 && sessions !== null) {
            throw new Error("canonical-v2 requires a new engine-owned session store");
        }
        this.sessions = sessions ?? new SessionStore();
        this.qualityModel = qualityModel;
    }
    /** Blended quality for one card: prior, or prior + learned delta. */
    quality(card, workload, features) {
        return this.qualityModel && features
            ? this.qualityModel.quality(card, workload, features)
            : card.quality(workload);
    }
    // ------------------------------------------------------------------ //
    // feature estimation
    // ------------------------------------------------------------------ //
    /** Eligible reusable text prefix, not guaranteed cache hits or newest input. */
    estimatePrefixTokens(req) {
        const boundary = prefixBoundary(req.messages);
        let chars = 0;
        for (const m of req.messages.slice(0, boundary))
            chars += textChars(estimateText(m));
        for (const t of req.tools)
            chars += textChars(JSON.stringify(t));
        for (const r of req.retrieved)
            chars += textChars(r);
        const est = Math.trunc(chars * this.config.estTokensPerChar);
        return est > 0 ? est : 0;
    }
    /** Full estimated textual prompt, including current user input; modality
     * tokens are not measured by this heuristic. */
    estimateTotalTokens(req) {
        let chars = 0;
        for (const m of req.messages)
            chars += textChars(estimateText(m));
        for (const t of req.tools)
            chars += textChars(JSON.stringify(t));
        for (const r of req.retrieved)
            chars += textChars(r);
        const est = Math.trunc(chars * this.config.estTokensPerChar);
        return Math.max(est, this.estimatePrefixTokens(req));
    }
    /** Modeled (not billed) full-prompt + output cost. Only the eligible prior
     * prefix can be cache reads; fresh input and misses are ordinary input.
     * Actual write charges require provider usage/TTL evidence. */
    estimateTurnCost(card, prefixTokens, hitRate, outputTokens = 500, atUtc = null, totalTokens = prefixTokens) {
        const total = Math.max(0, totalTokens);
        const eligible = Math.min(Math.max(0, prefixTokens), total);
        const cached = card.cache.canCache(eligible)
            ? Math.trunc(eligible * Math.min(1, Math.max(0, hitRate))) : 0;
        const uncached = total - cached;
        const sticker = card.cacheReadCost(cached, atUtc) +
            card.inputCost(uncached, atUtc) +
            card.outputCost(outputTokens);
        return sticker * card.taskCostMultiplier;
    }
    // ------------------------------------------------------------------ //
    // the decision
    // ------------------------------------------------------------------ //
    decide(req, now = nowMonotonic(), atUtc = null, useSession = true) {
        // Keep existing stateful/stateless API and classifier behavior.
        return this.decideInternal(req, now, atUtc, useSession, false, null);
    }
    /** Trusted authoritative coordinator preview. No live session/counters,
     * classifier/fingerprint work, or lazy health/canary allocation. The
     * ordinary scoring logic may mutate only a privately copied session. */
    decideDetached(req, snapshot, now = nowMonotonic(), atUtc = null) {
        const copy = this.prepareDetached(req, snapshot, now);
        return this.decideInternal(req, now, atUtc, false, true, copy);
    }
    /** Trusted in-process opt-in preview. Host independently supplies the
     * bound context, eligible pairs and existing monotonic seconds clock.
     * Complete fresh measured E2E p50 replaces latency, not authorization.
     * Missing/stale/partial signals preserve the ordinary detached decision. */
    decideDetachedWithLatency(req, snapshot, context, signals, now, atUtc = null) {
        const copy = this.prepareDetached(req, snapshot, now);
        this.validateAllowedPairs(req);
        const pairs = req.constraints.allowedPairs;
        if (!pairs?.length)
            throw new Error("invalid authoritative detached request");
        const latencies = resolvePairLatencies(context, signals, pairs, req.stickyKey(), now);
        return this.decideInternal(req, now, atUtc, false, true, copy, latencies);
    }
    prepareDetached(req, snapshot, now) {
        this.validateIdentity(req);
        const key = req.stickyKey();
        if (this.identity.scheme !== CANONICAL_V2
            || typeof now !== "number" || !Number.isFinite(now) || Math.abs(now) > Number.MAX_SAFE_INTEGER
            || typeof req.sessionId !== "string" || !/^sid:aff2:[0-9a-f]{64}$/.test(key) || key.length !== 73
            || !req.constraints.allowedPairs?.length) {
            throw new Error("invalid authoritative detached request");
        }
        let copy = null;
        if (snapshot !== null) {
            if (!(snapshot instanceof SessionPolicy) || Object.getPrototypeOf(snapshot) !== SessionPolicy.prototype) {
                throw new Error("invalid authoritative detached session");
            }
            copy = new SessionPolicy(snapshot.sessionKey, snapshot.workload, snapshot.source, snapshot.confidence, snapshot.pinnedModel, snapshot.pinnedBackend, snapshot.pinnedAt, snapshot.lastSeen);
            copy.lastSeen = snapshot.lastSeen; // preserve a malformed value for validation, not constructor defaulting
            copy.switchedAt = snapshot.switchedAt;
            copy.expiresAt = snapshot.expiresAt;
            copy.turnsSeen = snapshot.turnsSeen;
            copy.turnsSeenSemantics = snapshot.turnsSeenSemantics;
            copy.prefixTokens = snapshot.prefixTokens;
            copy.hydrateEwma(...snapshot.ewma, snapshot.observedCacheHitRate);
            copy.strandedCount = snapshot.strandedCount;
            copy.invalidatorsHash = snapshot.invalidatorsHash;
            this.validateDetachedSession(req, copy, now);
        }
        return copy;
    }
    validateDetachedSession(req, s, now) {
        const finite = (n) => typeof n === "number" && Number.isFinite(n) && Math.abs(n) <= Number.MAX_SAFE_INTEGER;
        const count = (n) => typeof n === "number" && Number.isSafeInteger(n) && n >= 0;
        const [hits, total] = s.ewma;
        if (s.sessionKey !== req.stickyKey() || s.invalidatorsHash !== req.invalidatorsFingerprint()
            || s.turnsSeenSemantics !== "recorded" || !count(s.turnsSeen) || s.turnsSeen < 1
            || !count(s.prefixTokens) || !count(s.strandedCount)
            || !Object.values(WorkloadClass).includes(s.workload) || !Object.values(WorkloadSource).includes(s.source)
            || !finite(s.confidence) || !(s.confidence >= 0 && s.confidence <= 1)
            || typeof s.pinnedModel !== "string" || !s.pinnedModel || typeof s.pinnedBackend !== "string" || !s.pinnedBackend
            || ![s.pinnedAt, s.lastSeen, s.expiresAt].every(finite)
            || !(s.pinnedAt <= s.lastSeen && s.lastSeen <= now && now < s.expiresAt)
            || (s.switchedAt !== null && (!finite(s.switchedAt) || !(s.pinnedAt <= s.switchedAt && s.switchedAt <= s.lastSeen)))
            || !finite(hits) || !finite(total) || !(0 <= hits && hits <= total && total <= 1)) {
            throw new Error("invalid authoritative detached session");
        }
        const observed = s.observedCacheHitRate;
        if (total === 0 ? observed !== null
            : !finite(observed) || !(observed >= 0 && observed <= 1) || Math.abs(observed - hits / total) > 1e-12) {
            throw new Error("invalid authoritative detached session");
        }
    }
    decideInternal(req, now, atUtc, useSession, detached, snapshot, pairLatencies = null) {
        this.validateIdentity(req);
        this.validateAllowedPairs(req);
        if (req.constraints.allowedPairs !== undefined && req.constraints.allowedPairs.length === 0) {
            throw new NoEligibleRouteError(true, "allowed_pairs explicitly empty; no eligible routes");
        }
        nestedResultHasImages(req);
        if (useSession)
            this.decisionCount += 1;
        const reasons = [];
        const w = this.config.weights;
        // ---- 1. workload class (Path A then Path B) -------------------------
        const signal = detached ? WorkloadResolver.prototype.resolve.call(this.resolver, req, false, false)
            : this.resolver.resolve(req, useSession);
        // A supplied resolver/classifier can change SDK result content. Recheck
        // once before features/estimation and scoring; later callbacks must keep
        // request fields stable for the remainder of this decision.
        const nestedVisionRequired = nestedResultHasImages(req);
        const available = (modelId) => detached
            ? this.backends.availableFor(modelId, now, true) : this.backends.availableFor(modelId, now);
        const workload = signal.workload;
        reasons.push(`workload=${workload} via ${signal.source}: ${signal.reason}`);
        const allowed = this.allowedModels(req);
        // Learned quality: one feature vector per decision, reused per card.
        const features = this.qualityModel
            ? extractFeatures(req, workload, this.qualityModel.checkpointFormat) : null;
        if (this.qualityModel && features) {
            const [covered, total] = this.qualityModel.coverage([...allowed]);
            if (covered > 0) {
                reasons.push(`learned-quality: ${covered}/${total} models have trained heads ` +
                    `(shrinkage k=${this.qualityModel.shrinkageK})`);
            }
        }
        // ---- 2. session shape ------------------------------------------------
        const prefixTokens = this.estimatePrefixTokens(req);
        const totalTokens = this.estimateTotalTokens(req);
        const gapS = req.expectedGapS ?? GAP_PRIOR[workload] ?? 60.0;
        const genS = req.expectedGenerationS ?? 0.0;
        let turns = req.expectedTurns;
        if (turns == null && signal.source === WorkloadSource.AgentProfile && req.agentProfile != null) {
            const hint = this.resolver.profiles.get(req.agentProfile)?.expectedTurns;
            if (hint != null) {
                // Zero is a valid total hint; the inclusive horizon below clamps it.
                if (Number.isSafeInteger(hint) && hint >= 0) {
                    turns = hint;
                    reasons.push(`expected turns from agent profile: ${turns}`);
                }
                else {
                    reasons.push("invalid agent profile expected turns; using workload prior");
                }
            }
        }
        turns ??= TURNS_PRIOR[workload] ?? 5;
        const stickyKey = req.stickyKey();
        // ---- 3. affinity ------------------------------------------------------
        const affinityEnabled = prefixTokens >= this.config.minPrefixTokensForAffinity;
        let prior = affinityEnabled ? affinityPrior(workload, gapS) : 0.0;
        const session = detached ? snapshot : useSession ? this.sessions.touch(stickyKey, now) : null;
        const pinnedModel = session?.pinnedModel ?? null;
        const pinnedBackend = session?.pinnedBackend ?? null;
        // Inclusive horizon: recorded turns BEFORE this request. Old snapshots
        // retain their explicitly marked, unchanged lookup-count baseline.
        const turnsRemaining = Math.max(1, turns - (session?.turnsSeen ?? 0));
        // ---- 3b. Rule F: cache-invalidating fields ----------------------------
        const invFp = req.invalidatorsFingerprint();
        let ruleFInvalidated = false;
        if (session) {
            if (session.invalidatorsHash === null) {
                session.invalidatorsHash = invFp;
            }
            else if (session.invalidatorsHash !== invFp) {
                ruleFInvalidated = true;
                session.invalidatorsHash = invFp;
                // Observations belonged to the previous known cache identity.
                // Use the ordinary prior until enough new compatible observations.
                session.hydrateEwma(0, 0, null);
                reasons.push("Rule F: cache-invalidating request fields changed (tool " +
                    "schema / image usage) — all candidates scored cold");
            }
        }
        // ---- 4. score every (model, backend) pair ------------------------------
        const scored = [];
        const overBudget = [];
        const cap = req.constraints.maxCostUsd ?? null;
        const segments = this.segmentTokens(req, prefixTokens);
        const ttlPlans = new Map();
        const longTokens = new Map();
        for (const card of this.prices.all()) {
            if (!allowed.has(card.modelId))
                continue;
            if (nestedVisionRequired && !card.supportsVision)
                continue;
            if (!this.passesHardConstraints(card, req, workload, totalTokens, features))
                continue;
            // Price and emit exactly the same per-model TTL recommendation.
            const sem = card.cache;
            const plan = new Map([...chooseTtlBySegment(sem, segments, gapS, genS).entries()].filter(([, ttl]) => sem.ttlOptions.includes(ttl)));
            ttlPlans.set(card.modelId, plan);
            longTokens.set(card.modelId, Math.min(prefixTokens, [...plan.entries()].reduce((sum, [k, ttl]) => sum + (ttl === "1h" ? segments.get(k) ?? 0 : 0), 0)));
            for (const backend of available(card.modelId)) {
                if (!req.allowsPair(card.modelId, backend.backendId))
                    continue;
                const cacheEligible = affinityEnabled && card.cache.canCache(prefixTokens);
                let hitRate = cacheEligible ? prior : 0.0;
                if (cacheEligible && session && card.modelId === pinnedModel
                    && (req.constraints.allowedPairs === undefined || backend.backendId === pinnedBackend)) {
                    hitRate = session.hitRate(prior);
                }
                if (ruleFInvalidated)
                    hitRate = 0.0;
                const [effectiveCard, factor] = this.prices.pairPrice(card.modelId, backend.backendId, backend.costFactor);
                const turnCost = this.estimateTurnCost(effectiveCard, prefixTokens, hitRate, 500, atUtc, totalTokens);
                const cost = turnCost * factor;
                const health = detached ? this.backends.peekHealth(backend.backendId) : this.backends.health(backend.backendId);
                if (!health)
                    throw new Error("backend health changed during detached scoring");
                let latency = (health.ewmaLatencyMs || card.p50LatencyMs) +
                    health.inFlight * 5.0 +
                    backend.coldStartRisk * 2000.0;
                // Whole measured E2E p50, not an additive queue/cold penalty.
                // Backend health and half-open/saturation checks still apply.
                if (pairLatencies !== null) {
                    const observed = pairLatencies(card.modelId, backend.backendId);
                    if (observed === undefined)
                        throw new Error("latency snapshot no longer matches eligible pair");
                    latency = observed;
                }
                const isWarm = cacheEligible && !!session &&
                    card.modelId === pinnedModel &&
                    backend.backendId === pinnedBackend;
                const affinityBonus = ruleFInvalidated ? 0.0 : isWarm ? hitRate : 0.0;
                let switchCost = 0.0;
                if (session && !isWarm && cacheEligible && !ruleFInvalidated) {
                    if (workload !== WorkloadClass.Batch) {
                        switchCost = prefixCost(effectiveCard, prefixTokens, 1, "5m", atUtc, longTokens.get(card.modelId), factor);
                    }
                }
                const quality = this.quality(card, workload, features);
                const overCap = cap !== null && cost > cap;
                // Closed-loop budget pacing on projected session spend.
                let budgetPenalty = 0.0;
                let projected = 0.0;
                const remaining = req.constraints.budgetRemainingUsd ?? null;
                if (remaining !== null && !overCap) {
                    projected = cost * Math.max(1, turnsRemaining);
                    if (projected > remaining)
                        budgetPenalty = projected - remaining;
                }
                const candReasons = [`hit_rate=${hitRate.toFixed(2)}`, `warm=${isWarm}`];
                if (pairLatencies !== null)
                    candReasons.push("latency_source=trusted_attempt_p50");
                if (effectiveCard.pairTariff !== null)
                    candReasons.push("price_source=pair_tariff");
                if (budgetPenalty > 0) {
                    candReasons.push(`budget pacing: projected $${projected.toFixed(4)} exceeds ` +
                        `$${remaining.toFixed(4)} remaining`);
                }
                const score = w.quality * quality -
                    w.cost * cost * w.qualityCostTradeoff -
                    w.cost * budgetPenalty -
                    w.latency * latency -
                    w.switchCost * switchCost +
                    w.affinity * affinityBonus;
                const candidate = {
                    modelId: card.modelId,
                    backendId: backend.backendId,
                    score,
                    quality,
                    costUsd: cost,
                    latencyMs: latency,
                    affinity: affinityBonus,
                    switchCostUsd: switchCost,
                    reasons: candReasons,
                };
                const entry = {
                    candidate, card: effectiveCard, backendId: backend.backendId,
                    backendCostFactor: factor,
                };
                if (overCap)
                    overBudget.push(entry);
                else
                    scored.push(entry);
            }
        }
        let budgetFallback = false;
        if (scored.length === 0 && overBudget.length > 0) {
            // A cap nothing meets is a preference, not an outage: cheapest wins.
            scored.push(...overBudget);
            budgetFallback = true;
        }
        if (scored.length === 0) {
            throw new NoEligibleRouteError(false, `every candidate was filtered out for workload=${workload}; ` +
                "check hard constraints (residency, context window, tool support) " +
                "and backend health");
        }
        if (budgetFallback) {
            // A warm pin may break an exact price tie, never the per-turn cost ranking.
            const notPinned = (s) => Number(s.candidate.modelId !== pinnedModel || s.backendId !== pinnedBackend);
            scored.sort((a, b) => (a.candidate.costUsd - b.candidate.costUsd) || (notPinned(a) - notPinned(b)));
        }
        else {
            scored.sort((a, b) => b.candidate.score - a.candidate.score);
        }
        const best = scored[0];
        // ---- 5. stickiness / migration ----------------------------------------
        let switched = false;
        let stranded = false;
        let chosenModel = best.candidate.modelId;
        let chosenBackend = best.candidate.backendId;
        if (budgetFallback) {
            reasons.push(`budget cap $${cap.toFixed(4)} excludes every candidate; ` +
                `chose the cheapest (${chosenModel}@${chosenBackend})`);
            if (session && (chosenModel !== pinnedModel || chosenBackend !== pinnedBackend)) {
                // Re-pin on record. A backend-only move need not lock the model.
                switched = true;
                if (chosenModel !== pinnedModel)
                    session.switchedAt = now;
            }
        }
        else if (session) {
            const pinnedAvailable = req.constraints.allowedPairs !== undefined
                ? scored.some((s) => s.candidate.modelId === session.pinnedModel)
                : available(session.pinnedModel).length > 0;
            const wantsSwitch = chosenModel !== session.pinnedModel;
            let forced = false;
            if (wantsSwitch && !pinnedAvailable) {
                forced = true;
                switched = true;
                session.switchedAt = now;
                reasons.push(`forced failover: pinned ${session.pinnedModel} has no healthy ` +
                    (req.constraints.allowedPairs !== undefined ? "eligible " : "")
                    + "backend (not a cost-driven switch)");
            }
            if (wantsSwitch && !forced) {
                // The viable stay pair may be a same-model overflow backend;
                // compare its actual factor, not that of a stale/filtered pin.
                const stayOptions = scored.filter(s => s.candidate.modelId === session.pinnedModel);
                const stayId = pickBackend(stickyKey, available(session.pinnedModel)
                    .filter(b => req.allowsPair(session.pinnedModel, b.backendId))
                    .map(b => b.backendId), session.pinnedBackend, this.identity);
                const stay = stayOptions.find(s => s.backendId === stayId) ?? stayOptions[0];
                if (!stay) {
                    switched = true;
                    session.switchedAt = now;
                    reasons.push(`pinned ${session.pinnedModel} produced no viable candidate; fell back to ${chosenModel}`);
                }
                else {
                    const verdict = evaluateSwitch(stay.card, best.card, prefixTokens, turnsRemaining, session.alreadySwitched, atUtc, ruleFInvalidated || stay.backendId !== session.pinnedBackend, { curWrite1hTokens: longTokens.get(stay.card.modelId),
                        tgtWrite1hTokens: longTokens.get(best.card.modelId),
                        curCostFactor: stay.backendCostFactor,
                        tgtCostFactor: best.backendCostFactor });
                    if (verdict.shouldSwitch) {
                        switched = true;
                        session.switchedAt = now;
                        reasons.push(`migrating: ${verdict.reason}`);
                    }
                    else {
                        stranded = !verdict.reason.startsWith("no-oscillation");
                        if (stranded)
                            session.strandedCount += 1;
                        chosenModel = session.pinnedModel;
                        chosenBackend = stay.backendId;
                        reasons.push(`staying pinned: ${verdict.reason}`);
                    }
                }
            }
            else if (!wantsSwitch) {
                // Same model only: keep the backend sticky, overflow accepts the miss.
                // Forced cross-model failover retains the ranked eligible pair.
                const healthyIds = available(chosenModel)
                    .filter((b) => req.allowsPair(chosenModel, b.backendId))
                    .map((b) => b.backendId);
                chosenBackend =
                    pickBackend(stickyKey, healthyIds, session.pinnedBackend, this.identity) ??
                        chosenBackend;
            }
        }
        // ---- 6. Resolve the final eligible pair ---------------------------
        const ordered = scored.map((s) => s.candidate);
        let final = ordered.find((c) => c.modelId === chosenModel && c.backendId === chosenBackend) ?? null;
        if (!final) {
            final = ordered.find((c) => c.modelId === chosenModel) ?? null;
            if (!final) {
                final = ordered[0];
                chosenModel = final.modelId;
                if (session && session.pinnedModel !== chosenModel) {
                    switched = true;
                    session.switchedAt = now;
                    reasons.push(`pinned ${session.pinnedModel} produced no viable candidate; ` +
                        `fell back to ${chosenModel}`);
                }
            }
            chosenBackend = final.backendId;
        }
        // ---- 7. TTL uses the actual selected model -------------------------
        // A sticky/fallback choice may differ from the ranked leader.
        const sem = this.prices.require(final.modelId).cache;
        const ttlBySegment = ttlPlans.get(final.modelId);
        if (sem.supportsMixedTtl && [...ttlBySegment.values()].includes("1h")) {
            reasons.push("mixed TTL: " + [...ttlBySegment.entries()].map(([k, v]) => k + "=" + v).join(", "));
        }
        return new Decision(final.modelId, final.backendId, workload, signal.source, signal.confidence, stickyKey, stickyKey, req.isFirstTurn, session !== null, switched, stranded, ttlBySegment, ordered, reasons, this.identity);
    }
    /**
     * Execution-layer hook: create or re-pin the session after a call completes,
     * mirroring the Python `Router._learn`. Without it, decision-only usage
     * never builds session state and turn 2 never sees a warm cache. Every
     * explicit call records one logical turn (not idempotent); v1 sidecar
     * records are predictions, not proof of completed upstream execution.
     * Pass the provider's usage counters when you have them.
     */
    recordDecision(req, d, usage, now = nowMonotonic()) {
        this.validateIdentity(req);
        const decisionIdentity = d.identity ?? DEFAULT_IDENTITY;
        if (decisionIdentity.scheme !== this.identity.scheme || decisionIdentity.namespace !== this.identity.namespace) {
            throw new Error("request/decision identity does not match configured engine");
        }
        if (this.identity.scheme === CANONICAL_V2 &&
            (d.stickyKey !== req.stickyKey() || d.sessionKey !== d.stickyKey)) {
            throw new Error("decision session identity does not match request");
        }
        let session = this.sessions.touch(d.stickyKey, now);
        if (!session) {
            session = new SessionPolicy(d.stickyKey, d.workload, d.workloadSource, d.workloadConfidence, d.modelId, d.backendId, now);
            session.invalidatorsHash = req.invalidatorsFingerprint();
        }
        else {
            const strictPairChanged = req.constraints.allowedPairs !== undefined
                && (session.pinnedModel !== d.modelId || session.pinnedBackend !== d.backendId);
            if (d.switched || strictPairChanged) {
                session.pinnedModel = d.modelId;
                session.pinnedBackend = d.backendId;
            }
            if (strictPairChanged) {
                session.hydrateEwma(0, 0, null);
            }
        }
        if (usage) {
            session.recordUsage(usage.cacheReadTokens, usage.cacheWriteTokens);
        }
        session.recordTurn();
        this.sessions.put(session, now);
        return session;
    }
    // ------------------------------------------------------------------ //
    validateIdentity(req) {
        if (req.identity.scheme !== this.identity.scheme || req.identity.namespace !== this.identity.namespace) {
            throw new Error("request identity does not match configured engine");
        }
    }
    /** Reject unknown exact mappings before any sidecar feedback or scoring. */
    validateAllowedPairs(req) {
        const pairs = req.constraints.allowedPairs;
        validateAllowedPairShape(pairs);
        if (pairs === undefined)
            return;
        for (const pair of pairs) {
            const spec = this.backends.spec(pair.backendId);
            if (!this.prices.get(pair.modelId) || !spec || !spec.supports(pair.modelId)) {
                throw new RequestValidationError("allowed_pairs contains unknown model/backend pair", `allowed_pairs contains unknown model/backend pair ${pair.modelId}@${pair.backendId}`);
            }
        }
    }
    allowedModels(req) {
        let allowed = null;
        if (req.agentProfile) {
            const profile = this.resolver.profiles.get(req.agentProfile);
            if (profile?.allowedModels && profile.allowedModels.length > 0) {
                allowed = new Set(profile.allowedModels.filter((m) => this.prices.get(m) !== undefined));
            }
        }
        const pool = req.constraints.allowedModels;
        if (pool && (pool instanceof Set ? pool.size > 0 : [...pool].length > 0)) {
            const restricted = new Set([...pool].filter((m) => this.prices.get(m) !== undefined));
            allowed = allowed === null ? restricted : new Set([...allowed].filter((m) => restricted.has(m)));
        }
        return allowed ?? new Set(this.prices.ids());
    }
    passesHardConstraints(card, req, workload, promptTokens, features = null) {
        const quality = this.quality(card, workload, features);
        if (quality < 0)
            return false;
        if (this.config.weights.minQuality > 0 && quality < this.config.weights.minQuality) {
            return false;
        }
        if (req.constraints.requireTools && !card.supportsTools)
            return false;
        if (!card.supportsVision && req.hasImages())
            return false;
        const tags = req.constraints.residencyTags;
        if (tags && tags.size > 0) {
            for (const t of tags) {
                if (!card.residencyTags.has(t))
                    return false;
            }
        }
        // Pre-call context validation (full prompt + headroom for the response).
        if (card.contextWindow &&
            promptTokens + this.config.contextHeadroomTokens > card.contextWindow) {
            return false;
        }
        return true;
    }
    segmentTokens(req, prefixTokens) {
        const toks = (s) => Math.trunc(textChars(s) * this.config.estTokensPerChar);
        const boundary = prefixBoundary(req.messages);
        const sysChars = req.messages.slice(0, boundary)
            .filter(m => CONTROL_ROLES.has(m.role)).reduce((n, m) => n + textChars(estimateText(m)), 0);
        const sysT = Math.trunc(sysChars * this.config.estTokensPerChar);
        const toolsT = req.tools.reduce((a, t) => a + toks(JSON.stringify(t)), 0);
        const retrT = req.retrieved.reduce((a, r) => a + toks(r), 0);
        const histT = Math.max(0, prefixTokens - sysT - toolsT - retrT);
        const out = new Map();
        if (toolsT)
            out.set(SegmentKind.Tools, toolsT);
        if (sysT)
            out.set(SegmentKind.System, sysT);
        if (retrT)
            out.set(SegmentKind.Retrieved, retrT);
        if (histT)
            out.set(SegmentKind.History, histT);
        return out;
    }
}
