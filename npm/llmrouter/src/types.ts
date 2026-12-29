/**
 * Core types — the vocabulary of the router.
 *
 * This is the TypeScript port of the Python decision layer
 * (`llmrouter/src/llmrouter`). Formulas, thresholds and defaults are kept
 * identical on purpose: the two packages must make the SAME decision for the
 * SAME request and price cards. Legacy identity digests differ by runtime;
 * operator-selected canonical-v2 gives matching derived IDs.
 */
import { hash16 } from "./hash.js";
import { CANONICAL_V2, DEFAULT_IDENTITY, identityConfig, canonicalDigest, canonicalEncode, type IdentityConfig } from "./canonical_identity.js";

/** Explicit caller-validation failures. Only publicMessage is deliberately
 * safe for an HTTP client; Error.message remains useful for SDK callers. */
export class RequestValidationError extends Error {
  constructor(public readonly publicMessage: string, detail = publicMessage) {
    super(detail);
  }
}

// --------------------------------------------------------------------------- //
// Enums
// --------------------------------------------------------------------------- //
export enum WorkloadClass {
  Agent = "agent",
  Chat = "chat",
  Rag = "rag",
  Batch = "batch",
  Code = "code",
  Vision = "vision",
  Unknown = "unknown",
}

export enum WorkloadSource {
  ExplicitTag = "explicit_tag",
  AgentProfile = "agent_profile",
  Fingerprint = "fingerprint",
  Structural = "structural",
  Classifier = "classifier",
  Default = "default",
}

export enum DeploymentClass {
  Api = "api",
  SelfHosted = "self_hosted",
  Serverless = "serverless",
  Edge = "edge",
}

export enum SegmentKind {
  Tools = "tools",
  System = "system",
  Retrieved = "retrieved",
  History = "history",
  User = "user",
}

// --------------------------------------------------------------------------- //
// Messages
// --------------------------------------------------------------------------- //
export interface ContentBlock {
  type: string;
  text?: string;
  content?: string;
  [key: string]: unknown;
}

export type Content = string | readonly ContentBlock[];

/** Keep the ordinary legacy text projection of JSON primitives, objects and
 * arrays (not the token estimator or canonical identity encoding). A JSON
 * record may contain a field named toString/valueOf; coercing the record
 * through String can throw even though the result is valid JSON.
 *
 * A wire body is at most 10 MiB: each array slot has a distinct JSON input
 * byte, and a conservative 8x UTF-16 expansion covers text conversion,
 * including compact numeric lexemes and the literal "[object Object]".
 * Bound direct structured SDK projections too, before visiting enormous
 * sparse arrays or repeatedly expanding shared subarrays. These limits
 * apply per Message.text projection, not to the raw canonical encoder.
 */
const MAX_PROJECTION_SLOTS = 10 * 1024 * 1024;
const MAX_PROJECTION_UNITS = 8 * MAX_PROJECTION_SLOTS;
const PROJECTION_CHUNK_PARTS = 4096;

interface TextProjection {
  remainingSlots: number;
  remainingUnits: number;
  parts: string[];
  chunks: string[];
}

function reserveProjectionArray(items: readonly unknown[], projection: TextProjection): number {
  if (!Array.isArray(items)) throw new TypeError("JSON text projection requires an array");
  // Capture once, with no numeric coercion. A direct SDK Proxy can return
  // arbitrary values here, unlike a JSON array's intrinsic integral length.
  const length = items.length;
  if (!Number.isSafeInteger(length) || length < 0 || length > projection.remainingSlots) {
    throw new RangeError("JSON text projection array length exceeds its safe bounds");
  }
  projection.remainingSlots -= length;
  return length;
}

function appendProjection(projection: TextProjection, text: string): void {
  if (text.length > projection.remainingUnits) {
    throw new RangeError("JSON text projection exceeds its output limit");
  }
  projection.remainingUnits -= text.length;
  if (!text.length) return;
  projection.parts.push(text);
  // Avoid collecting millions of tiny parts before finally joining them.
  if (projection.parts.length >= PROJECTION_CHUNK_PARTS) {
    projection.chunks.push(projection.parts.join(""));
    projection.parts = [];
  }
}

