"""Private, process-local authoritative affinity sessions (opt-in SDK only).

A trusted host owns one coordinator per authenticated tenant. It alone supplies
opaque session references, canonical identity digests, and delivery outcomes.
No HTTP authentication, provider calls, persistence, billing or repinning.
"""
from __future__ import annotations

import hmac
import math
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Sequence

from .affinity import SessionPolicy
from .outcomes import (
    FeedbackEvent, FeedbackReceipt, FeedbackUsage, FinalOutcome, FinalReceipt,
    IssuedDecision, OutcomeLedger, OutcomeLedgerError, RoutePair,
)
from .types import WorkloadClass, WorkloadSource

_MAX = (1 << 53) - 1
_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
_SESSION = re.compile(r"[0-9a-f]{64}", re.ASCII)
_PROMPT = re.compile(r"pf2:[0-9a-f]{32}", re.ASCII)
_INVALIDATORS = re.compile(r"iv2:[0-9a-f]{32}", re.ASCII)


def _error(status: int, code: str) -> OutcomeLedgerError:
    return OutcomeLedgerError(status, code)


def _matches(regex: re.Pattern[str], value: Any) -> bool:
    return type(value) is str and regex.fullmatch(value) is not None


def _positive(value: Any, *, integer: bool = False) -> bool:
    if type(value) not in (int, float) or not 0 < value <= _MAX:
        return False
    return not integer or int(value) == value


@dataclass(frozen=True)
class AffinityPlanningContext:
    """Opaque store key and detached session copy, never a mutable live pin."""

    session_key: str
    session: SessionPolicy | None


@dataclass(frozen=True)
class AffinityPlan:
    planned: RoutePair
    authorized_pairs: Sequence[RoutePair]
    workload: WorkloadClass
    source: WorkloadSource
    confidence: float
    prefix_tokens: int = 0


@dataclass(frozen=True)
class AffinityIssuedDecision:
    decision: IssuedDecision
    reused_session: bool


@dataclass(frozen=True)
class AffinityFinalReceipt:
    receipt: FinalReceipt
    status: str
    turn_recorded: bool = False
    session_created: bool = False
    learning_status: str = "not_applied"

    @property
    def learning_applied(self) -> bool:
        return self.learning_status == "applied"

    def to_payload(self) -> dict[str, Any]:
        return {
            **self.receipt.to_payload(),
            "status": self.status,
            "turn_recorded": self.turn_recorded,
            "session_created": self.session_created,
            "learning_status": self.learning_status,
            "learning_applied": self.learning_applied,
        }


@dataclass
class _Session:
    policy: SessionPolicy
    prompt_fp: str


@dataclass(frozen=True)
class _Pending:
    token: str
    session_key: str
    decision_id: str
    prompt_fp: str
    inv_fp: str
    workload: WorkloadClass
    source: WorkloadSource
    confidence: float
    prefix_tokens: int
    expires_at: float
    existing: _Session | None


def _learn_usage(session: SessionPolicy, usage: FeedbackUsage | None) -> str:
    # Ledger has already validated disjoint, bounded counters. Without an
    # explicit miss counter, only observed positive write tokens give a
    # defensible cache miss denominator; automatic-cache reads alone could
    # otherwise imply an invented 100% hit rate.
    if usage is None:
        return "missing_usage"
    if usage.cache_miss_tokens is None and usage.cache_write_tokens == 0:
        return "missing_cache_misses"
    misses = (usage.cache_write_tokens if usage.cache_miss_tokens is None
              else usage.cache_miss_tokens)
    if usage.cache_read_tokens + misses == 0:
        return "no_cache_observation"
    session.record_usage(usage.cache_read_tokens, misses)
    return "applied"


