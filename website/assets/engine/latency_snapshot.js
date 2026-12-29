const MAX_PAIRS = 16;
const MAX_MS = Number.MAX_SAFE_INTEGER;
const MAX_WINDOW_MS = 60_000;
const MAX_SAMPLES = 1_000_000;
const MAX_LATENCY_MS = 3_600_000;
const METRIC = "successful_completed_exact_pair_attempt_p50_ms";
const BINDINGS = ["scope_ref", "frame_ref", "source_ref", "source_epoch", "cohort_ref"];
const CONTEXT = [...BINDINGS, "session_key", "max_age_ms", "max_window_ms", "min_samples"];
const SNAPSHOT = [...BINDINGS, "version", "metric", "window_start_ms", "window_end_ms", "accepted_at_ms", "rows"];
const ROW = ["model_id", "backend_id", "sample_count", "p50_ms"];
const bad = () => new Error("invalid trusted latency snapshot or context");
/** Accept a plain record with exact own data fields, not accessor callbacks. */
function obj(value, fields) {
    if (value === null || typeof value !== "object" || Array.isArray(value)
        || ![Object.prototype, null].includes(Object.getPrototypeOf(value))
        || Reflect.ownKeys(value).length !== fields.length)
        throw bad();
    const copy = Object.create(null);
    for (const k of fields) {
        const field = Object.getOwnPropertyDescriptor(value, k);
        if (!field || !Object.hasOwn(field, "value"))
            throw bad();
        copy[k] = field.value;
    }
    return copy;
}
function integer(value, lo, hi) {
    if (typeof value !== "number" || !Number.isSafeInteger(value) || value < lo || value > hi)
        throw bad();
    return value === 0 ? 0 : value;
}
function labels(record) {
    for (const name of BINDINGS) {
        const v = record[name];
        if (typeof v !== "string" || v.length < 1 || v.length > 64
            || ((name === "scope_ref" || name === "frame_ref")
                ? v.length !== 64 || /[^0-9a-f]/.test(v)
                : /[^A-Za-z0-9._:-]/.test(v)))
            throw bad();
    }
}
/** Bound UTF-16 storage before counting Unicode scalar values, matching
 * the Python snapshot row bound. Lone surrogates are not scalar IDs. */
function pairId(value) {
    return typeof value === "string" && value.length > 0 && value.length <= 512
        && !/[\uD800-\uDFFF]/u.test(value) && [...value].length <= 256;
}
/** Exact tuple encoding, never a delimiter-joined key. */
const key = (m, b) => JSON.stringify([m, b]);
/** Caller first validates request/fleet membership. Host clock is the existing
 * detached seconds domain, converted to ms for evidence ages only. No SDK
 * authentication or new authorization is inferred from enrichment labels. */
export function resolvePairLatencies(context, signals, allowedPairs, sessionKey, now) {
    const ctx = obj(context, CONTEXT);
    labels(ctx);
    if (ctx.session_key !== sessionKey)
        throw bad();
    const maxAge = integer(ctx.max_age_ms, 1, MAX_WINDOW_MS);
    const maxWindow = integer(ctx.max_window_ms, 1, MAX_WINDOW_MS);
    const minSamples = integer(ctx.min_samples, 1, MAX_SAMPLES);
    if (typeof now !== "number" || !Number.isFinite(now) || now < 0 || now > MAX_MS / 1000)
        throw bad();
    const nowMs = Math.floor(now * 1000);
    if (!Number.isSafeInteger(nowMs) || !allowedPairs.length)
        throw bad();
    if (signals == null)
        return null;
    const snap = obj(signals, SNAPSHOT);
    labels(snap);
    if (snap.version !== 1 || snap.metric !== METRIC || BINDINGS.some(k => snap[k] !== ctx[k]))
        throw bad();
    const start = integer(snap.window_start_ms, 0, nowMs);
    const end = integer(snap.window_end_ms, start + 1, nowMs);
    integer(snap.accepted_at_ms, end, nowMs);
    if (end - start > maxWindow)
        throw bad();
    const rows = snap.rows;
    if (!Array.isArray(rows) || rows.length > MAX_PAIRS || Reflect.ownKeys(rows).length !== rows.length + 1)
        throw bad();
    // Inputs are already known exact configured pairs from the request (not
    // from signals). Duplicate request pairs have normal engine set semantics.
    const allowed = new Set();
    for (const pair of allowedPairs) {
        allowed.add(key(pair.modelId, pair.backendId));
        if (allowed.size > MAX_PAIRS)
            break;
    }
    const overCap = allowed.size > MAX_PAIRS;
    const seen = new Set();
    const measured = new Map();
    for (let i = 0; i < rows.length; i++) {
        const item = Object.getOwnPropertyDescriptor(rows, String(i));
        if (!item || !Object.hasOwn(item, "value"))
            throw bad();
        const row = obj(item.value, ROW);
        const m = row.model_id, b = row.backend_id;
        if (!pairId(m) || !pairId(b))
            throw bad();
        const pair = key(m, b);
        const eligible = overCap ? allowedPairs.some(p => p.modelId === m && p.backendId === b)
            : allowed.has(pair);
        if (!eligible || seen.has(pair))
            throw bad();
        seen.add(pair);
        const count = integer(row.sample_count, 0, MAX_SAMPLES);
        if (row.p50_ms !== null) {
            const value = integer(row.p50_ms, 0, MAX_LATENCY_MS);
            if (count === 0)
                throw bad();
            if (count >= minSamples)
                measured.set(pair, value);
        }
    }
    // Whole-cohort fallback, not measured estimates mixed with legacy priors.
    return nowMs - end >= maxAge || overCap || measured.size !== allowed.size
        ? null : (model, backend) => measured.get(key(model, backend));
}
