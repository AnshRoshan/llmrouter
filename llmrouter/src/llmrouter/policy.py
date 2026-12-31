"""The decision layer: pure, no I/O, deterministic.

    score(model, backend) = w_q · quality(workload, features)
                          − w_c · cost(model, backend, cache_hit=affinity)
                          − w_l · latency(backend, queue_depth, cold_start_risk)
                          − w_s · switch_cost          ← the term nobody has
                          + w_a · affinity_bonus       ← sticky-session reward
    subject to: residency ∧ budget ∧ context_window ∧ tool_support

Scoring is per (model, backend) PAIR, not per model. That is what makes the
workload axis and the deployment axis composable instead of sequential.

Nothing in here touches the network, the clock (except where injected), or
global state, so a decision is reproducible from its inputs.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from dataclasses import dataclass, field, replace
from typing import Any, Iterator, Mapping, Sequence

from . import economics
from .affinity import SessionPolicy, affinity_prior, pick_backend, rendezvous_pick
from .backends import BackendRegistry, BackendSpec
from .canonical_identity import CANONICAL_V2, DEFAULT_IDENTITY, IdentityConfig
from .learning import QualityModel, extract_features
from .latency_snapshot import LatencyContext, PairLatencySnapshot, resolve_pair_latencies
from .pricing import PriceCard, PriceRegistry
from .signals import GAP_PRIOR, TURNS_PRIOR, WorkloadResolver

if False:  # pragma: no cover
    from .delegation import PairRegistry  # typing only; avoids an import cycle
from .types import (
    Candidate,
    Decision,
    Message,
    RoutingRequest,
    SegmentKind,
    WorkloadClass,
    WorkloadSource,
)

DEFAULT_EST_PREFIX_TOKENS = 4000


def _tool_chars(tool: Mapping[str, Any]) -> int:
    """Count compact JSON text; non-ASCII text counts code points."""
    return len(json.dumps(tool, separators=(",", ":"), ensure_ascii=False))


_TEXT_BLOCK_TYPES = frozenset(("text", "input_text", "output_text"))
_TOOL_CALL_TYPES = frozenset(("tool_use", "tool_call", "function_call", "function"))
_TOOL_RESULT_TYPES = frozenset(("tool_result", "tool_output", "function_call_output"))
_NON_TEXT_BLOCK_TYPES = frozenset((
    "image", "image_url", "input_image", "audio", "input_audio", "audio_url",
    "video", "input_video", "document", "file", "input_file", "binary",
))
_KNOWN_BLOCK_TYPES = (_TEXT_BLOCK_TYPES | _TOOL_CALL_TYPES
                      | _TOOL_RESULT_TYPES | _NON_TEXT_BLOCK_TYPES)
_CONTROL_ROLES = frozenset(("system", "developer"))
_INPUT_ROLES = frozenset(("user", "tool", "function"))


def _compact_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def _is_content_array(values: Sequence[Any]) -> bool:
    """Distinguish a typed tool-result block array from literal JSON output."""
    pending = list(values)
    while pending:
        value = pending.pop()
        if isinstance(value, Mapping):
            kind = value.get("type")
            if isinstance(kind, str) and kind in _KNOWN_BLOCK_TYPES:
                return True
        if isinstance(value, (list, tuple)):
            pending.extend(value)
    return False


# Match the existing HTTP/request projection bound in scale. Do not let a
# direct legacy SDK graph turn the capability check into an unbounded walk.
_MAX_NESTED_RESULT_SLOTS = 10 * 1024 * 1024


def _nested_result_has_images(req: RoutingRequest) -> bool:
    """Eligibility only: known image blocks inside typed result-content arrays.

    Do not reinterpret arbitrary JSON results, call arguments, or unknown
    modality aliases, and do not change the public identity/feature predicate.
    """
    if all(isinstance(message.content, str) for message in req.messages):
        return False
    remaining = _MAX_NESTED_RESULT_SLOTS
    active: set[int] = set()
    stack: list[tuple[int, Iterator[Any]]] = []
    needs_vision = False

    def same_slot(left: Any, right: Any) -> bool:
        if left is right:
            return True
        # Exact built-in scalar equality only; never invoke custom __eq__.
        kind = type(left)
        return (kind is type(right) and
                (kind is str or kind is bool or kind is int or kind is float or kind is bytes)
                and left == right)

    def bounded_values(values: Sequence[Any]) -> Iterator[Any]:
        nonlocal remaining
        length = len(values)
        if length > remaining:
            raise ValueError("nested result capability scan exceeds bounds")
        remaining -= length
        if type(values) is list or type(values) is tuple:
            count = 0
            for value in values:
                if count >= length:
                    raise ValueError("nested result capability scan inconsistent length")
                count += 1
                yield value
            if count != length or len(values) != length:
                raise ValueError("nested result capability scan inconsistent length")
            return

        # Non-exact direct SDK sequences must agree under forward, indexed
        # and reverse traversal: existing feature/estimator paths use each.
        items, reverse = iter(values), reversed(values)
        for i in range(length):
            try:
                value = next(items)
                back = next(reverse)
                indexed, indexed_back = values[i], values[length - 1 - i]
            except (IndexError, StopIteration):
                raise ValueError("nested result capability scan inconsistent length") from None
            if not same_slot(value, indexed) or not same_slot(back, indexed_back):
                raise ValueError("nested result capability scan inconsistent iteration")
            yield value
        for iterator in (items, reverse):
            try:
                next(iterator)
            except StopIteration:
                continue
            raise ValueError("nested result capability scan inconsistent length")
        if len(values) != length:
            raise ValueError("nested result capability scan inconsistent length")

    def enter(value: Any) -> None:
        if not isinstance(value, (list, tuple)):
            return
        key = id(value)
        if key in active:
            raise ValueError("cyclic nested result capability input")
        # Only the active path denotes a cycle. Count each occurrence of a
        # shared array, as the existing text estimator expands every visit.
        active.add(key)
        stack.append((key, bounded_values(value)))

    def result_content(block: Mapping[str, Any]) -> Any:
        return block.get("content", block.get("output"))

    for message in req.messages:
        if isinstance(message.content, str):
            continue
        for block in bounded_values(message.content):
            if type(block) is not dict and not isinstance(block, Mapping):
                continue
            kind = block.get("type")
            if not isinstance(kind, str) or kind not in _TOOL_RESULT_TYPES:
                continue
            enter(result_content(block))
            while stack:
                key, values = stack[-1]
                try:
                    value = next(values)
                except StopIteration:
                    stack.pop()
                    active.remove(key)
                    continue
                if isinstance(value, (list, tuple)):
                    enter(value)
                    continue
                if type(value) is not dict and not isinstance(value, Mapping):
                    continue
                kind = value.get("type")
                if isinstance(kind, str):
                    if kind in ("image", "image_url"):
                        needs_vision = True
                    elif kind in _TOOL_RESULT_TYPES:
                        enter(result_content(value))
    # Do not stop at the first image: the later estimator still visits the
    # rest of this recognized structure, including later sibling arrays.
    return needs_vision


def _estimate_text(message: Message) -> str:
    """Text-only char/token heuristic, not a modality tokenizer.

    Count known textual tool-call names/arguments and known text in nested
    typed tool-result blocks. Skip multimodal/unknown content block encodings.
    Plain structured tool results and call arguments are approximated as
    compact JSON text, not as upstream provider usage. The gateway's actual
    reported usage remains authoritative.
    """
    content = message.content
    if isinstance(content, str):
        return content
    parts: list[str] = []
    # Use a worklist for nested typed result blocks rather than recursively
    # walking arbitrarily deep provider-shaped content.
    pending = [(block, "block") for block in reversed(content)]
    while pending:
        value, mode = pending.pop()
        if value is None:
            continue
        if isinstance(value, str):
            if value:
                parts.append(value)
            continue
        if isinstance(value, (list, tuple)):
            if mode == "result_block" or _is_content_array(value):
                pending.extend((item, "result_block") for item in reversed(value))
            else:
                parts.append(_compact_text(value))
            continue
        if not isinstance(value, Mapping):
            parts.append(_compact_text(value))
            continue
        kind = value.get("type")
        # Unknown block types and native modality representations are not
        # evidence of billable text. A plain tool-result object, however,
        # represents textual structured data when not a typed content block.
        if isinstance(kind, str) and kind in _TEXT_BLOCK_TYPES:
            text = value.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
        elif isinstance(kind, str) and kind in _TOOL_CALL_TYPES:
            function = value.get("function")
            function = function if isinstance(function, Mapping) else {}
            name = value.get("name") or function.get("name")
            if isinstance(name, str) and name:
                parts.append(name)
            # Provider-shaped calls use input (Anthropic) or arguments
            # (OpenAI); the latter can already be a JSON string.
            args = value.get("input", value.get("arguments", function.get("arguments")))
            if args is not None:
                text = _compact_text(args)
                if text:
                    parts.append(text)
        elif isinstance(kind, str) and kind in _TOOL_RESULT_TYPES:
            pending.append((value.get("content", value.get("output")), "result"))
        elif isinstance(kind, str) and kind in _NON_TEXT_BLOCK_TYPES:
            continue
        elif mode == "result" or (mode == "result_block" and kind is None):
            parts.append(_compact_text(value))
    return "\n".join(parts)


def _prefix_boundary(messages: Sequence[Message]) -> int:
    """Conservative contiguous prefix before the newest input group.

    Leading system/developer instructions may be stable. Controls appended
    with/after the latest user or tool input are not assumed reusable merely
    because they have a system role.
    """
    leading = 0
    while leading < len(messages) and messages[leading].role in _CONTROL_ROLES:
        leading += 1
    for i in range(len(messages) - 1, leading - 1, -1):
        role = messages[i].role
        if role in _CONTROL_ROLES:
            continue
        boundary = i
        if role in _INPUT_ROLES:
            while (boundary > leading
                   and (messages[boundary - 1].role in _INPUT_ROLES
                        or messages[boundary - 1].role in _CONTROL_ROLES)):
                boundary -= 1
        return boundary
    return leading


@dataclass(frozen=True)
class Weights:
    """Scoring weights. Exposed so you can tune cost-vs-quality without a fork."""

    quality: float = 1.0
    cost: float = 1.0
    latency: float = 0.0002
    switch_cost: float = 1.0
    affinity: float = 0.10

    #: Hard floor: never route below this estimated quality for the workload.
    min_quality: float = 0.0
    #: Soft preference: accept up to this much extra cost for a quality gain.
    quality_cost_tradeoff: float = 1.0


@dataclass(frozen=True)
class RouterConfig:
    weights: Weights = field(default_factory=Weights)
    #: Gate cache-affinity logic below this prefix length — routing overhead can
    #: exceed the savings on short prefixes.
    min_prefix_tokens_for_affinity: int = 500
    est_tokens_per_char: float = 0.25
    default_prefix_tokens: int = DEFAULT_EST_PREFIX_TOKENS
    enable_step_escalation: bool = True
    #: Keepalive pinger is opt-in: it needs a background timer per live session.
    enable_keepalive: bool = False
    #: Reserved output tokens when checking a candidate's context window before
    #: calling (the pre-call check). A prefix that fills the window leaves no
    #: room for the response; better to filter the candidate than to have the
    #: provider reject the call mid-session.
    context_headroom_tokens: int = 4096


@dataclass(frozen=True)
class ScoredCandidate:
    candidate: Candidate
    card: PriceCard
    backend: BackendSpec
    # Preserve the original public three-argument constructor. Internal
    # scoring passes the effective factor explicitly for a pair tariff.
    cost_factor: float | None = None

    def __post_init__(self) -> None:
        if self.cost_factor is None:
            object.__setattr__(self, "cost_factor", self.backend.cost_factor)


class PolicyEngine:
    """Turns a request into a Decision."""

    def __init__(
        self,
        prices: PriceRegistry,
        backends: BackendRegistry,
        resolver: WorkloadResolver,
        config: RouterConfig | None = None,
        pairs: Any = None,
        lead_model: str | None = None,
        quality_model: QualityModel | None = None,
        identity: IdentityConfig = DEFAULT_IDENTITY,
    ) -> None:
        self.prices = prices
        self.identity = identity
        self.backends = backends
        self.resolver = resolver
        self.config = config if config is not None else RouterConfig()
        #: Cost belongs to the (lead, sidekick) PAIR, not the model. When a lead
        #: is known, a measured pair profile scales the sidekick's cost.
        self.pairs = pairs
        self.lead_model = lead_model
        #: Offline-trained quality heads (llmrouter.learning). When present, the
        #: quality term is prior + shrunk learned delta instead of a guess.
        self.quality_model = quality_model

    # ------------------------------------------------------------------ #
    # quality: prior, or prior + learned delta
    # ------------------------------------------------------------------ #
    def _quality(self, card: PriceCard, workload: WorkloadClass,
                 features: tuple[float, ...] | None) -> float:
        if self.quality_model is None or features is None:
            return card.quality(workload.value)
        return self.quality_model.quality(card, workload, features)

    def _pair_multiplier(self, card: PriceCard) -> float:
        """Measured pair rework, if we have a profile for (lead, this model)."""
        if self.pairs is None or self.lead_model is None:
            return 1.0
        if card.model_id == self.lead_model:
            return 1.0
        profile = self.pairs.profiles.get((self.lead_model, card.model_id))
        if profile is None:
            return 1.0
        return profile.effective_sidekick_multiplier()

    # ------------------------------------------------------------------ #
    # feature estimation
    # ------------------------------------------------------------------ #
    def estimate_prefix_tokens(self, req: RoutingRequest) -> int:
        """Estimate the eligible reusable text prefix, not the newest input.

        External tool schemas/retrieval metadata retain the existing
        modeled-prefix assumption. Ordered messages are counted only before
        the newest input group; inclusion does not establish an actual cache hit.
        """
        boundary = _prefix_boundary(req.messages)
        chars = sum(len(_estimate_text(m)) for m in req.messages[:boundary])
        for t in req.tools:
            chars += _tool_chars(t)
        for r in req.retrieved:
            chars += len(r)
        est = int(chars * self.config.est_tokens_per_char)
        return est if est > 0 else 0

    def estimate_total_tokens(self, req: RoutingRequest) -> int:
        """Estimate the FULL textual prompt, including current input.

        A pre-call context estimate includes all known textual input, not just
        the reusable prefix. Modality tokens and provider rendering remain
        unknown without actual provider counters/tokenization.
        """
        chars = sum(len(_estimate_text(m)) for m in req.messages)
        chars += sum(_tool_chars(t) for t in req.tools)
        chars += sum(len(r) for r in req.retrieved)
        est = int(chars * self.config.est_tokens_per_char)
        # Never smaller than the prefix estimate: they measure overlapping
        # material and a floor of zero would defeat the window check.
        return max(est, self.estimate_prefix_tokens(req))

    def estimate_turn_cost(self, card: PriceCard, prefix_tokens: int,
                           hit_rate: float, output_tokens: int = 500,
                           at_utc: datetime | None = None, *,
                           total_tokens: int | None = None) -> float:
        """Expected (not billed) cost of the full prompt and output.

        Only the eligible reusable prefix may receive a cache-read discount.
        Fresh input and prefix misses are modeled at ordinary input rates;
        actual cache-write charges need provider usage/TTL evidence. The
        optional full prompt size defaults to prefix size for old direct
        callers. Scaled by the configured task-cost multiplier.
        """
        total = max(0, prefix_tokens if total_tokens is None else total_tokens)
        eligible = min(max(0, prefix_tokens), total)
        cached = (int(eligible * min(1.0, max(0.0, hit_rate)))
                  if card.cache.can_cache(eligible) else 0)
        uncached = total - cached
        sticker = (
            card.cache_read_cost(cached, at_utc)
            + card.input_cost(uncached, at_utc)
            + card.output_cost(output_tokens)
        )
        return sticker * card.task_cost_multiplier

    # ------------------------------------------------------------------ #
    # the decision
    # ------------------------------------------------------------------ #
    def decide(
        self,
        req: RoutingRequest,
        session: SessionPolicy | None = None,
        now: float | None = None,
        at_utc: datetime | None = None,
        *, stateless: bool = False,
    ) -> Decision:
        # Keep the existing stateful/stateless API and classifier behavior.
        return self._decide(req, None if stateless else session, now, at_utc,
                            remember=not stateless, detached=False)

    def decide_detached(
        self, req: RoutingRequest, snapshot: SessionPolicy | None,
        now: float | None = None, at_utc: datetime | None = None,
    ) -> Decision:
        """Trusted authoritative coordinator preview, not a stateful decision.

        Use only the configured canonical-v2 identity and explicit exact-pair
        allowlist. The coordinator's opaque internal session key and recorded
        snapshot must agree. This copies the snapshot before the ordinary
        scoring logic (which mutates its scratch migration flags), skips all
        fingerprint/classifier work, and never creates/claims backend health.
        """
        now = now if now is not None else time.monotonic()
        session = self._prepare_detached(req, snapshot, now)
        return self._decide(req, session, now, at_utc,
                            remember=False, detached=True)

    def decide_detached_with_latency(
        self, req: RoutingRequest, snapshot: SessionPolicy | None,
        context: LatencyContext, signals: PairLatencySnapshot | None = None,
        *, now: float, at_utc: datetime | None = None,
    ) -> Decision:
        """Opt-in trusted SDK preview with complete fresh exact-pair latency.

        The authenticated host independently supplies context, explicit pairs
        and the existing monotonic seconds clock. No snapshot field can grant
        authorization. Absent/incomplete/stale signals use the same ordinary
        detached plan. Neither path records an outcome or enforces an SLO.
        """
        session = self._prepare_detached(req, snapshot, now)
        self.validate_allowed_pairs(req)
        assert req.constraints.allowed_pairs is not None
        latencies = resolve_pair_latencies(context, signals, req.constraints.allowed_pairs, req.sticky_key(), now)
        return self._decide(req, session, now, at_utc, remember=False,
                            detached=True, pair_latencies=latencies)

    def _prepare_detached(self, req: RoutingRequest, snapshot: SessionPolicy | None,
                          now: float) -> SessionPolicy | None:
        if (req.identity != self.identity or self.identity.scheme != CANONICAL_V2
                or type(now) not in (int, float) or not -(1 << 53) + 1 <= now <= (1 << 53) - 1
                or type(req.session_id) is not str
                or re.fullmatch(r"sid:aff2:[0-9a-f]{64}", req.sticky_key()) is None
                or not req.constraints.allowed_pairs):
            raise ValueError("invalid authoritative detached request")
        session = None
        if snapshot is not None:
            if type(snapshot) is not SessionPolicy:
                raise ValueError("invalid authoritative detached session")
            session = replace(snapshot)
            self._validate_detached_session(req, session, now)
        return session

    @staticmethod
    def _validate_detached_session(req: RoutingRequest, s: SessionPolicy, now: float) -> None:
        # Only the private coordinator's new recorded-session shape is
        # supported, never a legacy restored lookup-count baseline.
        finite = lambda v: type(v) in (int, float) and -(1 << 53) + 1 <= v <= (1 << 53) - 1
        safe_count = lambda v: type(v) is int and 0 <= v <= (1 << 53) - 1
        if (s.session_key != req.sticky_key()
                or s.invalidators_hash != req.invalidators_fingerprint()
                or s.turns_seen_semantics != "recorded"
                or not safe_count(s.turns_seen) or s.turns_seen < 1
                or not safe_count(s.prefix_tokens) or not safe_count(s.stranded_count)
                or type(s.workload) is not WorkloadClass or type(s.source) is not WorkloadSource
                or not finite(s.confidence) or not 0 <= s.confidence <= 1
                or type(s.pinned_model) is not str or not s.pinned_model
                or type(s.pinned_backend) is not str or not s.pinned_backend
                or not all(finite(v) for v in (s.pinned_at, s.last_seen, s.expires_at))
                or not s.pinned_at <= s.last_seen <= now < s.expires_at
                or (s.switched_at is not None and
                    (not finite(s.switched_at) or not s.pinned_at <= s.switched_at <= s.last_seen))
                or not finite(s.ewma_hits) or not finite(s.ewma_total)
                or not 0 <= s.ewma_hits <= s.ewma_total <= 1):
            raise ValueError("invalid authoritative detached session")
        if s.ewma_total == 0:
            valid_usage = s.observed_cache_hit_rate is None
        else:
            observed = s.observed_cache_hit_rate
            valid_usage = (finite(observed) and 0 <= observed <= 1
                           and abs(observed - s.ewma_hits / s.ewma_total) <= 1e-12)
        if not valid_usage:
            raise ValueError("invalid authoritative detached session")

    def _decide(
        self, req: RoutingRequest, session: SessionPolicy | None,
        now: float | None, at_utc: datetime | None,
        *, remember: bool, detached: bool,
        pair_latencies: Mapping[tuple[str, str], int] | None = None,
    ) -> Decision:
        if req.identity != self.identity:
            raise ValueError("request identity does not match configured engine")
        self.validate_allowed_pairs(req)
        if req.constraints.allowed_pairs is not None and not req.constraints.allowed_pairs:
            raise RuntimeError("allowed_pairs explicitly empty; no eligible routes")
        _nested_result_has_images(req)
        now = now if now is not None else time.monotonic()
        reasons: list[str] = []
        w = self.config.weights

        # ---- 1. workload class (Path A then Path B) -------------------- #
        signal = (WorkloadResolver.resolve(self.resolver, req, remember=False, allow_classifier=False)
                  if detached else self.resolver.resolve(req) if remember
                  else self.resolver.resolve(req, remember=False))
        # An SDK-supplied resolver/classifier may have changed result content.
        # Check once again before feature extraction/estimation and scoring;
        # the remaining decision assumes stable request fields and callbacks.
        nested_vision_required = _nested_result_has_images(req)
        def available(model_id: str) -> tuple[BackendSpec, ...]:
            return (self.backends.available_for(model_id, now, read_only=True)
                    if detached else self.backends.available_for(model_id, now))
        workload = signal.workload
        reasons.append(f"workload={workload.value} via {signal.source.value}: {signal.reason}")

        allowed = self._allowed_models(req, signal.source)
        if not allowed:
            raise RuntimeError(
                "no models available — check the price registry and agent profile"
            )

        # Learned quality: one feature vector per decision, reused per card.
        features = (extract_features(req, workload,
                                     checkpoint_format=self.quality_model.checkpoint_format)
                    if self.quality_model is not None else None)
        if self.quality_model is not None:
            covered, total = self.quality_model.coverage(sorted(allowed))
            if covered:
                reasons.append(
                    f"learned-quality: {covered}/{total} models have trained "
                    f"heads (shrinkage k={self.quality_model.shrinkage_k:g})"
                )

        # ---- 2. session shape ------------------------------------------ #
        prefix_tokens = self.estimate_prefix_tokens(req)
        total_tokens = self.estimate_total_tokens(req)
        gap_s = (
            req.expected_gap_s
            if req.expected_gap_s is not None
            else GAP_PRIOR.get(workload, 60.0)
        )
        gen_s = req.expected_generation_s or 0.0
        turns = req.expected_turns
        if (turns is None and signal.source == WorkloadSource.AGENT_PROFILE
                and req.agent_profile is not None):
            profile = self.resolver.profiles.get(req.agent_profile)
            hint = getattr(profile, "expected_turns", None)
            if hint is not None:
                # Match Node's nonnegative safe integer domain. Zero is a
                # valid total hint; the inclusive horizon below clamps it.
                if (type(hint) in (int, float)
                        and 0 <= hint <= (1 << 53) - 1 and int(hint) == hint):
                    turns = int(hint)
                    reasons.append(f"expected turns from agent profile: {turns}")
                else:
                    reasons.append("invalid agent profile expected turns; using workload prior")
        if turns is None:
            turns = TURNS_PRIOR.get(workload, 5)
        # Inclusive horizon: recorded turns BEFORE this request. Old snapshots
        # retain their explicitly marked, unchanged lookup-count baseline.
        turns_remaining = max(1, turns - (session.turns_seen if session else 0))

        # ---- 3. affinity ---------------------------------------------- #
        # Gate affinity on prefix length: below ~500 tokens the routing overhead
        # can exceed the savings, and below the provider's cache minimum no cache
        # entry is created at all.
        affinity_enabled = prefix_tokens >= self.config.min_prefix_tokens_for_affinity
        prior = affinity_prior(workload, gap_s) if affinity_enabled else 0.0

        sticky_key = req.sticky_key()
        pinned_model = session.pinned_model if session else None
        pinned_backend = session.pinned_backend if session else None

        # ---- 3b. Rule F: cache-invalidating fields ---------------------- #
        # The provider's cache key covers more than the prefix text: tool
        # schemas, image usage, thinking/effort settings. If those drift within
        # a live session, the cache is gone and EVERY candidate is cold — the
        # warm pair must not be rewarded for a cache that no longer exists.
        inv_fp = req.invalidators_fingerprint()
        rule_f_invalidated = False
        if session is not None:
            if session.invalidators_hash is None:
                session.invalidators_hash = inv_fp
            elif session.invalidators_hash != inv_fp:
                rule_f_invalidated = True
                session.invalidators_hash = inv_fp
                # Observations belonged to the previous known cache identity.
                # Use the ordinary prior until enough new compatible observations.
                session.ewma_hits = session.ewma_total = 0.0
                session.observed_cache_hit_rate = None
                reasons.append(
                    "Rule F: cache-invalidating request fields changed (tool "
                    "schema / image usage) — all candidates scored cold"
                )

        # ---- 4. score every (model, backend) pair ---------------------- #
        scored: list[ScoredCandidate] = []
        over_budget: list[ScoredCandidate] = []
        segments = self.segment_tokens(req, prefix_tokens)
        ttl_plans: dict[str, dict[SegmentKind, str]] = {}
        long_tokens: dict[str, int] = {}
        for card in self.prices.all():
            if card.model_id not in allowed:
                continue
            if nested_vision_required and card.supports_vision is False:
                continue
            if not self._passes_hard_constraints(card, req, workload,
                                                 total_tokens, features):
                continue

            # Reuse this exact recommendation for candidate migration pricing
            # and the final selected decision.
            sem = card.cache
            plan = {kind: ttl for kind, ttl in economics.choose_ttl_by_segment(
                sem, segments, gap_s, gen_s
            ).items() if ttl in sem.ttl_options}
            ttl_plans[card.model_id] = plan
            long_tokens[card.model_id] = min(prefix_tokens, sum(
                segments[kind] for kind, ttl in plan.items() if ttl == "1h"
            ))

            for backend in available(card.model_id):
                if not req.constraints.allows_pair(card.model_id, backend.backend_id):
                    continue
                cache_eligible = affinity_enabled and card.cache.can_cache(prefix_tokens)
                hit_rate = prior if cache_eligible else 0.0
                if (cache_eligible and session is not None and card.model_id == pinned_model
                        and (req.constraints.allowed_pairs is None
                             or backend.backend_id == pinned_backend)):
                    # Learned, not assumed: the provider tells us the real rate.
                    hit_rate = session.hit_rate(prior)
                if rule_f_invalidated:
                    hit_rate = 0.0

                # Base model cards and factors remain unchanged for v1.
                # Complete pair tariffs use absolute rates and factor 1.
                cost_card, cost_factor = (
                    self.prices.pair_price(card.model_id, backend.backend_id, backend.cost_factor)
                    if self.prices.has_pair_tariffs else (card, backend.cost_factor)
                )
                turn_cost = self.estimate_turn_cost(
                    cost_card, prefix_tokens, hit_rate, at_utc=at_utc,
                    total_tokens=total_tokens)
                cost = turn_cost * cost_factor * self._pair_multiplier(card)

                latency = (self._latency(card, backend, read_only=True) if detached
                           else self._latency(card, backend))
                # Health/half-open/saturation gates still apply. A complete
                # host-attested E2E p50 replaces the ENTIRE legacy estimate;
                # do not add queue or cold-start priors again.
                if pair_latencies is not None:
                    observed_latency = pair_latencies.get((card.model_id, backend.backend_id))
                    if observed_latency is None:
                        raise RuntimeError("latency snapshot no longer matches eligible pair")
                    latency = observed_latency

                # Affinity bonus only for the pair we are already warm on.
                is_warm = (
                    cache_eligible and session is not None
                    and card.model_id == pinned_model
                    and backend.backend_id == pinned_backend
                )
                affinity_bonus = 0.0 if rule_f_invalidated else (
                    hit_rate if is_warm else 0.0
                )

                # Switch cost: what it costs to cold-write the prefix elsewhere.
                # Under Rule F invalidation everyone pays a write anyway, so the
                # relative term would double-count.
                switch_cost = 0.0
                if (session is not None and not is_warm and cache_eligible
                        and not rule_f_invalidated):
                    if workload != WorkloadClass.BATCH:
                        switch_cost = economics.prefix_cost(
                            cost_card, prefix_tokens, 1, at_utc=at_utc,
                            write_1h_tokens=long_tokens[card.model_id],
                            cost_factor=cost_factor,
                        )

                quality = self._quality(card, workload, features)

                cap = req.constraints.max_cost_usd
                over_cap = cap is not None and cost > cap

                # Closed-loop budget pacing: a request whose projected session
                # spend exceeds the remaining budget is penalized in proportion
                # to the overshoot. Open-ended pacing without this overshoots.
                budget_penalty = 0.0
                projected = 0.0
                remaining = req.constraints.budget_remaining_usd
                if remaining is not None and not over_cap:
                    projected = cost * max(1, turns_remaining)
                    if projected > remaining:
                        budget_penalty = projected - remaining

                cand_reasons = [f"hit_rate={hit_rate:.2f}", f"warm={is_warm}"]
                if pair_latencies is not None:
                    cand_reasons.append("latency_source=trusted_attempt_p50")
                if cost_card.pair_tariff is not None:
                    cand_reasons.append("price_source=pair_tariff")
                if budget_penalty > 0:
                    cand_reasons.append(
                        f"budget pacing: projected ${projected:.4f} exceeds "
                        f"${remaining:.4f} remaining"
                    )

                score = (
                    w.quality * quality
                    - w.cost * cost * w.quality_cost_tradeoff
                    - w.cost * budget_penalty
                    - w.latency * latency
                    - w.switch_cost * switch_cost
                    + w.affinity * affinity_bonus
                )

                cand = Candidate(
                    model_id=card.model_id,
                    backend_id=backend.backend_id,
                    score=score,
                    quality=quality,
                    cost_usd=cost,
                    latency_ms=latency,
                    affinity=affinity_bonus,
                    switch_cost_usd=switch_cost,
                    reasons=tuple(cand_reasons),
                )
                entry = ScoredCandidate(cand, cost_card, backend, cost_factor)
                if over_cap:
                    over_budget.append(entry)
                else:
                    scored.append(entry)

        budget_fallback = False
        if not scored and over_budget:
            # A cap no candidate can meet is a preference, not an outage: pick
            # the cheapest violator rather than erroring, and say so. (If the
            # list is empty for hard-constraint reasons the error below stands —
            # there is no honest way to serve the request.)
            scored = over_budget
            budget_fallback = True

        if not scored:
            raise RuntimeError(
                f"every candidate was filtered out for workload={workload.value}; "
                "check hard constraints (residency, context window, tool support) "
                "and backend health"
            )

        if budget_fallback:
            # The cost cap is per turn. A warm pin may break an exact price
            # tie, but must never override the least expensive eligible pair.
            scored.sort(key=lambda s: (
                s.candidate.cost_usd,
                (s.candidate.model_id, s.candidate.backend_id) != (pinned_model, pinned_backend),
            ))
        else:
            scored.sort(key=lambda s: s.candidate.score, reverse=True)
        best = scored[0]

        # ---- 5. stickiness / migration -------------------------------- #
        switched = False
        stranded = False
        chosen_model = best.candidate.model_id
        chosen_backend = best.candidate.backend_id

        if budget_fallback:
            reasons.append(
                f"budget cap ${req.constraints.max_cost_usd:.4f} excludes every "
                f"candidate; chose the cheapest ({chosen_model}@{chosen_backend})"
            )
            if session is not None and (chosen_model, chosen_backend) != (pinned_model, pinned_backend):
                # Re-pin on record, as for a forced failover. A backend-only
                # move is not a model migration and need not lock the model.
                switched = True
                if chosen_model != pinned_model:
                    session.switched_at = now
        elif session is not None:
            # Distinguish a COST-DRIVEN migration from a FORCED failover. The
            # no-oscillation lock exists to stop cost-driven ping-pong; it must
            # never block a failover away from a backend that is actually down,
            # or an outage becomes a hard failure.
            pinned_available = (
                any(s.candidate.model_id == session.pinned_model for s in scored)
                if req.constraints.allowed_pairs is not None else
                bool(available(session.pinned_model))
            )
            forced = False
            wants_switch = chosen_model != session.pinned_model
            if wants_switch and not pinned_available:
                forced = True
                switched = True
                session.switched_at = now
                qualifier = "eligible " if req.constraints.allowed_pairs is not None else ""
                reasons.append(
                    f"forced failover: pinned {session.pinned_model} has no healthy "
                    f"{qualifier}backend (not a cost-driven switch)"
                )
            if wants_switch and not forced:
                # Resolve the actual eligible pair we would stay on, including
                # the same-model overflow path. A discarded/stale pinned
                # backend's price is not a viable counterfactual.
                stay_options = [s for s in scored
                                if s.candidate.model_id == session.pinned_model]
                stay_id = pick_backend(
                    sticky_key,
                    [b.backend_id for b in available(session.pinned_model)
                     if req.constraints.allows_pair(session.pinned_model, b.backend_id)],
                    current=session.pinned_backend, identity=self.identity,
                )
                stay = next((s for s in stay_options if s.backend.backend_id == stay_id),
                            stay_options[0] if stay_options else None)
                if stay is None:
                    switched = True
                    session.switched_at = now
                    reasons.append(
                        f"pinned {session.pinned_model} produced no viable candidate; "
                        f"fell back to {chosen_model}"
                    )
                else:
                    verdict = economics.evaluate_switch(
                        stay.card, best.card, prefix_tokens, turns_remaining,
                        already_switched=session.already_switched,
                        at_utc=at_utc,
                        current_cold=(rule_f_invalidated
                                      or stay.backend.backend_id != session.pinned_backend),
                        cur_write_1h_tokens=long_tokens[stay.card.model_id],
                        tgt_write_1h_tokens=long_tokens[best.card.model_id],
                        cur_cost_factor=stay.cost_factor,
                        tgt_cost_factor=best.cost_factor,
                    )
                    if verdict.should_switch:
                        switched = True
                        session.switched_at = now
                        reasons.append(f"migrating: {verdict.reason}")
                    else:
                        stranded = not verdict.reason.startswith("no-oscillation")
                        if stranded:
                            session.stranded_count += 1
                        # Stay pinned — the migration cannot pay back.
                        chosen_model = session.pinned_model
                        chosen_backend = stay.backend.backend_id
                        reasons.append(f"staying pinned: {verdict.reason}")
            elif not wants_switch:
                # Same model only: keep the backend sticky, overflow accepts the miss.
                # Forced cross-model failover retains the ranked eligible pair.
                chosen_backend = pick_backend(
                    sticky_key,
                    [b.backend_id for b in
                     available(chosen_model)
                     if req.constraints.allows_pair(chosen_model, b.backend_id)],
                    current=session.pinned_backend, identity=self.identity,
                ) or chosen_backend

        # ---- 6. Resolve the final eligible pair ----------------------- #
        ordered = tuple(s.candidate for s in scored)
        final = next(
            (c for c in ordered
             if c.model_id == chosen_model and c.backend_id == chosen_backend),
            None,
        )
        if final is None:
            # The pinned pair produced no candidate. Fall back on the SAME model
            # with any healthy backend first; only then accept a different model,
            # and record that we did so rather than failing silently.
            final = next(
                (c for c in ordered if c.model_id == chosen_model), None
            )
            if final is None:
                final = ordered[0]
                chosen_model = final.model_id
                if session is not None and session.pinned_model != chosen_model:
                    switched = True
                    session.switched_at = now
                    reasons.append(
                        f"pinned {session.pinned_model} produced no viable candidate; "
                        f"fell back to {chosen_model}"
                    )
            chosen_backend = final.backend_id

        # ---- 7. TTL uses the actual selected model --------------------- #
        # A sticky or fallback choice can differ from the ranked leader.
        sem = self.prices.require(final.model_id).cache
        ttl_by_segment = ttl_plans[final.model_id]
        if sem.supports_mixed_ttl and any(v == "1h" for v in ttl_by_segment.values()):
            reasons.append(
                f"mixed TTL: {', '.join(k.value + '=' + v for k, v in ttl_by_segment.items())}"
            )
        return Decision(
            model_id=final.model_id,
            backend_id=final.backend_id,
            workload=workload,
            workload_source=signal.source,
            workload_confidence=signal.confidence,
            sticky_key=sticky_key,
            session_key=sticky_key,
            is_first_turn=req.is_first_turn,
            reused_session=session is not None,
            switched=switched,
            stranded=stranded,
            ttl_by_segment=ttl_by_segment,
            candidates=ordered,
            reasons=tuple(reasons),
            identity=self.identity,
        )

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def validate_allowed_pairs(self, req: RoutingRequest) -> None:
        """Validate all specified mappings against the configured fleet.

        Unknown pairs fail closed even when other entries would be routable.
        Health is deliberately not required here; a known but unhealthy route
        is a valid constraint and may produce no eligible candidate later.
        """
        if req.constraints.allowed_pairs is None:
            return
        for model, backend in req.constraints.allowed_pairs:
            spec = self.backends.spec(backend)
            if self.prices.get(model) is None or spec is None or not spec.supports(model):
                raise ValueError(f"allowed_pairs contains unknown model/backend pair {model}@{backend}")

    def _allowed_models(self, req: RoutingRequest,
                        source: WorkloadSource) -> set[str]:
        allowed: set[str] | None = None
        if req.agent_profile:
            profile = self.resolver.profiles.get(req.agent_profile)
            if profile is not None and profile.allowed_models:
                allowed = set(profile.allowed_models) & set(self.prices.ids())
        if req.constraints.allowed_models:
            pool = set(req.constraints.allowed_models) & set(self.prices.ids())
            allowed = pool if allowed is None else (allowed & pool)
        return allowed if allowed is not None else set(self.prices.ids())

    def _passes_hard_constraints(self, card: PriceCard, req: RoutingRequest,
                                 workload: WorkloadClass,
                                 prompt_tokens: int,
                                 features: tuple[float, ...] | None = None,
                                 ) -> bool:
        quality = self._quality(card, workload, features)
        if quality < 0:
            # A negative prior means "explicitly unsupported for this workload".
            return False
        if self.config.weights.min_quality > 0 and quality < self.config.weights.min_quality:
            # The quality floor is the router's operating point: it is what
            # `calibrate` tunes, and what the eval CI gate guards.
            return False
        if req.constraints.require_tools and not card.supports_tools:
            return False
        if card.supports_vision is False and req.has_images():
            return False
        if req.constraints.residency_tags and not (
            req.constraints.residency_tags <= card.residency_tags
        ):
            return False
        # Pre-call context validation: a prompt that fills the window leaves no
        # room for the response, and the provider would reject the call.
        # Measured against the FULL prompt (see estimate_total_tokens).
        if (card.context_window
                and prompt_tokens + self.config.context_headroom_tokens
                > card.context_window):
            return False
        return True

    def _latency(self, card: PriceCard, backend: BackendSpec, *, read_only: bool = False) -> float:
        h = self.backends.peek_health(backend.backend_id) if read_only else self.backends.health(backend.backend_id)
        if h is None:
            raise RuntimeError("backend health changed during detached scoring")
        base = h.ewma_latency_ms or card.p50_latency_ms
        queue = h.in_flight * 5.0
        cold = backend.cold_start_risk * 2000.0
        return base + queue + cold

    def segment_tokens(self, req: RoutingRequest,
                        prefix_tokens: int) -> dict[SegmentKind, int]:
        """Split the prefix into TTL-policy segments."""
        def toks(s: str) -> int:
            return int(len(s) * self.config.est_tokens_per_char)

        boundary = _prefix_boundary(req.messages)
        sys_chars = sum(len(_estimate_text(m)) for m in req.messages[:boundary]
                        if m.role in _CONTROL_ROLES)
        sys_t = int(sys_chars * self.config.est_tokens_per_char)
        tools_t = sum(int(_tool_chars(t) * self.config.est_tokens_per_char)
                      for t in req.tools)
        retr_t = sum(toks(r) for r in req.retrieved)
        hist_t = max(0, prefix_tokens - sys_t - tools_t - retr_t)

        out: dict[SegmentKind, int] = {}
        if tools_t:
            out[SegmentKind.TOOLS] = tools_t
        if sys_t:
            out[SegmentKind.SYSTEM] = sys_t
        if retr_t:
            out[SegmentKind.RETRIEVED] = retr_t
        if hist_t:
            out[SegmentKind.HISTORY] = hist_t
        return out


__all__ = [
    "Weights",
    "RouterConfig",
    "ScoredCandidate",
    "PolicyEngine",
    "DEFAULT_EST_PREFIX_TOKENS",
]
