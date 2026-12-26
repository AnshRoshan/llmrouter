"""Opt-in, process-local cache-hit learning from verified final served outcomes.

This helper deliberately does not repin model/backend, extend session TTL,
count turns, bill usage, or mutate the decision engine. A caller must own a
tenant-isolated SessionStore and serialize all changes to it with these
operations. Legacy and initial stateless HTTP paths are not wired here.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import re
import secrets
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .affinity import SessionPolicy, SessionStore
from .outcomes import (
    FinalOutcome, FinalReceipt, IssuedDecision, OutcomeLedger, OutcomeLedgerError, RoutePair,
)

_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
DEFAULT_GENERATION_TTL_S = 3600
DEFAULT_MAX_GENERATIONS = 1024


@dataclass(frozen=True)
class GuardedFinalReceipt:
    receipt: FinalReceipt
    learning_status: str

    @property
    def learning_applied(self) -> bool:
        return self.learning_status == "applied"

    def to_payload(self) -> dict[str, Any]:
        return {
            **self.receipt.to_payload(),
            "learning_applied": self.learning_applied,
            "learning_status": self.learning_status,
        }


@dataclass(frozen=True)
class _Snapshot:
    pair: RoutePair
    state: tuple[Any, ...]


@dataclass
class _Generation:
    token: str
    session_tag: bytes
    session: weakref.ReferenceType[SessionPolicy]
    snapshot: _Snapshot
    decision_id: str
    expires_at: float
    consumed: bool = False


def _snapshot(session: SessionPolicy) -> _Snapshot | None:
    # Never transfer a measured hit rate from an invalid state or different
    # pin/cache identity. Conservatively reject changes by other session users.
    try:
        pair = RoutePair(session.pinned_model, session.pinned_backend)
        if (not math.isfinite(session.ewma_hits) or not math.isfinite(session.ewma_total)
                or not 0 <= session.ewma_hits <= session.ewma_total
                or (session.observed_cache_hit_rate is not None
                    and not 0 <= session.observed_cache_hit_rate <= 1)):
            return None
        return _Snapshot(pair, (
            session.workload, session.source, session.confidence,
            session.pinned_at, session.switched_at, session.invalidators_hash,
            session.prefix_tokens, session.turns_seen, session.stranded_count,
            session.expires_at, session.last_seen, session.ewma_hits,
            session.ewma_total, session.observed_cache_hit_rate,
        ))
    except (ValueError, TypeError, OverflowError):
        return None


def _live(session: SessionPolicy, now: float) -> bool:
    # A restored/ambiguous expiration of zero is not a known live session.
    expiry = session.expires_at
    return (not isinstance(expiry, bool) and isinstance(expiry, (int, float))
            and math.isfinite(expiry) and expiry != 0 and expiry > now)


class FinalAffinityGuard:
    """One owner of guarded issuance and finalization for one trusted scope.

    Use a dedicated tenant-isolated store. The trusted caller must serialize
    store mutations with guard calls (the internal lock serializes only guard
    calls). Use the same monotonic time source as the SessionStore. The guard
    stores keyed session tags, weak references and opaque generations, not
    prompts, credentials or additional raw session keys.

    Exactly one finalization owner: report attempts to the ledger directly,
    but finalize a guarded decision through this guard, not the ledger first.
    A failed downstream application may lose an accepted result; a replay
    never retries learning. No state is persisted across restarts.
    """

    def __init__(self, sessions: SessionStore, trusted_scope: str,
                 ledger: OutcomeLedger, *,
                 ttl_s: float = DEFAULT_GENERATION_TTL_S,
                 max_generations: int = DEFAULT_MAX_GENERATIONS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if (not isinstance(sessions, SessionStore) or not isinstance(ledger, OutcomeLedger)
                or not isinstance(trusted_scope, str) or not _ID.fullmatch(trusted_scope)
                or isinstance(ttl_s, bool) or not isinstance(ttl_s, (float, int))
                or not math.isfinite(ttl_s) or ttl_s <= 0
                or isinstance(max_generations, bool) or not isinstance(max_generations, int)
                or max_generations <= 0 or max_generations > (1 << 53) - 1):
            raise ValueError("invalid affinity guard configuration")
        self._sessions = sessions
        self._ledger = ledger
        self._secret = secrets.token_bytes(32)
        self._scope = self._tag(b"scope", trusted_scope)
        self._ttl_s = ttl_s
        self._max_generations = max_generations
        self._clock = clock
        self._last_now: float | None = None
        self._entries: OrderedDict[bytes, _Generation] = OrderedDict()
        self._generations: dict[str, _Generation] = {}
        self._lock = threading.Lock()

    def _tag(self, domain: bytes, value: str) -> bytes:
        return hmac.digest(self._secret, domain + b"\0" + value.encode("utf-8"), hashlib.sha256)

    def _check_scope(self, scope: str) -> None:
        if (not isinstance(scope, str) or not _ID.fullmatch(scope)
                or not hmac.compare_digest(self._scope, self._tag(b"scope", scope))):
            raise OutcomeLedgerError(404, "decision_not_found")

    def _session_tag(self, session_key: str) -> bytes:
        try:
            if (not isinstance(session_key, str) or not session_key or len(session_key) > 4096
                    or len(session_key.encode("utf-8")) > 4096):
                raise ValueError
            return self._tag(b"session", session_key)
        except (ValueError, UnicodeEncodeError):
            raise OutcomeLedgerError(400, "invalid_session_reference") from None

    def _read_clock(self) -> float:
        try:
            value = self._clock()
            if isinstance(value, bool) or not isinstance(value, (float, int)):
                raise ValueError
            now = float(value)
            expires = now + self._ttl_s
            if (not math.isfinite(now) or not math.isfinite(expires) or expires <= now
                    or (self._last_now is not None and now < self._last_now)):
                raise ValueError
        except Exception:
            raise OutcomeLedgerError(503, "affinity_clock_invalid") from None
        self._last_now = now
        return now

    def _remove(self, session_tag: bytes) -> None:
        old = self._entries.pop(session_tag, None)
        if old is not None:
            self._generations.pop(old.token, None)

    def _prune(self, now: float) -> None:
        while self._entries:
            tag, entry = next(iter(self._entries.items()))
            if entry.expires_at > now:
                break
            self._remove(tag)

    def issue(self, scope: str, *, session_key: str, request_id: str,
              planned: RoutePair, authorized_pairs: Sequence[RoutePair]) -> IssuedDecision:
        """Issue through the actual ledger; only known live sessions get a generation.

        A newer successfully issued request supersedes the previous generation,
        even if it cannot learn. Unknown/expired sessions and guard-capacity
        pressure produce unbound decisions (no learning_ref).
        """
        self._check_scope(scope)
        tag = self._session_tag(session_key)
        with self._lock:
            now = self._read_clock()
            self._prune(now)
            session = self._sessions.peek(session_key)
            snapshot = None
            if session is not None and _live(session, now):
                try:
                    if self._session_tag(session.session_key) == tag:
                        snapshot = _snapshot(session)
                except OutcomeLedgerError:
                    pass  # invalid/mismatched existing session identity: unbound
            token = None
            if (snapshot is not None
                    and (tag in self._entries or len(self._entries) < self._max_generations)):
                token = secrets.token_urlsafe(24)
                while token in self._generations:
                    token = secrets.token_urlsafe(24)

            # Only the ledger can issue the plan, and never accept a caller's
            # supplied learning_ref. Don't supersede an old generation for a
            # rejected plan; no new guarded execution was authorized.
            decision = self._ledger.issue(
                scope, request_id=request_id, planned=planned,
                authorized_pairs=authorized_pairs, learning_ref=token,
            )
            self._remove(tag)
            if token is not None and session is not None and snapshot is not None:
                entry = _Generation(token, tag, weakref.ref(session), snapshot,
                                    decision.decision_id, now + self._ttl_s)
                self._entries[tag] = entry
                self._generations[token] = entry
            return decision

    def invalidate(self, scope: str, session_key: str) -> None:
        """Invalidate pending learning before using a different session path."""
        self._check_scope(scope)
        tag = self._session_tag(session_key)
        with self._lock:
            self._remove(tag)

    def finalize(self, scope: str, final: FinalOutcome | Mapping[str, Any]) -> GuardedFinalReceipt:
        """Consume a verified ledger receipt directly; never trust a raw receipt.

        The ledger commits acceptance first, so if learning is skipped/lost the
        replay still cannot apply a measurement on a later attempt.
        """
        self._check_scope(scope)
        with self._lock:
            receipt = self._ledger.finalize(scope, final)
            return GuardedFinalReceipt(receipt, self.__apply_verified(receipt))

    def __apply_verified(self, receipt: FinalReceipt) -> str:
        if receipt.replayed:
            return "replayed"
        try:
            now = self._read_clock()
        except OutcomeLedgerError:
            return "clock_invalid"
        self._prune(now)
        token = receipt.decision.learning_ref
        if token is None:
            return "no_generation"
        entry = self._generations.get(token)
        if entry is None or self._entries.get(entry.session_tag) is not entry:
            return "stale_generation"
        if entry.decision_id != receipt.decision.decision_id:
            return "decision_mismatch"
        if entry.consumed:
            return "already_consumed"
        entry.consumed = True

        if receipt.final.outcome != "succeeded":
            return "not_succeeded"
        attempt = receipt.served_attempt
        if attempt is None or attempt.outcome != "succeeded":
            return "ambiguous_winner"
        if attempt.actual not in receipt.decision.authorized_pairs:
            return "unauthorized_route"

        session = entry.session()
        if session is None:
            return "unknown_session"
        try:
            if (self._session_tag(session.session_key) != entry.session_tag
                    or self._sessions.peek(session.session_key) is not session):
                return "unknown_session"
        except OutcomeLedgerError:
            return "unknown_session"
        if not _live(session, now):
            return "expired_session"
        if _snapshot(session) != entry.snapshot:
            return "session_changed"
        if attempt.actual != entry.snapshot.pair:
            # A new model/backend has a different cache. Repinning/resetting
            # it requires explicit router policy; never train the old pin from
            # a fallback merely because the gateway served it.
            return "route_mismatch"

        usage = attempt.usage
        if usage is None:
            return "missing_usage"
        misses = (usage.cache_write_tokens if usage.cache_miss_tokens is None
                  else usage.cache_miss_tokens)
        if usage.cache_read_tokens + misses <= 0:
            return "no_cache_observation"
        # The ledger already validated disjoint, nonnegative safe counters.
        # Zero hits with positive misses are a real cold-cache observation.
        session.record_usage(usage.cache_read_tokens, misses)
        return "applied"


__all__ = ["FinalAffinityGuard", "GuardedFinalReceipt"]