function projectScalar(item: unknown): string {
  if (item == null) return "";
  if (typeof item === "object") return "[object Object]";
  // Functions are not JSON; an SDK caller's ordinary function repr does
  // not require calling its own conversion methods either.
  if (typeof item === "function") return Function.prototype.toString.call(item);
  return String(item);
}

function projectJsonText(value: unknown, projection: TextProjection): void {
  if (!Array.isArray(value)) {
    appendProjection(projection, typeof value === "string" ? value : projectScalar(value));
    return;
  }

  // The same comma/null-slot semantics as ordinary Array#toString, without
  // converting record elements via user-controlled methods. A worklist
  // handles deep direct SDK arrays without recursion.
  const active = new Set<unknown[]>([value]);
  const pending = [{ items: value as unknown[], index: 0, length: reserveProjectionArray(value, projection) }];
  while (pending.length) {
    const frame = pending[pending.length - 1];
    if (frame.index === frame.length) {
      active.delete(frame.items);
      pending.pop();
      continue;
    }
    if (frame.index > 0) appendProjection(projection, ",");
    const item = frame.items[frame.index++];
    if (Array.isArray(item)) {
      // Ordinary JS array conversion treats self-recursive entries as empty.
      if (!active.has(item)) {
        const length = reserveProjectionArray(item, projection);
        active.add(item);
        pending.push({ items: item, index: 0, length });
      }
    } else if (item != null) {
      appendProjection(projection, projectScalar(item));
    }
  }
}

export class Message {
  constructor(public role: string, public content: Content = "") {}

  /** Text of the message: string content, or the text/tool_result blocks. */
  get text(): string {
    if (typeof this.content === "string") return this.content;
    const projection: TextProjection = {
      remainingSlots: MAX_PROJECTION_SLOTS, remainingUnits: MAX_PROJECTION_UNITS,
      parts: [], chunks: [],
    };
    const length = reserveProjectionArray(this.content, projection);
    for (let i = 0; i < length; i++) {
      if (i > 0) appendProjection(projection, "\n");
      const block = this.content[i];
      if (block.type === "text") projectJsonText(block.text, projection);
      else if (block.type === "tool_result") projectJsonText(block.content, projection);
      else projectJsonText(block, projection);
    }
    if (!projection.chunks.length) return projection.parts.join("");
    projection.chunks.push(projection.parts.join(""));
    return projection.chunks.join("");
  }

  hasBlockType(blockType: string): boolean {
    if (typeof this.content === "string") return false;
    return this.content.some((b) => b.type === blockType);
  }
}

// --------------------------------------------------------------------------- //
// Request
// --------------------------------------------------------------------------- //
export interface AllowedPair {
  readonly modelId: string;
  readonly backendId: string;
}

export interface Constraints {
  maxCostUsd?: number | null;
  maxLatencyMs?: number | null;
  budgetRemainingUsd?: number | null;
  residencyTags?: ReadonlySet<string>;
  requireTools?: boolean;
  /** Hard restriction on the candidate pool (the complement of
   * AgentProfile.allowedModels, for caller-supplied restrictions). */
  allowedModels?: ReadonlySet<string> | readonly string[] | null;
  /** Omitted = legacy behavior; an explicitly empty array allows no route. */
  allowedPairs?: readonly AllowedPair[];
}

export const DEFAULT_CONSTRAINTS: Constraints = {};

export interface ToolSchema {
  name?: string;
  [key: string]: unknown;
}

export class RoutingRequest {
  readonly constraints: Constraints;
  readonly tags: ReadonlySet<string>;
  readonly identity: IdentityConfig;