class AffinityOutcomeCoordinator:
    """Single-owner, bounded trusted planner and actual-final receipt workflow.

    The selector is synchronous, non-reentrant and must not call providers.
    It may use a detached session copy and returns only validated metadata.
    The owned ledger cannot be finalized separately. Authentication and the
    gateway's attestation of actual delivery belong to the trusted host.
    """

    def __init__(
        self, trusted_scope: str, *,
        session_ttl_s: float = 3600, pending_ttl_s: float = 3600,
        decision_ttl_s: float = 3600, max_sessions: int = 1024,
        max_pending: int = 1024, max_decisions: int = 1024,
        max_pairs: int = 64, max_attempts: int = 16,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (not _matches(_ID, trusted_scope)
                or not all(_positive(t) for t in (session_ttl_s, pending_ttl_s, decision_ttl_s))
                or pending_ttl_s > decision_ttl_s
                or not all(_positive(n, integer=True) for n in
                           (max_sessions, max_pending, max_decisions, max_pairs, max_attempts))
                or not callable(clock)):
            raise ValueError("invalid affinity coordinator configuration")
        self._secret = secrets.token_bytes(32)
        self._scope = self._tag(b"scope", trusted_scope)
        self._clock = clock
        self._now: float | None = None
        self._session_ttl = float(session_ttl_s)
        self._pending_ttl = float(pending_ttl_s)
        self._decision_ttl = float(decision_ttl_s)
        self._max_sessions = int(max_sessions)
        self._max_pending = int(max_pending)
        self._max_decisions = int(max_decisions)
        self._sessions: OrderedDict[str, _Session] = OrderedDict()
        self._pending: OrderedDict[str, _Pending] = OrderedDict()
        self._token_index: dict[str, _Pending] = {}
        self._requests: OrderedDict[bytes, float] = OrderedDict()
        self._lock = threading.RLock()
        self._selecting = False
        # Exactly the coordinator's checked timestamp is used by the ledger;
        # replay reservation expiry cannot race a second clock reading.
        self._ledger = OutcomeLedger(ttl_s=self._decision_ttl,
                                     max_decisions=int(max_decisions),
                                     max_pairs=int(max_pairs), max_attempts=int(max_attempts),
                                     clock=lambda: self._now)

    def _tag(self, domain: bytes, value: str) -> bytes:
        return hmac.digest(self._secret, domain + b"\x00" + value.encode("ascii"), "sha256")

    def _scope_check(self, scope: str) -> None:
        if (not _matches(_ID, scope)
                or not hmac.compare_digest(self._scope, self._tag(b"scope", scope))):
            raise _error(404, "decision_not_found")

    def _session_key(self, session_ref: str) -> str:
        # The hexadecimal *shape* is no proof of auth: this is the trusted
        # host's already HMAC-derived, tenant-scoped session reference.
        if not _matches(_SESSION, session_ref):
            raise _error(400, "invalid_session_reference")
        return "sid:aff2:" + self._tag(b"session", session_ref).hex()

    def _tick(self) -> float:
        if self._selecting:
            raise _error(409, "affinity_reentrant_selection")
        try:
            n = self._clock()
            if type(n) not in (int, float):
                raise ValueError
            now = float(n)
            if (not math.isfinite(now)
                    or (self._now is not None and now < self._now)
                    or any(not math.isfinite(now + ttl) or now + ttl <= now for ttl in
                           (self._session_ttl, self._pending_ttl, self._decision_ttl))):
                raise ValueError
        except Exception:
            raise _error(503, "affinity_clock_invalid") from None
        self._now = now
        self._prune(now)
        return now

    def _remove_pending(self, pending: _Pending) -> None:
        self._pending.pop(pending.session_key, None)
        self._token_index.pop(pending.token, None)

    def _prune(self, now: float) -> None:
        # Each collection has fixed TTL from insertion/refresh and monotonic
        # time; insertion order is expiry order. Never evict live entries.
        while self._sessions:
            key, entry = next(iter(self._sessions.items()))
            if entry.policy.expires_at > now:
                break
            del self._sessions[key]
        while self._pending:
            _, entry = next(iter(self._pending.items()))
            if entry.expires_at > now:
                break
            self._remove_pending(entry)
        while self._requests:
            key, expiry = next(iter(self._requests.items()))
            if expiry > now:
                break
            del self._requests[key]

    def snapshot(self, scope: str, session_ref: str) -> SessionPolicy | None:
        """Trusted inspection only; detached copy, no TTL refresh or turn."""
        self._scope_check(scope)
        key = self._session_key(session_ref)
        with self._lock:
            self._tick()
            entry = self._sessions.get(key)
            return replace(entry.policy) if entry is not None else None

    def issue(
        self, scope: str, *, session_ref: str, request_id: str,
        prompt_fingerprint: str, invalidators_hash: str,
        select: Callable[[AffinityPlanningContext], AffinityPlan],
    ) -> AffinityIssuedDecision:
        """Authorize one decision without touching the live session.

        Bind both canonical digests at issuance and reject known identity
        drift. A pending generation cannot be superseded by another request;
        lost plan acknowledgments fail closed, not an idempotent plan replay.
        """
        self._scope_check(scope)
        key = self._session_key(session_ref)
        if (not _matches(_ID, request_id) or not _matches(_PROMPT, prompt_fingerprint)
                or not _matches(_INVALIDATORS, invalidators_hash) or not callable(select)):
            raise _error(400, "invalid_affinity_plan")
        request_tag = self._tag(b"request", request_id)
        with self._lock:
            self._tick()
            if request_tag in self._requests:
                raise _error(409, "request_already_issued")
            if key in self._pending:
                raise _error(409, "session_busy")
            if len(self._pending) >= self._max_pending:
                raise _error(503, "affinity_pending_capacity")
            if len(self._requests) >= self._max_decisions:
                raise _error(503, "ledger_capacity")
            existing = self._sessions.get(key)
            if existing is not None:
                if (existing.prompt_fp != prompt_fingerprint
                        or existing.policy.invalidators_hash != invalidators_hash):
                    raise _error(409, "session_identity_mismatch")
            elif len(self._sessions) + sum(p.existing is None for p in self._pending.values()) >= self._max_sessions:
                # Reserve a slot for each pending bootstrap. Never evict a
                # known live pin, even if it has not appeared recently.
                raise _error(503, "affinity_session_capacity")
            context = AffinityPlanningContext(key, replace(existing.policy) if existing is not None else None)
            self._selecting = True
            try:
                plan = select(context)
                if type(plan) is not AffinityPlan:
                    raise _error(400, "invalid_affinity_plan")
                planned, authorized = plan.planned, plan.authorized_pairs
                workload, source = plan.workload, plan.source
                confidence, prefix_tokens = plan.confidence, plan.prefix_tokens
                if (type(workload) is not WorkloadClass or type(source) is not WorkloadSource
                        or type(confidence) not in (int, float) or not 0 <= confidence <= 1
                        or type(prefix_tokens) is not int or not 0 <= prefix_tokens <= _MAX):
                    raise _error(400, "invalid_affinity_plan")
            finally:
                self._selecting = False
            now = self._tick()
            if existing is not None and self._sessions.get(key) is not existing:
                raise _error(409, "session_expired")
            token = secrets.token_urlsafe(24)
            while token in self._token_index:
                token = secrets.token_urlsafe(24)
            # Pair normalization snapshots the trusted selector's collection.
            # Block reentrant SDK callbacks during that normalization too.
            self._selecting = True
            try:
                issued = self._ledger.issue(scope, request_id=request_id, planned=planned,
                                            authorized_pairs=authorized, learning_ref=token)
            finally:
                self._selecting = False
            pending = _Pending(token, key, issued.decision_id, prompt_fingerprint,
                               invalidators_hash, workload, source,
                               float(confidence), prefix_tokens,
                               now + self._pending_ttl, existing)
            self._pending[key] = pending
            self._token_index[token] = pending
            self._requests[request_tag] = now + self._decision_ttl
            return AffinityIssuedDecision(issued, existing is not None)

    def record(self, scope: str, feedback: FeedbackEvent | Mapping[str, Any]) -> FeedbackReceipt:
        """Only the attempt ledger changes; success is not delivery proof."""
        self._scope_check(scope)
        with self._lock:
            self._tick()
            self._selecting = True
            try:
                return self._ledger.record(scope, feedback)
            finally:
                self._selecting = False

    def finalize(self, scope: str, final: FinalOutcome | Mapping[str, Any]) -> AffinityFinalReceipt:
        """Consume exactly one fresh verified final receipt, not caller usage."""
        self._scope_check(scope)
        with self._lock:
            now = self._tick()
            self._selecting = True
            try:
                receipt = self._ledger.finalize(scope, final)
            finally:
                self._selecting = False
            if receipt.replayed:
                return AffinityFinalReceipt(receipt, "replayed")
            token = receipt.decision.learning_ref
            pending = self._token_index.get(token) if token is not None else None
            if (pending is None or pending.decision_id != receipt.decision.decision_id
                    or self._pending.get(pending.session_key) is not pending):
                return AffinityFinalReceipt(receipt, "stale_generation")
            self._remove_pending(pending)
            if receipt.final.outcome != "succeeded":
                return AffinityFinalReceipt(receipt, "not_succeeded")
            attempt = receipt.served_attempt
            if (attempt is None or attempt.outcome != "succeeded"
                    or attempt.actual not in receipt.decision.authorized_pairs):
                return AffinityFinalReceipt(receipt, "ambiguous_winner")

            current = self._sessions.get(pending.session_key)
            if pending.existing is None:
                if current is not None:
                    return AffinityFinalReceipt(receipt, "session_changed")
                # Pin the AUTHORITATIVE served pair, not the recommendation.
                session = SessionPolicy(
                    pending.session_key, pending.workload, pending.source, pending.confidence,
                    attempt.actual.model_id, attempt.actual.backend_id, now,
                    prefix_tokens=pending.prefix_tokens, invalidators_hash=pending.inv_fp,
                    last_seen=now,
                )
                created = True
            else:
                if current is None:
                    return AffinityFinalReceipt(receipt, "expired_session")
                if (current is not pending.existing or current.prompt_fp != pending.prompt_fp
                        or current.policy.invalidators_hash != pending.inv_fp):
                    return AffinityFinalReceipt(receipt, "session_changed")
                if (current.policy.pinned_model, current.policy.pinned_backend) != (
                        attempt.actual.model_id, attempt.actual.backend_id):
                    return AffinityFinalReceipt(receipt, "route_mismatch")
                # Derive on detached scalar policy state; a failure before
                # installation must not partially learn or advance a live pin.
                # The accepted ledger final is still consumed, not retried.
                session = replace(current.policy)
                created = False
            status = _learn_usage(session, attempt.usage)
            session.record_turn()
            session.last_seen = now
            session.expires_at = now + self._session_ttl
            self._sessions[pending.session_key] = _Session(session, pending.prompt_fp)
            self._sessions.move_to_end(pending.session_key)
            return AffinityFinalReceipt(receipt, "bootstrapped" if created else "recorded",
                                        turn_recorded=True, session_created=created,
                                        learning_status=status)


__all__ = [
    "AffinityOutcomeCoordinator", "AffinityPlanningContext", "AffinityPlan",
    "AffinityIssuedDecision", "AffinityFinalReceipt",
]
