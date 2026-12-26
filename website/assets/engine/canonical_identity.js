/** Matched language-independent identity bytes. Browser-safe, zero dependencies. */
import { sha256 } from "./hash.js";
export const LEGACY_V1 = "legacy-v1";
export const CANONICAL_V2 = "canonical-v2";
export const MAX_DEPTH = 64;
export const MAX_BYTES = 16 * 1024 * 1024;
const utf8Encoder = new TextEncoder();
const PREFIX = utf8Encoder.encode("llmrouter-identity-v2\0");
function utf8(value) {
    // TextEncoder replaces unpaired surrogate code units; reject instead.
    for (const ch of value) {
        const point = ch.codePointAt(0);
        if (point >= 0xd800 && point <= 0xdfff) {
            throw new Error("canonical identity requires Unicode scalar strings");
        }
    }
    return utf8Encoder.encode(value);
}
function compareBytes(a, b) {
    for (let i = 0; i < Math.min(a.length, b.length); i++) {
        if (a[i] !== b[i])
            return a[i] - b[i];
    }
    return a.length - b.length;
}
/** Canonical JSON value bytes. Object keys sort lexically by raw UTF-8 bytes. */
export function canonicalEncode(value) {
    // A growable buffer avoids one tiny allocation per value/field in the result.
    let out = new Uint8Array(256);
    let used = 0;
    function reserve(n) {
        if (used + n > MAX_BYTES)
            throw new Error("canonical identity exceeds byte limit");
        if (used + n > out.length) {
            const next = new Uint8Array(Math.min(MAX_BYTES, Math.max(used + n, out.length * 2)));
            next.set(out);
            out = next;
        }
    }
    function byte(n) { reserve(1); out[used++] = n; }
    function append(data) { reserve(data.length); out.set(data, used); used += data.length; }
    function length(n) {
        if (n > MAX_BYTES)
            throw new Error("canonical identity exceeds byte limit");
        reserve(4);
        new DataView(out.buffer).setUint32(used, n);
        used += 4;
    }
    function string(item) {
        const bytes = utf8(item);
        byte(0x73);
        length(bytes.length);
        append(bytes);
    }
    function visit(item, depth) {
        if (depth > MAX_DEPTH)
            throw new Error("canonical identity exceeds nesting limit");
        if (item === null)
            byte(0x6e);
        else if (typeof item === "boolean")
            byte(item ? 0x74 : 0x66);
        else if (typeof item === "number") {
            if (!Number.isFinite(item) || (Number.isInteger(item) && !Number.isSafeInteger(item))) {
                throw new Error("canonical identity requires finite numbers and safe integers");
            }
            byte(0x64);
            reserve(8);
            new DataView(out.buffer).setFloat64(used, item === 0 ? 0 : item);
            used += 8;
        }
        else if (typeof item === "string")
            string(item);
        else if (Array.isArray(item)) {
            byte(0x61);
            length(item.length);
            for (let i = 0; i < item.length; i++) {
                const field = Object.getOwnPropertyDescriptor(item, String(i));
                if (!field || !("value" in field))
                    throw new Error("canonical identity requires dense JSON arrays");
                visit(field.value, depth + 1);
            }
            if (Reflect.ownKeys(item).length !== item.length + 1) {
                throw new Error("canonical identity requires JSON arrays");
            }
        }
        else if (typeof item === "object" &&
            (Object.getPrototypeOf(item) === Object.prototype || Object.getPrototypeOf(item) === null)) {
            const keys = Reflect.ownKeys(item).map(key => {
                if (typeof key !== "string")
                    throw new Error("canonical identity requires string object keys");
                return { key, bytes: utf8(key) };
            }).sort((a, b) => compareBytes(a.bytes, b.bytes));
            byte(0x6f);
            length(keys.length);
            for (const { key, bytes } of keys) {
                const field = Object.getOwnPropertyDescriptor(item, key);
                if (!field.enumerable || !("value" in field))
                    throw new Error("canonical identity requires JSON object fields");
                if (depth + 1 > MAX_DEPTH)
                    throw new Error("canonical identity exceeds nesting limit");
                byte(0x73);
                length(bytes.length);
                append(bytes);
                visit(field.value, depth + 1);
            }
        }
        else
            throw new Error("canonical identity supports only JSON values");
    }
    visit(value, 0);
    return out.slice(0, used);
}
/** First 16 bytes of domain-separated SHA-256, lower-case hexadecimal. */
export function canonicalDigest(domain, value) {
    if (typeof domain !== "string" || !domain)
        throw new Error("canonical identity requires a nonempty domain");
    const encoded = canonicalEncode([domain, value]);
    const material = new Uint8Array(PREFIX.length + encoded.length);
    material.set(PREFIX);
    material.set(encoded, PREFIX.length);
    return Array.from(sha256(material).subarray(0, 16), b => b.toString(16).padStart(2, "0")).join("");
}
export function identityConfig(scheme = LEGACY_V1, namespace = null) {
    if (scheme === LEGACY_V1) {
        if (namespace !== null)
            throw new Error("identity namespace requires canonical-v2");
    }
    else if (scheme === CANONICAL_V2) {
        if (typeof namespace !== "string" || [...namespace].length < 1 || [...namespace].length > 128
            || /^ *$/.test(namespace) || /[\x00-\x1f\x7f]/.test(namespace)) {
            throw new Error("canonical-v2 requires an operator identity namespace (1–128 characters)");
        }
        utf8(namespace);
    }
    else
        throw new Error("unknown identity scheme");
    return Object.freeze({ scheme, namespace });
}
export const DEFAULT_IDENTITY = identityConfig();
