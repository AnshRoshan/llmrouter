/** Strict operator-owned registry loader. No credentials, URLs, discovery, or
 * bundled fallback cards. Pricing and performance values are operator estimates. */
import { closeSync, openSync, readSync } from "node:fs";
import { createHash } from "node:crypto";
import { TextDecoder } from "node:util";
import { BackendRegistry, BackendSpec } from "./backends.js";
import { CacheSemantics, PairTariff, PriceCard, PriceRegistry } from "./pricing.js";
import { DeploymentClass, WorkloadClass } from "./types.js";

export const FLEET_SCHEMA = "llmrouter-fleet-v1";
export const FLEET_SCHEMA_V2 = "llmrouter-fleet-v2";
export const MAX_CONFIG_BYTES = 1024 * 1024;
const MAX_NUMBER = 1_000_000_000;
const MAX_INT = 2_147_483_647;
const ID = /^[A-Za-z0-9][A-Za-z0-9._:/@+~%-]{0,127}$/;
// Preserve ordinary model:version IDs, but reject common URI scheme prefixes.
const URI_PREFIX = /^(?:https?|wss?|ftps?|file|data|mailto|ssh|s3|gs|urn|tel|ldaps?|redis|rediss|postgres(?:ql)?|mysql|mongodb(?:\+srv)?|amqps?):/i;
const MODEL_REQUIRED = [
  "model_id", "input_per_mtok", "output_per_mtok", "context_window",
  "supports_tools", "supports_vision", "quality_prior", "p50_latency_ms", "cache",
];
const CACHE_REQUIRED = [
  "read_mult", "write_mult_5m", "write_mult_1h", "min_cacheable_tokens",
  "ttl_options", "ttl_refreshes_on_hit", "supports_mixed_ttl", "max_breakpoints",
];
const BACKEND_REQUIRED = ["backend_id", "models", "deployment"];
const BACKEND_OPTIONAL = [
  "priority", "timeout_s", "max_concurrency", "cold_start_risk", "cost_factor",
  "capacity_rps",
];
const PAIR_TARIFF_REQUIRED = [
  "model_id", "backend_id", "input_per_mtok", "output_per_mtok", "cache_read_per_mtok",
  "cache_write_5m_per_mtok", "cache_write_1h_per_mtok",
];
const WORKLOADS = Object.values(WorkloadClass);
const DEPLOYMENTS = Object.values(DeploymentClass);
type Obj = Record<string, unknown>;

