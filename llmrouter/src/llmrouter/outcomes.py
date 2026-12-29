"""Opt-in decision/outcome correlation for gateways (not an HTTP endpoint).

This bounded, process-local ledger validates what a caller actually executed.
It does not authenticate a gateway, mutate routing/learning state, or provide
a durable accounting transaction. See GATEWAY-OUTCOMES.md.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, Callable, Mapping, Sequence

MAX_SAFE_INTEGER = (1 << 53) - 1
DEFAULT_TTL_S = 3600
DEFAULT_MAX_DECISIONS = 1024
DEFAULT_MAX_PAIRS = 64
DEFAULT_MAX_ATTEMPTS = 16
_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
_COUNTERS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
_OPTIONAL_COUNTERS = ("cache_miss_tokens", "cache_write_1h_tokens")
_OUTCOMES = frozenset(("succeeded", "failed", "cancelled"))


class OutcomeLedgerError(ValueError):
    """A safe, machine-readable rejection; never includes payload values."""

    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code
        super().__init__(code)


def _bad(code: str = "invalid_feedback") -> OutcomeLedgerError:
    return OutcomeLedgerError(400, code)


def _shape(value: Any, required: Sequence[str],
           optional: Sequence[str] = ()) -> Mapping[str, Any]:
    if (not isinstance(value, Mapping)
            or not all(key in value for key in required)
            or any(key not in required and key not in optional for key in value)):
        raise _bad()
    return value


def _opaque(value: Any) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise _bad()
    return value


def _route_name(value: Any) -> str:
    if (not isinstance(value, str) or not value or value != value.strip(" ")
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise _bad()
    try:
        if len(value.encode("utf-8")) > 256:
            raise _bad()
    except UnicodeEncodeError:
        raise _bad() from None
    return value


def _number(value: Any) -> float | int:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 0 <= value <= MAX_SAFE_INTEGER
            or not math.isfinite(value)):
        raise _bad()
    return value


def _counter(value: Any) -> int:
    n = _number(value)
    if int(n) != n:
        raise _bad()
    return int(n)


@dataclass(frozen=True)
class RoutePair:
    model_id: str
    backend_id: str

    def __post_init__(self) -> None:
        _route_name(self.model_id)
        _route_name(self.backend_id)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> RoutePair:
        obj = _shape(payload, ("model_id", "backend_id"))
        return cls(obj["model_id"], obj["backend_id"])

    def to_payload(self) -> dict[str, str]:
        return {"model_id": self.model_id, "backend_id": self.backend_id}


@dataclass(frozen=True)
class FeedbackUsage:
    """Disjoint billing buckets plus optional non-additive cache metadata."""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cache_miss_tokens: int | None = None
    cache_write_1h_tokens: int | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> FeedbackUsage:
        obj = _shape(payload, _COUNTERS, _OPTIONAL_COUNTERS)
        counts = {key: _counter(value) for key, value in obj.items()}
        inp = counts["input_tokens"]
        reads = counts["cache_read_tokens"]
        writes = counts["cache_write_tokens"]
        if inp + reads + writes + counts["output_tokens"] > MAX_SAFE_INTEGER:
            raise _bad()
        misses = counts.get("cache_miss_tokens")
        one_hour = counts.get("cache_write_1h_tokens")
        if misses is not None and not writes <= misses <= inp + writes:
            raise _bad()
        if one_hour is not None and one_hour > writes:
            raise _bad()
        return cls(**counts)

    def to_payload(self) -> dict[str, int]:
        fields = {key: getattr(self, key) for key in _COUNTERS}
        for key in _OPTIONAL_COUNTERS:
            value = getattr(self, key)
            if value is not None:
                fields[key] = value
        return fields


@dataclass(frozen=True)
class FeedbackEvent:
    request_id: str
    decision_id: str
    event_id: str
    attempt_id: str
    actual: RoutePair
    outcome: str
    usage: FeedbackUsage | None = None
    latency_ms: float | int | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> FeedbackEvent:
        obj = _shape(payload,
                     ("request_id", "decision_id", "event_id", "attempt_id",
                      "actual", "outcome"), ("usage", "latency_ms"))
        outcome = obj["outcome"]
        if not isinstance(outcome, str) or outcome not in _OUTCOMES:
            raise _bad()
        return cls(
            request_id=_opaque(obj["request_id"]),
            decision_id=_opaque(obj["decision_id"]),
            event_id=_opaque(obj["event_id"]),
            attempt_id=_opaque(obj["attempt_id"]),
            actual=RoutePair.from_payload(obj["actual"]),
            outcome=outcome,
            usage=FeedbackUsage.from_payload(obj["usage"]) if "usage" in obj else None,
            latency_ms=_number(obj["latency_ms"]) if "latency_ms" in obj else None,
        )

    def to_payload(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "request_id": self.request_id, "decision_id": self.decision_id,
            "event_id": self.event_id, "attempt_id": self.attempt_id,
            "actual": self.actual.to_payload(), "outcome": self.outcome,
        }
        if self.usage is not None:
            result["usage"] = self.usage.to_payload()
        if self.latency_ms is not None:
            result["latency_ms"] = self.latency_ms
        return result


@dataclass(frozen=True)
class IssuedDecision:
    decision_id: str
    request_id: str
    planned: RoutePair
    authorized_pairs: tuple[RoutePair, ...]
    # Only an opaque, router-owned reference. Never put prompt, API key, or
    # provider credentials here. The ledger does not dereference it.
    learning_ref: str | None = None


def _normalize_pairs(planned: RoutePair, authorized_pairs: Sequence[RoutePair],
                     max_pairs: int) -> tuple[RoutePair, tuple[RoutePair, ...]]:
    """One bounded, detached snapshot of the exact authorized pairs."""
    if not isinstance(planned, RoutePair) or not isinstance(authorized_pairs, Sequence):
        raise _bad("invalid_plan")
    # A caller's mutable sequence could change between passes. Store fresh
    # base RoutePair values, not references to a sequence or pair subclasses.
    snapshot = tuple(islice(authorized_pairs, max_pairs + 1))
    if (not 0 < len(snapshot) <= max_pairs
            or any(not isinstance(pair, RoutePair) for pair in snapshot)):
        raise _bad("invalid_plan")
    planned = RoutePair(planned.model_id, planned.backend_id)
    allowed = tuple(dict.fromkeys(RoutePair(pair.model_id, pair.backend_id) for pair in snapshot))
    if planned not in allowed:
        raise _bad("invalid_plan")
    return planned, allowed


def _normalize_feedback(feedback: FeedbackEvent | Mapping[str, Any]) -> FeedbackEvent:
    # Revalidate typed instances so constructors cannot bypass the strict
    # wire parser or preserve unknown provider response fields.
    try:
        obj = feedback.to_payload() if isinstance(feedback, FeedbackEvent) else feedback
    except (AttributeError, TypeError, ValueError):
        raise _bad() from None
    return FeedbackEvent.from_payload(obj)


@dataclass(frozen=True)
class FeedbackReceipt:
    decision: IssuedDecision
    event: FeedbackEvent
    replayed: bool

    @property
    def should_forward(self) -> bool:
        """Forward only a freshly accepted event; never apply a replay."""
        return not self.replayed

    def to_payload(self) -> dict[str, bool]:
        return {"replayed": self.replayed}


@dataclass(frozen=True)
class FinalOutcome:
    """The gateway's authoritative final delivered result for a request."""

    request_id: str
    decision_id: str
    final_event_id: str
    outcome: str
    served_attempt_id: str | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> FinalOutcome:
        try:
            obj = _shape(payload, ("request_id", "decision_id", "final_event_id", "outcome"),
                         ("served_attempt_id",))
            outcome = obj["outcome"]
            if not isinstance(outcome, str) or outcome not in _OUTCOMES:
                raise _bad()
            # A final success names a known attempt. Failed/cancelled delivery
            # has no winner, even if an upstream hedge completed successfully.
            if ("served_attempt_id" in obj) != (outcome == "succeeded"):
                raise _bad()
            return cls(
                request_id=_opaque(obj["request_id"]),
                decision_id=_opaque(obj["decision_id"]),
                final_event_id=_opaque(obj["final_event_id"]),
                outcome=outcome,
                served_attempt_id=(_opaque(obj["served_attempt_id"])
                                   if "served_attempt_id" in obj else None),
            )
        except OutcomeLedgerError:
            raise _bad("invalid_finalization") from None

    def to_payload(self) -> dict[str, Any]:
        result = {
            "request_id": self.request_id, "decision_id": self.decision_id,
            "final_event_id": self.final_event_id, "outcome": self.outcome,
        }
        if self.served_attempt_id is not None:
            result["served_attempt_id"] = self.served_attempt_id
        return result