  constructor(
    public readonly messages: readonly Message[],
    public readonly workload: WorkloadClass | null = null,
    public readonly sessionId: string | null = null,
    public readonly agentProfile: string | null = null,
    public readonly tools: readonly ToolSchema[] = [],
    public readonly retrieved: readonly string[] = [],
    tags: ReadonlySet<string> | Iterable<string> = new Set<string>(),
    constraints: Constraints = DEFAULT_CONSTRAINTS,
    public readonly expectedTurns: number | null = null,
    public readonly expectedGapS: number | null = null,
    public readonly expectedGenerationS: number | null = null,
    public readonly clientId: string | null = null,
    identity: IdentityConfig = DEFAULT_IDENTITY,
  ) {
    this.tags =
      tags instanceof Set ? tags : new Set<string>(tags as Iterable<string>);
    this.constraints = constraints;
    validateAllowedPairShape(this.constraints.allowedPairs);
    this.identity = identityConfig(identity.scheme, identity.namespace);
    if (this.identity.scheme === CANONICAL_V2) {
      if ([this.clientId, this.agentProfile, this.sessionId].some(v => v !== null && typeof v !== "string")) {
        throw new Error("canonical identity IDs must be strings");
      }
      if (this.messages.some(m => typeof m.role !== "string" ||
          (typeof m.content !== "string" && !Array.isArray(m.content)))) {
        throw new Error("canonical identity messages require JSON content");
      }
      for (const m of this.messages) if (Array.isArray(m.content)) {
        if (m.content.some(block => typeof block !== "string" &&
            (typeof block !== "object" || block === null || Array.isArray(block)))) {
          throw new Error("canonical identity content blocks require JSON objects or strings");
        }
      }
      if (this.tools.some(tool => typeof tool !== "object" || tool === null || Array.isArray(tool))) {
        throw new Error("canonical identity tools require JSON objects");
      }
      canonicalEncode([this.sessionId, this.clientId, this.agentProfile,
        this.messages.map(m => [m.role,m.content]), this.tools]);
      // Validate digest frames and their extra nesting before mutation.
      this.stickyKey(); this.promptFingerprint(); this.invalidatorsFingerprint();
    }
  }

  private canonicalApplication(): unknown[] {
    return [this.identity.namespace, this.agentProfile,
      this.messages.filter(m => m.role === "system" || m.role === "developer").map(m => [m.role,m.content]),
      this.tools];
  }

  /** Number of prior user turns. 1 == first turn of a conversation. */
  get turnIndex(): number {
    return this.messages.filter((m) => m.role === "user").length;
  }

  get isFirstTurn(): boolean {
    return this.turnIndex <= 1;
  }

  firstUserText(): string {
    for (const m of this.messages) {
      if (m.role === "user") return m.text;
    }
    return "";
  }

  systemText(): string {
    return this.messages
      .filter((m) => m.role === "system")
      .map((m) => m.text)
      .join("\n");
  }

  hasToolResults(): boolean {
    return this.messages.some(
      (m) => (m.role === "tool" || m.role === "user") && m.hasBlockType("tool_result"),
    );
  }

  hasImages(): boolean {
    return this.messages.some(
      (m) => m.hasBlockType("image") || m.hasBlockType("image_url"),
    );
  }

  /** Hash of the stable part of the prompt: system text + tool schemas. */
  promptFingerprint(): string {
    if (this.identity.scheme === CANONICAL_V2) return "pf2:" + canonicalDigest("prompt", this.canonicalApplication());
    return hash16(`${this.systemText()}\x00${stableJson(this.tools)}`);
  }

  /**
   * Hash of the request fields that are part of a provider cache key but
   * OUTSIDE the prefix text: tool schemas and image presence (Rule F).
   */
  invalidatorsFingerprint(): string {
    if (this.identity.scheme === CANONICAL_V2) return "iv2:" + canonicalDigest("invalidators", [this.canonicalApplication(), this.hasImages()]);
    return hash16(`${stableJson(this.tools)}\x00${this.hasImages() ? 1 : 0}`);
  }

  /** Session key WITHOUT requiring the caller to send a session id. */
  stickyKey(): string {
    if (this.sessionId) return `sid:${this.sessionId}`;
    if (this.identity.scheme === CANONICAL_V2) {
      const app = this.canonicalApplication();
      const firstContent = this.messages.find(m => m.role === "user")?.content ?? "";
      return firstContent.length > 0
        ? "ctx2:" + canonicalDigest("context", [app, this.clientId, firstContent])
        : "fp2:" + canonicalDigest("fallback", [app, this.clientId]);
    }
    const first = this.firstUserText();
    if (first) return `ctx:${hash16(first)}`;
    return `fp:${this.promptFingerprint()}:${this.clientId ?? "anon"}`;
  }