function obj(value: unknown, field: string, required: readonly string[],
  optional: readonly string[] = []): Obj {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    throw new Error(FIELD(field, "expected an object"));
  }
  const row = value as Obj;
  const allowed = new Set([...required, ...optional]);
  if (Object.keys(row).some(k => !allowed.has(k))) {
    throw new Error(FIELD(field, "unknown fields"));
  }
  for (const key of required) {
    if (!Object.hasOwn(row, key)) throw new Error(FIELD(field + "." + key, "required"));
  }
  return row;
}
function FIELD(field: string, msg: string): string { return field + ": " + msg; }
function at(field: string, index: number): string { return field + "[" + index + "]"; }
function opt(row: Obj, key: string, fallback: unknown): unknown {
  return Object.hasOwn(row, key) ? row[key] : fallback;
}
function arr(value: unknown, field: string, nonempty = false): unknown[] {
  if (!Array.isArray(value) || (nonempty && value.length === 0)) {
    throw new Error(FIELD(field, nonempty ? "expected a nonempty array" : "expected an array"));
  }
  for (let i = 0; i < value.length; i++) {
    if (!Object.hasOwn(value, i)) throw new Error(FIELD(field, "sparse array"));
  }
  return value;
}
function choice<T extends string>(value: unknown, field: string, options: readonly T[]): T {
  if (typeof value !== "string" || !options.includes(value as T)) {
    throw new Error(FIELD(field, "expected one of " + options.join(", ")));
  }
  return value as T;
}
function id(value: unknown, field: string): string {
  if (typeof value !== "string" || ID.exec(value)?.[0] !== value) {
    throw new Error(FIELD(field, "expected non-sensitive identifier (1-128 ASCII characters)"));
  }
  if (value.includes("://") || URI_PREFIX.test(value) ||
      (value.includes("@") && value.split("@", 1)[0].includes(":"))) {
    throw new Error(FIELD(field, "URL-like identifiers are not accepted"));
  }
  return value;
}
function ids(value: unknown, field: string, nonempty = false): string[] {
  const result = arr(value, field, nonempty).map((v, i) => id(v, at(field, i)));
  if (new Set(result).size !== result.length) throw new Error(FIELD(field, "duplicate identifiers"));
  return result;
}
function num(value: unknown, field: string, maximum = MAX_NUMBER, positive = false): number {
  if (typeof value !== "number" || !Number.isFinite(value) ||
      value < 0 || value > maximum || (positive && value === 0)) {
    throw new Error(FIELD(field, "number out of range"));
  }
  return value;
}
function integer(value: unknown, field: string, minimum = 0, maximum = MAX_INT): number {
  const n = num(value, field, maximum);
  if (!Number.isInteger(n) || n < minimum) throw new Error(FIELD(field, "expected an integer in range"));
  return n;
}
function bool(value: unknown, field: string): boolean {
  if (typeof value !== "boolean") throw new Error(FIELD(field, "expected a boolean"));
  return value;
}
function cache(value: unknown, field: string): CacheSemantics {
  const row = obj(value, field, CACHE_REQUIRED);
  const ttls = arr(row.ttl_options, field + ".ttl_options").map((v, i) =>
    choice(v, at(field + ".ttl_options", i), ["5m", "1h"]));
  if (new Set(ttls).size !== ttls.length) throw new Error(FIELD(field + ".ttl_options", "duplicate TTL"));
  if (ttls.length > 0 && !ttls.includes("5m")) {
    throw new Error(FIELD(field + ".ttl_options", "1h-only TTL is not supported"));
  }
  const mixed = bool(row.supports_mixed_ttl, field + ".supports_mixed_ttl");
  const breakpoints = integer(row.max_breakpoints, field + ".max_breakpoints");
  if (mixed && (ttls.length !== 2 || breakpoints < 2)) {
    throw new Error(FIELD(field, "mixed TTL requires both tiers and at least two breakpoints"));
  }
  if (ttls.length === 0 && breakpoints !== 0) {
    throw new Error(FIELD(field, "breakpoints require a TTL tier"));
  }
  return new CacheSemantics(
    num(row.read_mult, field + ".read_mult"),
    num(row.write_mult_5m, field + ".write_mult_5m"),
    num(row.write_mult_1h, field + ".write_mult_1h"),
    integer(row.min_cacheable_tokens, field + ".min_cacheable_tokens"),
    ttls,
    bool(row.ttl_refreshes_on_hit, field + ".ttl_refreshes_on_hit"),
    mixed,
    breakpoints,
  );
}
function model(value: unknown, field: string): PriceCard {
  const row = obj(value, field, MODEL_REQUIRED, ["residency_tags", "deployment"]);
  const prior = obj(row.quality_prior, field + ".quality_prior", WORKLOADS);
  const quality: Record<string, number> = {};
  for (const key of WORKLOADS) quality[key] = num(prior[key], field + ".quality_prior." + key, 1);
  return new PriceCard(
    id(row.model_id, field + ".model_id"),
    num(row.input_per_mtok, field + ".input_per_mtok"),
    num(row.output_per_mtok, field + ".output_per_mtok"),
    cache(row.cache, field + ".cache"),
    integer(row.context_window, field + ".context_window", 1),
    bool(row.supports_tools, field + ".supports_tools"),
    bool(row.supports_vision, field + ".supports_vision"),
    choice(opt(row, "deployment", "api"), field + ".deployment", DEPLOYMENTS),
    new Set(ids(opt(row, "residency_tags", []), field + ".residency_tags")),
    quality,
    num(row.p50_latency_ms, field + ".p50_latency_ms"),
  );
}
function backend(value: unknown, field: string): BackendSpec {
  const row = obj(value, field, BACKEND_REQUIRED, BACKEND_OPTIONAL);
  const cap = opt(row, "capacity_rps", null);
  return new BackendSpec(id(row.backend_id, field + ".backend_id"), {
    deployment: choice(row.deployment, field + ".deployment", DEPLOYMENTS),
    models: ids(row.models, field + ".models", true),
    priority: integer(opt(row, "priority", 0), field + ".priority"),
    timeoutS: num(opt(row, "timeout_s", 60), field + ".timeout_s", MAX_NUMBER, true),
    maxConcurrency: integer(opt(row, "max_concurrency", 64), field + ".max_concurrency", 1),
    coldStartRisk: num(opt(row, "cold_start_risk", 0), field + ".cold_start_risk", 1),
    costFactor: num(opt(row, "cost_factor", 1), field + ".cost_factor"),
    capacityRps: cap === null ? null : num(cap, field + ".capacity_rps", MAX_NUMBER, true),
  });
}
function pairTariff(value: unknown, field: string): PairTariff {
  const row = obj(value, field, PAIR_TARIFF_REQUIRED);
  return new PairTariff(
    id(row.model_id, field + ".model_id"), id(row.backend_id, field + ".backend_id"),
    num(row.input_per_mtok, field + ".input_per_mtok"),
    num(row.output_per_mtok, field + ".output_per_mtok"),
    num(row.cache_read_per_mtok, field + ".cache_read_per_mtok"),
    num(row.cache_write_5m_per_mtok, field + ".cache_write_5m_per_mtok"),
    num(row.cache_write_1h_per_mtok, field + ".cache_write_1h_per_mtok"),
  );
}
export interface FleetRegistries {
  prices: PriceRegistry;
  backends: BackendRegistry;
}
/** Validate a parsed value. Use parseFleetJson/loadFleet for JSON text/files
 * to additionally enforce duplicate JSON object fields. */
