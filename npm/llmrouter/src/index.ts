/**
 * llmrouter — cache-aware LLM routing for Node.js (decision engine).
 *
 * Picks the (model, backend) pair, keeps sessions sticky so the prompt cache
 * survives, and chooses prompt-cache TTL per breakpoint. Zero dependencies.
 */
export * from "./types.js";
export * from "./hash.js";
export { identityConfig, canonicalEncode, canonicalDigest, type IdentityConfig } from "./canonical_identity.js";
export * from "./pricing.js";
export { loadFleet, loadFleetWithDigest, parseFleet, parseFleetJson } from "./fleet_config.js";
export * from "./economics.js";
export * from "./affinity.js";
export * from "./backends.js";
export * from "./signals.js";
export * from "./policy.js";
export type { LatencyContext, PairLatencyRow, PairLatencySnapshot } from "./latency_snapshot.js";
export * from "./learning.js";
export * from "./store.js";
export * from "./trace.js";
export {
  metricsText,
  renderLiveHtml,
} from "./traceview.js";
export {
  buildEngine, createDecideServer, serveMain,
  saveSnapshotFile, loadSnapshotFile,
} from "./serve.js";
export { runCli, evaluateCases, baselineFailures, loadCases } from "./cli.js";

export { VERSION } from "./version.js";

// Opt-in gateway outcome protocol; the HTTP endpoint is not enabled.
export * from "./outcomes.js";

// Guarded final-served affinity learning (opt-in, not HTTP).
export * from "./final_affinity.js";

// Authoritative session bootstrap/learning coordinator (trusted SDK only).
export * from "./affinity_outcomes.js";