  allowsPair(modelId: string, backendId: string): boolean {
    const pairs = this.constraints.allowedPairs;
    return pairs === undefined
      || pairs.some((p) => p.modelId === modelId && p.backendId === backendId);
  }

  /** Wire form for the HTTP decide endpoint — snake_case, mirrors Python
   *  RoutingRequest.from_payload exactly. */
  static fromPayload(obj: Record<string, any>, identity: IdentityConfig = DEFAULT_IDENTITY): RoutingRequest {
    const rawMessages = obj.messages;
    if (!Array.isArray(rawMessages) || rawMessages.length === 0) {
      throw new RequestValidationError("payload needs a non-empty 'messages' array");
    }
    if (identity.scheme === CANONICAL_V2 && rawMessages.some((m: any) =>
        typeof m !== "object" || m === null || Array.isArray(m)
        || ("role" in m && typeof m.role !== "string")
        || ("content" in m && typeof m.content !== "string" && !Array.isArray(m.content)))) {
      throw new RequestValidationError("canonical identity messages require JSON roles and content");
    }
    const messages = rawMessages.map(
      (m: any) => new Message(String(m.role ?? "user"), m.content ?? ""),
    );
    const workload = workloadFromName(obj.workload);
    const c = obj.constraints ?? {};
    const constraints: Constraints = {
      maxCostUsd: c.max_cost_usd ?? null,
      maxLatencyMs: c.max_latency_ms ?? null,
      budgetRemainingUsd: c.budget_remaining_usd ?? null,
      residencyTags: new Set<string>((c.residency_tags ?? []).map(String)),
      requireTools: !!c.require_tools,
      allowedModels: new Set<string>((c.allowed_models ?? []).map(String)),
      ...("allowed_pairs" in c
        ? { allowedPairs: allowedPairsFromPayload(c.allowed_pairs) } : {}),
    };
    return new RoutingRequest(
      messages,
      workload,
      obj.session_id ?? null,
      obj.agent_profile ?? null,
      (obj.tools ?? []).map((t: any) => t as ToolSchema),
      (obj.retrieved ?? []).map(String),
      new Set<string>((obj.tags ?? []).map(String)),
      constraints,
      obj.expected_turns ?? null,
      obj.expected_gap_s ?? null,
      obj.expected_generation_s ?? null,
      obj.client_id ?? null,
      identity,
    );
  }
}

function validPairId(value: unknown): value is string {
  return typeof value === "string" && [...value].length > 0 && [...value].length <= 256
    && !/[\x00-\x1f\x7f]/.test(value)
    && ![...value].some((ch) => ch.codePointAt(0)! >= 0xd800 && ch.codePointAt(0)! <= 0xdfff);
}

export function validateAllowedPairShape(value: unknown): asserts value is readonly AllowedPair[] | undefined {
  if (value === undefined) return;
  if (!Array.isArray(value)) throw new RequestValidationError("constraints.allowed_pairs must be an array");
  for (const pair of value) {
    if (!pair || typeof pair !== "object" || Array.isArray(pair)
      || !validPairId(pair.modelId) || !validPairId(pair.backendId)) {
      throw new RequestValidationError("allowed_pairs must contain non-empty model/backend IDs");
    }
  }
}

function allowedPairsFromPayload(raw: unknown): readonly AllowedPair[] {
  if (!Array.isArray(raw)) throw new RequestValidationError("constraints.allowed_pairs must be an array");
  const pairs = raw.map((item) => {
    if (!item || typeof item !== "object" || Array.isArray(item)
      || Object.keys(item).length !== 2 || !("model_id" in item) || !("backend_id" in item)) {
      throw new RequestValidationError("allowed_pairs items must contain model_id and backend_id");
    }
    return { modelId: item.model_id, backendId: item.backend_id };
  });
  validateAllowedPairShape(pairs);
  return pairs;
}