@dataclass(frozen=True)
class FinalReceipt:
    decision: IssuedDecision
    final: FinalOutcome
    # The recorded attempt, not new usage/route data trusted from the final
    # event. Only future generation-guarded learning should consume this.
    served_attempt: FeedbackEvent | None
    replayed: bool

    @property
    def should_forward(self) -> bool:
        return not self.replayed

    def to_payload(self) -> dict[str, bool]:
        return {"replayed": self.replayed}


@dataclass
class _RequestBinding:
    # One binding per scope+request with at least one live decision; retain
    # the final reservation until all decisions for the request expire.
    refs: int = 0
    final_decision_id: str | None = None
    final_event_id: str | None = None


@dataclass
class _Entry:
    issued: IssuedDecision
    scope_tag: bytes
    expires_at: float
    events: dict[str, FeedbackEvent] = field(default_factory=dict)
    attempts: set[str] = field(default_factory=set)
    final: FinalOutcome | None = None
    served_attempt: FeedbackEvent | None = None


class OutcomeLedger:
    """Validate attempt outcomes against a bounded, authenticated-scope plan.

    A caller must supply a *trusted* scope from its authentication context,
    never a caller-controlled request field. The ledger retains only an HMAC
    of that scope. It emits a fresh receipt at most once per accepted event;
    a crash or failed downstream application can lose that event permanently.
    No retry invokes a previously accepted event a second time.
    """

    def __init__(self, *, ttl_s: float = DEFAULT_TTL_S,
                 max_decisions: int = DEFAULT_MAX_DECISIONS,
                 max_pairs: int = DEFAULT_MAX_PAIRS,
                 max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if _number(ttl_s) <= 0:
            raise _bad("invalid_configuration")
        if any(_counter(n) <= 0 for n in (max_decisions, max_pairs, max_attempts)):
            raise _bad("invalid_configuration")
        self._ttl_s = ttl_s
        self._max_decisions = _counter(max_decisions)
        self._max_pairs = _counter(max_pairs)
        self._max_attempts = _counter(max_attempts)
        self._clock = clock
        self._last_now: float | None = None
        self._secret = secrets.token_bytes(32)
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        # Event IDs are unique within their authenticated scope for all live
        # decisions. Remove their index entries when the decision expires.
        self._event_index: dict[tuple[bytes, str], str] = {}
        self._requests: dict[tuple[bytes, str], _RequestBinding] = {}
        # A separate ID namespace for request-final events, not attempt events.
        self._final_event_index: dict[tuple[bytes, str], str] = {}
        self._lock = threading.Lock()

    def _scope_tag(self, scope: str) -> bytes:
        return hmac.digest(self._secret, _opaque(scope).encode("ascii"), hashlib.sha256)

    def _read_clock(self) -> float:
        """Fail closed before pruning if a trusted clock is broken.

        Called only under the ledger lock. A non-finite/backward reading can
        otherwise expire every record or move a new insertion ahead of older
        entries, invalidating the fixed-TTL oldest-first assumption.
        """
        try:
            value = self._clock()
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError
            now = float(value)
            expires = now + self._ttl_s
            if (not math.isfinite(now) or not math.isfinite(expires) or expires <= now
                    or (self._last_now is not None and now < self._last_now)):
                raise ValueError
        except Exception:
            # Invalid/throwing operator-supplied clocks are unavailable, not
            # evidence that any live decision has expired.
            raise OutcomeLedgerError(503, "ledger_clock_invalid") from None
        self._last_now = now
        return now

    def _prune(self, now: float) -> None:
        # Fixed TTL + monotonic clock => oldest first. No sliding extension.
        while self._entries:
            decision_id, entry = next(iter(self._entries.items()))
            if entry.expires_at > now:
                break
            self._entries.pop(decision_id)
            for event_id in entry.events:
                self._event_index.pop((entry.scope_tag, event_id), None)
            request_key = (entry.scope_tag, entry.issued.request_id)
            binding = self._requests[request_key]
            binding.refs -= 1
            if binding.refs == 0:
                if binding.final_event_id is not None:
                    self._final_event_index.pop((entry.scope_tag, binding.final_event_id), None)
                del self._requests[request_key]

    def issue(self, scope: str, *, request_id: str, planned: RoutePair,
              authorized_pairs: Sequence[RoutePair],
              learning_ref: str | None = None) -> IssuedDecision:
        """Remember the exact pair set permitted for one routing decision.

        All authorization filters must already have been applied by the
        caller. Never substitute a cross-product of models and backends.
        """
        scope_tag = self._scope_tag(scope)
        request_id = _opaque(request_id)
        if learning_ref is not None:
            _opaque(learning_ref)
        planned, allowed = _normalize_pairs(planned, authorized_pairs, self._max_pairs)
        with self._lock:
            now = self._read_clock()
            self._prune(now)
            if len(self._entries) >= self._max_decisions:
                # Never silently evict an in-flight decision: that would lose
                # its replay protection and permit accidental double learning.
                raise OutcomeLedgerError(503, "ledger_capacity")
            decision_id = secrets.token_urlsafe(24)
            while decision_id in self._entries:
                decision_id = secrets.token_urlsafe(24)
            issued = IssuedDecision(decision_id, request_id, planned, allowed, learning_ref)
            self._entries[decision_id] = _Entry(
                issued=issued, scope_tag=scope_tag, expires_at=now + self._ttl_s,
            )
            binding = self._requests.setdefault((scope_tag, request_id), _RequestBinding())
            binding.refs += 1
            return issued

    def record(self, scope: str,
               feedback: FeedbackEvent | Mapping[str, Any]) -> FeedbackReceipt:
        """Validate one terminal attempt event and record acceptance exactly once.

        This is *ledger acceptance*, not durable application of billing or
        learning. A failed application of a fresh receipt is not replayed.
        """
        scope_tag = self._scope_tag(scope)
        event = _normalize_feedback(feedback)
        with self._lock:
            self._prune(self._read_clock())
            entry = self._entries.get(event.decision_id)
            if entry is None or not hmac.compare_digest(entry.scope_tag, scope_tag):
                # Unknown, expired and wrong-scope IDs are indistinguishable.
                raise OutcomeLedgerError(404, "decision_not_found")
            issued = entry.issued
            if event.request_id != issued.request_id:
                raise OutcomeLedgerError(409, "request_conflict")
            if event.actual not in issued.authorized_pairs:
                raise OutcomeLedgerError(409, "unauthorized_pair")
            key = (scope_tag, event.event_id)
            previously = self._event_index.get(key)
            if previously is not None:
                if (previously != event.decision_id
                        or entry.events[event.event_id] != event):
                    raise OutcomeLedgerError(409, "event_conflict")
                return FeedbackReceipt(issued, entry.events[event.event_id], replayed=True)
            if event.attempt_id in entry.attempts:
                raise OutcomeLedgerError(409, "attempt_conflict")
            if len(entry.attempts) >= self._max_attempts:
                raise OutcomeLedgerError(409, "attempt_capacity")
            entry.events[event.event_id] = event
            entry.attempts.add(event.attempt_id)
            self._event_index[key] = event.decision_id
            # Commit acceptance *before* making the receipt available to
            # external learning code, so even its failure cannot cause replay.
            return FeedbackReceipt(issued, event, replayed=False)


    def finalize(self, scope: str,
                 final: FinalOutcome | Mapping[str, Any]) -> FinalReceipt:
        """Record an authoritative terminal request result, once per scope/request.

        A success references an already accepted successful attempt on the
        decision. Late attempts remain valid but cannot change a final winner.
        This operation is still process-local acceptance, not a durable or
        generation-guarded session update. Only the surrounding trusted gateway
        knows which successful completion was ultimately served.
        """
        scope_tag = self._scope_tag(scope)
        obj = final.to_payload() if isinstance(final, FinalOutcome) else final
        result = FinalOutcome.from_payload(obj)
        with self._lock:
            self._prune(self._read_clock())
            entry = self._entries.get(result.decision_id)
            if entry is None or not hmac.compare_digest(entry.scope_tag, scope_tag):
                raise OutcomeLedgerError(404, "decision_not_found")
            issued = entry.issued
            if result.request_id != issued.request_id:
                raise OutcomeLedgerError(409, "request_conflict")
            event_key = (scope_tag, result.final_event_id)
            previously = self._final_event_index.get(event_key)
            if previously is not None:
                if previously != result.decision_id or entry.final != result:
                    raise OutcomeLedgerError(409, "final_event_conflict")
                return FinalReceipt(issued, entry.final, entry.served_attempt, replayed=True)
            binding = self._requests[(scope_tag, result.request_id)]
            if binding.final_decision_id is not None:
                raise OutcomeLedgerError(409, "request_final_conflict")

            served_attempt = None
            if result.served_attempt_id is not None:
                served_attempt = next((event for event in entry.events.values()
                                       if event.attempt_id == result.served_attempt_id), None)
                if served_attempt is None:
                    # Feedback may be reordered; do not reserve the final event
                    # until the upstream terminal report can be validated.
                    raise OutcomeLedgerError(409, "served_attempt_not_found")
                if served_attempt.outcome != "succeeded":
                    raise OutcomeLedgerError(409, "served_attempt_not_successful")

            # No callback/await before this in-memory commitment. Replays are
            # not forwarded if later learning application fails or crashes.
            entry.final = result
            entry.served_attempt = served_attempt
            binding.final_decision_id = result.decision_id
            binding.final_event_id = result.final_event_id
            self._final_event_index[event_key] = result.decision_id
            return FinalReceipt(issued, result, served_attempt, replayed=False)


__all__ = ["RoutePair", "FeedbackUsage", "FeedbackEvent", "IssuedDecision",
           "FeedbackReceipt", "FinalOutcome", "FinalReceipt", "OutcomeLedger",
           "OutcomeLedgerError"]