export function parseFleet(value: unknown): FleetRegistries {
  const v2 = value !== null && typeof value === "object" && !Array.isArray(value)
    && Object.hasOwn(value, "schema") && (value as Obj).schema === FLEET_SCHEMA_V2;
  const cfg = obj(value, "fleet", ["schema", "models", "backends", ...(v2 ? ["pair_tariffs"] : [])]);
  choice(cfg.schema, "fleet.schema", [FLEET_SCHEMA, FLEET_SCHEMA_V2]);
  const cards = new Map<string, PriceCard>();
  arr(cfg.models, "fleet.models", true).forEach((value, i) => {
    const card = model(value, at("fleet.models", i));
    if (cards.has(card.modelId)) throw new Error("fleet.models: duplicate model ID");
    cards.set(card.modelId, card);
  });
  const backends: BackendSpec[] = [], backendIds = new Set<string>(), covered = new Set<string>();
  arr(cfg.backends, "fleet.backends", true).forEach((value, i) => {
    const spec = backend(value, at("fleet.backends", i));
    if (backendIds.has(spec.backendId)) throw new Error("fleet.backends: duplicate backend ID");
    for (const modelId of spec.models) {
      if (!cards.has(modelId)) throw new Error(FIELD(at("fleet.backends", i) + ".models", "unknown model ID"));
      covered.add(modelId);
    }
    backendIds.add(spec.backendId);
    backends.push(spec);
  });
  if (covered.size !== cards.size) throw new Error("fleet.models: each model must have an explicit backend");
  const tariffs: PairTariff[] = [];
  const registry = new BackendRegistry(backends);
  if (v2) {
    const rows = arr(cfg.pair_tariffs, "fleet.pair_tariffs", true);
    const membershipCount = backends.reduce((count, b) => count + b.models.length, 0);
    if (rows.length > membershipCount) throw new Error("fleet.pair_tariffs: exceeds configured pairs");
    const seen = new Map<string, Set<string>>();
    rows.forEach((value, i) => {
      const field = at("fleet.pair_tariffs", i);
      const tariff = pairTariff(value, field);
      if (!cards.has(tariff.modelId) || !registry.spec(tariff.backendId)?.supports(tariff.modelId)) {
        throw new Error(FIELD(field, "unknown or unconfigured model/backend pair"));
      }
      let pairBackends = seen.get(tariff.modelId);
      if (!pairBackends) seen.set(tariff.modelId, pairBackends = new Set());
      if (pairBackends.has(tariff.backendId)) throw new Error(FIELD(field, "duplicate pair tariff"));
      pairBackends.add(tariff.backendId);
      tariffs.push(tariff);
    });
  }
  return {prices: new PriceRegistry(cards, tariffs), backends: registry};
}

