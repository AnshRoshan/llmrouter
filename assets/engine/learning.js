/**
 * Learned quality heads — the inference half of llmrouter.learning (Python).
 *
 *   quality(m, x) = clamp( prior(m, workload) + λ · (b + w·x), 0, 1 )
 *   λ = n / (n + k)
 *
 * Training lives in Python only; this module consumes checkpoints. Historical
 * v1 checkpoints retain their original runtime-local feature extraction.
 * V2 checkpoints opt into a shared portable feature encoder and keep the
 * fixed feature order and float64 head accumulation.
 */
import { canonicalEncode } from "./canonical_identity.js";
import { CODE_MARKERS } from "./signals.js";
import { WorkloadClass } from "./types.js";
export const CHECKPOINT_FORMAT = "llmrouter-quality-v1";
export const PORTABLE_CHECKPOINT_FORMAT = "llmrouter-quality-v2";
function checkCheckpointFormat(value) {
    if (value !== CHECKPOINT_FORMAT && value !== PORTABLE_CHECKPOINT_FORMAT) {
        throw new Error(`unsupported checkpoint format ${String(value)}`);
    }
}
/** FIXED ORDER — mirrors Python FEATURE_NAMES. Checked against the checkpoint. */
export const FEATURE_NAMES = [
    "wl_agent", "wl_chat", "wl_rag", "wl_batch", "wl_code", "wl_vision",
    "has_tools", "has_tool_results", "has_images",
    "n_tools", "tool_schema_size", "prefix_size",
    "turn_depth", "is_first_turn", "code_markers",
    "retrieved_count", "user_text_size",
];
export const N_FEATURES = FEATURE_NAMES.length;
const WORKLOAD_ONEHOT = [
    WorkloadClass.Agent, WorkloadClass.Chat, WorkloadClass.Rag,
    WorkloadClass.Batch, WorkloadClass.Code, WorkloadClass.Vision,
];
function logNorm(chars, divisor) {
    return Math.min(1.0, Math.log10(1.0 + chars) / divisor);
}
/** Literal portable text projection. Never stringify an unknown object. */
function portableText(message) {
    if (typeof message.content === "string")
        return message.content;
    const out = [];
    for (const block of message.content) {
        if (typeof block === "string")
            out.push(block);
        else if (block !== null && typeof block === "object") {
            const item = block;
            const value = item.type === "text" ? item.text :
                item.type === "tool_result" ? item.content : undefined;
            if (typeof value === "string")
                out.push(value);
        }
    }
    return out.join("\n");
}
function scalarLength(text) {
    let length = 0;
    for (const ch of text) {
        const point = ch.codePointAt(0);
        if (point >= 0xd800 && point <= 0xdfff) {
            throw new Error("portable quality features require Unicode scalar strings");
        }
        length += 1;
    }
    return length;
}
export function extractFeatures(req, workload, checkpointFormat = CHECKPOINT_FORMAT) {
    checkCheckpointFormat(checkpointFormat);
    const portable = checkpointFormat === PORTABLE_CHECKPOINT_FORMAT;
    const onehot = WORKLOAD_ONEHOT.map((w) => (w === workload ? 1.0 : 0.0));
    let toolChars = 0;
    for (const t of req.tools) {
        toolChars += portable ? canonicalEncode(t).length : JSON.stringify(t).length;
    }
    const length = portable ? scalarLength : (text) => text.length;
    let prefixChars = 0;
    for (const m of req.messages) {
        if (m.role !== "user" || !req.isFirstTurn) {
            prefixChars += length(portable ? portableText(m) : m.text);
        }
    }
    for (const r of req.retrieved)
        prefixChars += length(r);
    const firstUser = portable ? req.messages.find(m => m.role === "user") : undefined;
    const userText = portable ? (firstUser ? portableText(firstUser) : "") : req.firstUserText();
    const codeHits = CODE_MARKERS.filter((mk) => userText.includes(mk)).length;
    return [
        ...onehot,
        req.tools.length ? 1.0 : 0.0,
        req.hasToolResults() ? 1.0 : 0.0,
        req.hasImages() ? 1.0 : 0.0,
        Math.min(1.0, req.tools.length / 8.0),
        logNorm(toolChars, 5.0),
        logNorm(prefixChars + toolChars, 5.0),
        Math.min(1.0, req.turnIndex / 25.0),
        req.isFirstTurn ? 1.0 : 0.0,
        Math.min(1.0, codeHits / 6.0),
        Math.min(1.0, req.retrieved.length / 4.0),
        logNorm(length(userText), 4.0),
    ];
}
function portableNumber(value) {
    return typeof value === "number" && Number.isFinite(value) &&
        (!Number.isInteger(value) || Number.isSafeInteger(value));
}
function validatePortableHead(bias, weights, samples) {
    if (!portableNumber(bias) || !Array.isArray(weights) || weights.length !== N_FEATURES ||
        !Array.from(weights).every(portableNumber) || !portableNumber(samples) ||
        samples < 0 || !Number.isSafeInteger(samples)) {
        throw new Error("portable checkpoint requires finite numeric weights and nonnegative safe-integer samples");
    }
}
function validatePortableShrinkage(k) {
    if (!portableNumber(k) || k <= 0) {
        throw new Error("portable checkpoint requires positive finite shrinkage_k");
    }
}
export class QualityModel {
    heads;
    shrinkageK;
    checkpointFormat;
    constructor(heads, shrinkageK = 20.0, checkpointFormat = CHECKPOINT_FORMAT) {
        this.heads = heads;
        this.shrinkageK = shrinkageK;
        this.checkpointFormat = checkpointFormat;
        checkCheckpointFormat(checkpointFormat);
        if (checkpointFormat === PORTABLE_CHECKPOINT_FORMAT) {
            validatePortableShrinkage(shrinkageK);
            for (const head of heads.values())
                validatePortableHead(head.bias, head.weights, head.samples);
        }
    }
    /** b + w·x, accumulated in feature order (same float64 ops as Python). */
    static raw(head, x) {
        let acc = head.bias;
        for (let i = 0; i < x.length; i++)
            acc += head.weights[i] * x[i];
        return acc;
    }
    /** Blended quality: prior + shrunk learned delta. Falls back to the prior
     *  when the model has no head or the prior says "unsupported" (q < 0). */
    quality(card, workload, x) {
        const base = card.quality(workload);
        const head = this.heads.get(card.modelId);
        if (head === undefined || base < 0)
            return base;
        const lam = head.samples / (head.samples + this.shrinkageK);
        return Math.min(1.0, Math.max(0.0, base + lam * QualityModel.raw(head, x)));
    }
    coverage(modelIds) {
        let n = 0;
        for (const m of modelIds)
            if (this.heads.has(m))
                n += 1;
        return [n, modelIds.length];
    }
    static fromJson(obj) {
        const format = obj.format;
        checkCheckpointFormat(format);
        const names = obj.feature_names;
        if (!names || names.length !== FEATURE_NAMES.length ||
            names.some((n, i) => n !== FEATURE_NAMES[i])) {
            throw new Error("checkpoint feature set does not match this engine version — " +
                "retrain it with `llmrouter train`");
        }
        if (format === PORTABLE_CHECKPOINT_FORMAT) {
            validatePortableShrinkage(obj.shrinkage_k === undefined ? 20 : obj.shrinkage_k);
            const rawHeads = obj.heads === undefined ? {} : obj.heads;
            if (rawHeads === null || typeof rawHeads !== "object" || Array.isArray(rawHeads)) {
                throw new Error("portable checkpoint heads must be an object");
            }
            for (const head of Object.values(rawHeads)) {
                if (head === null || typeof head !== "object" || Array.isArray(head)) {
                    throw new Error("portable checkpoint head must be an object");
                }
                validatePortableHead(head.bias, head.weights, head.samples);
            }
        }
        const heads = new Map();
        for (const [mid, h] of Object.entries((obj.heads ?? {}))) {
            if (h.weights.length !== N_FEATURES) {
                throw new Error(`head ${mid} has ${h.weights.length} weights, expected ${N_FEATURES}`);
            }
            heads.set(mid, {
                bias: Number(h.bias),
                weights: h.weights.map(Number),
                samples: Number(h.samples),
            });
        }
        return new QualityModel(heads, Number(obj.shrinkage_k ?? 20.0), format);
    }
}