function workloadFromName(value: unknown): WorkloadClass | null {
  if (typeof value !== "string" || value.length === 0) return null;
  const hit = (Object.values(WorkloadClass) as string[]).includes(value)
    ? (value as WorkloadClass)
    : null;
  if (value.length > 0 && hit === null) {
    throw new RequestValidationError("unknown workload", `unknown workload ${JSON.stringify(value)}`);
  }
  return hit;
}

function stableJson(value: unknown): string {
  return JSON.stringify(value, (_k, v) => {
    if (v && typeof v === "object" && !Array.isArray(v)) {
      return Object.fromEntries(
        Object.entries(v as Record<string, unknown>).sort(([a], [b]) =>
          a < b ? -1 : a > b ? 1 : 0,
        ),
      );
    }
    return v;
  });
}

// hash16 comes from hash.js (pure SHA-256, runtime-agnostic).

// --------------------------------------------------------------------------- //
// Decisions
// --------------------------------------------------------------------------- //
export interface Candidate {
  modelId: string;
  backendId: string;
  score: number;
  quality: number;
  costUsd: number;
  latencyMs: number;
  affinity: number;
  switchCostUsd: number;
  reasons: readonly string[];
}

export interface WorkloadSignal {
  workload: WorkloadClass;
  source: WorkloadSource;
  confidence: number;
  reason: string;
}

export class Decision {
  constructor(
    public modelId: string,
    public backendId: string,
    public workload: WorkloadClass,
    public workloadSource: WorkloadSource,
    public workloadConfidence: number,
    public stickyKey: string,
    public sessionKey: string,
    public isFirstTurn: boolean,
    public reusedSession: boolean,
    public switched: boolean,
    public stranded: boolean,
    public ttlBySegment: ReadonlyMap<SegmentKind, string>,
    public candidates: readonly Candidate[],
    public reasons: readonly string[],
    // Local provenance only. toPayload deliberately omits this config.
    public readonly identity: IdentityConfig = DEFAULT_IDENTITY,
  ) {}

  /** The full auditable decision — every decision reports why. */
  explain(): string {
    const head =
      `model=${this.modelId} backend=${this.backendId} ` +
      `workload=${this.workload}(src=${this.workloadSource}, ` +
      `conf=${this.workloadConfidence.toFixed(2)}) ` +
      `sticky=${this.reusedSession} switched=${this.switched} ` +
      `stranded=${this.stranded}`;
    const ttl =
      [...this.ttlBySegment.entries()].map(([k, v]) => `${k}=${v}`).join(", ") ||
      "n/a";
    const lines = [head, `  ttl: ${ttl}`];
    for (const c of this.candidates.slice(0, 5)) {
      lines.push(
        `  ${c.modelId}@${c.backendId} score=${c.score >= 0 ? "+" : ""}${c.score.toFixed(4)} ` +
          `q=${c.quality.toFixed(3)} cost=$${c.costUsd.toFixed(5)} ` +
          `lat=${c.latencyMs.toFixed(0)}ms aff=${c.affinity.toFixed(2)} ` +
          `switch=$${c.switchCostUsd.toFixed(5)}`,
      );
    }
    for (const r of this.reasons) lines.push(`  · ${r}`);
    return lines.join("\n");
  }

  /** Wire form for the HTTP decide endpoint — mirrors Python
   *  Decision.to_payload (snake_case, same candidate fields). */
  toPayload(): Record<string, unknown> {
    return {
      model_id: this.modelId,
      backend_id: this.backendId,
      workload: this.workload,
      workload_source: this.workloadSource,
      workload_confidence: this.workloadConfidence,
      sticky_key: this.stickyKey,
      session_key: this.sessionKey,
      is_first_turn: this.isFirstTurn,
      reused_session: this.reusedSession,
      switched: this.switched,
      stranded: this.stranded,
      ttl_by_segment: Object.fromEntries(this.ttlBySegment),
      candidates: this.candidates.map((c) => ({
        model_id: c.modelId, backend_id: c.backendId,
        score: c.score, quality: c.quality,
        cost_usd: c.costUsd, latency_ms: c.latencyMs,
        affinity: c.affinity, switch_cost_usd: c.switchCostUsd,
        reasons: [...c.reasons],
      })),
      reasons: [...this.reasons],
    };
  }
}