/** JSON.parse validates JSON syntax, but drops duplicate keys before a reviver
 * can see them. On already-valid JSON, scan structural tokens and string keys
 * (decode escaped spellings) at each object depth, rejecting duplicates. */
export function rejectDuplicateKeys(text: string): void {
  const stack: (Set<string> | null)[] = [];
  // Advance a single cursor through the UTF-16 input. No regex backtracking
  // or restarting a string scan at an escaped quote. JSON.parse has already
  // validated all syntax; only object keys need to be decoded here.
  for (let index = 0; index < text.length;) {
    const token = text[index++];
    if (token === "{") stack.push(new Set());
    else if (token === "[") stack.push(null);
    else if (token === "}" || token === "]") stack.pop();
    else if (token === '"') {
      const start = index - 1;
      let closed = false;
      while (index < text.length) {
        const ch = text[index++];
        if (ch === "\\") index++; // Skip the escaped code unit (which may be a quote).
        else if (ch === '"') { closed = true; break; }
      }
      if (!closed) throw new Error("fleet: invalid JSON");
      const end = index;
      // Only JSON whitespace is valid outside a string. Advance the same
      // cursor, so even a long gap before a colon is visited just once.
      while (text[index] === " " || text[index] === "\t" ||
             text[index] === "\r" || text[index] === "\n") index++;
      if (text[index] !== ":") continue;
      const keys = stack.at(-1);
      if (!keys) throw new Error("fleet: invalid JSON");
      const key = JSON.parse(text.slice(start, end)) as string;
      if (keys.has(key)) throw new Error("fleet: duplicate JSON object field");
      keys.add(key);
    }
  }
}
export function parseFleetJson(text: string): FleetRegistries {
  if (typeof text !== "string") throw new Error("fleet: expected JSON text");
  if (Buffer.byteLength(text, "utf8") > MAX_CONFIG_BYTES) throw new Error("fleet: JSON exceeds 1 MiB");
  // JS strings can contain lone UTF-16 surrogates that Buffer silently replaces.
  for (const ch of text) {
    const cp = ch.charCodeAt(0);
    if (ch.length === 1 && cp >= 0xd800 && cp <= 0xdfff) throw new Error("fleet: invalid UTF-8");
  }
  let value: unknown;
  try { value = JSON.parse(text); }
  catch { throw new Error("fleet: invalid JSON"); }
  rejectDuplicateKeys(text);
  return parseFleet(value);
}
function readFleetBytes(path: string): Buffer {
  const file = openSync(path, "r");
  const buffer = Buffer.alloc(MAX_CONFIG_BYTES + 1);
  let length = 0;
  try {
    while (length < buffer.length) {
      const read = readSync(file, buffer, length, buffer.length - length, null);
      if (read === 0) break;
      length += read;
    }
  } finally { closeSync(file); }
  if (length > MAX_CONFIG_BYTES) throw new Error("fleet: JSON exceeds 1 MiB");
  return buffer.subarray(0, length);
}
function parseFleetBytes(bytes: Buffer): FleetRegistries {
  let text: string;
  try { text = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(bytes); }
  catch { throw new Error("fleet: invalid UTF-8"); }
  return parseFleetJson(text);
}

export function loadFleet(path: string): FleetRegistries {
  return parseFleetBytes(readFleetBytes(path));
}
/** Hash the exact bounded bytes passed to the validated loader, not a second
 * read, path name, canonicalized JSON, or a claim about actual provider rates. */
export function loadFleetWithDigest(path: string): FleetRegistries & {digest: string} {
  const bytes = readFleetBytes(path);
  const fleet = parseFleetBytes(bytes);
  return {...fleet, digest: createHash("sha256").update(bytes).digest("hex")};
}
