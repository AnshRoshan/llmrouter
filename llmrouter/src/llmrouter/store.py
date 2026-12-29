"""Durable router state: sessions, backend health, fingerprints, pair profiles.

Affinity is only as real as the store behind it. With the default in-process
stores, a restart — or a second replica — silently converts a warm cache into a
cold one the router *thinks* is cold, and the whole point of the affinity term
is lost. This module makes the state outlive the process that learned it:

    router = Router.with_defaults(..., state_store=FileStateStore("state.json"))
    # ... traffic flows; state autosaves every N decisions ...
    # restart / redeploy:
    router = Router.with_defaults(..., state_store=FileStateStore("state.json"))
    # sessions, hit-rate EWMA, circuit counters, pair economics are back.

The monotonic clock caveat: every stored timestamp is rebased on restore
(`value' = now - (saved_mono - value)`), because monotonic clocks are
process-relative. A session that had 40 minutes of TTL left when saved has 40
minutes left after restore — not "eternity" and not "expired yesterday".

Writes are atomic (tmp file + os.replace): a crash mid-save cannot corrupt the
last good snapshot. The format is plain JSON — grep it, ship it, or write a
Redis/S3 adapter against the same take_snapshot/restore_snapshot pair.
"""
from __future__ import annotations

import json
import math
import os
import time
from typing import Any, Mapping

from .affinity import SessionPolicy, SessionStore
from .backends import BackendHealth
from .canonical_identity import CANONICAL_V2, DEFAULT_IDENTITY
from .delegation import PairProfile, PairRegistry
from .signals import FingerprintRegistry
from .types import WorkloadClass, WorkloadSource

SNAPSHOT_FORMAT = "llmrouter-state-v1"
SNAPSHOT_VERSION = 1
CANONICAL_SNAPSHOT_FORMAT = "llmrouter-state-canonical-v2"

MappingOrNone = Mapping[str, Any] | None


# --------------------------------------------------------------------------- #
# (de)serialization of one state holder at a time
# --------------------------------------------------------------------------- #
def _dump_sessions(store: SessionStore, mono: float) -> dict[str, Any]:
    def age(v: float | None) -> float | None:
        return None if v is None else mono - v

    out: dict[str, Any] = {}
    for key, s in store._sessions.items():
        expires_age = age(s.expires_at) if s.expires_at else 0.0
        out[key] = {
            "workload": s.workload.value, "source": s.source.value,
            "confidence": s.confidence,
            "pinned_model": s.pinned_model, "pinned_backend": s.pinned_backend,
            "pinned_at_age": age(s.pinned_at),
            "switched_at_age": age(s.switched_at),
            "expires_in": expires_age,
            # A real deadline at the saved clock is not the legacy unset
            # zero sentinel. Older readers ignore the optional marker.
            **({"expires_at_set": True} if s.expires_at and expires_age == 0 else {}),
            "turns_seen": s.turns_seen,
            "turns_seen_semantics": s.turns_seen_semantics,
            "prefix_tokens": s.prefix_tokens,
            "observed_cache_hit_rate": s.observed_cache_hit_rate,
            "ewma_hits": s.ewma_hits, "ewma_total": s.ewma_total,
            "stranded_count": s.stranded_count,
            "invalidators_hash": s.invalidators_hash,
            "last_seen_age": age(s.last_seen),
        }
    return out


def _session_deadlines(data: MappingOrNone, now: float) -> dict[str, float]:
    """Preflight signed session expiry ages before mutating restored state."""
    if not math.isfinite(now) or now < 0:
        raise ValueError("invalid session restore clock")
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        raise ValueError("invalid session deadline snapshot")
    deadlines: dict[str, float] = {}
    for key, d in data.items():
        if not isinstance(d, Mapping):
            raise ValueError("invalid session deadline snapshot")
        raw_age = d.get("expires_in")
        if raw_age is None:
            age = 0.0  # Old missing/null lifetime is the unset sentinel.
        elif type(raw_age) in (int, float):
            try:
                age = float(raw_age)
            except OverflowError:
                raise ValueError("invalid session deadline snapshot") from None
            if not math.isfinite(age):
                raise ValueError("invalid session deadline snapshot")
        else:
            raise ValueError("invalid session deadline snapshot")
        due = "expires_at_set" in d
        if due and (d["expires_at_set"] is not True
                    or type(raw_age) not in (int, float) or age != 0):
            raise ValueError("invalid session deadline snapshot marker")
        if age == 0:
            if due and now == 0:
                raise ValueError("cannot represent due session at this restore clock")
            deadline = now if due else 0.0
        else:
            deadline = now - age
            if not math.isfinite(deadline) or (age < 0 and deadline <= now):
                raise ValueError("unrepresentable session deadline snapshot")
            if age > 0 and (deadline == 0 or deadline >= now):
                # It was already expired at save. Rebase rounding must not
                # turn it into unset zero or a live exact-equality deadline.
                deadline = -math.ulp(0.0)
        deadlines[key] = deadline
    return deadlines


def _load_sessions(store: SessionStore, data: MappingOrNone, now: float,
                   deadlines: Mapping[str, float]) -> None:
    if not data:
        return
    for key, d in data.items():
        sess = SessionPolicy(
            session_key=key,
            workload=WorkloadClass(d["workload"]),
            source=WorkloadSource(d["source"]),
            confidence=float(d["confidence"]),
            pinned_model=d["pinned_model"],
            pinned_backend=d["pinned_backend"],
            pinned_at=now - float(d.get("pinned_at_age") or 0.0),
            switched_at=(now - float(d["switched_at_age"])
                         if d.get("switched_at_age") is not None else None),
            expires_at=deadlines[key],
            turns_seen=int(d.get("turns_seen", 0)),
            prefix_tokens=int(d.get("prefix_tokens", 0)),
            observed_cache_hit_rate=d.get("observed_cache_hit_rate"),
            ewma_hits=float(d.get("ewma_hits", 0.0)),
            ewma_total=float(d.get("ewma_total", 0.0)),
            stranded_count=int(d.get("stranded_count", 0)),
            invalidators_hash=d.get("invalidators_hash"),
            last_seen=now - float(d.get("last_seen_age") or 0.0),
            turns_seen_semantics=("recorded" if d.get("turns_seen_semantics") == "recorded"
                                  else "legacy_lookup_baseline"),
        )
        store._sessions[key] = sess


def _dump_health(backends: Any, mono: float) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for bid, h in backends._health.items():
        open_age = mono - h.open_until if h.open_until else 0.0
        out[bid] = {
            "successes": h.successes, "failures": h.failures,
            "consecutive_failures": h.consecutive_failures,
            "ewma_latency_ms": h.ewma_latency_ms,
            "p99_latency_ms": h.p99_latency_ms,
            "open_until_age": open_age,
            # Zero historically meant no deadline. Only distinguish a real
            # deadline exactly at the saved clock; old readers ignore this.
            **({"open_until_set": True} if h.open_until > 0 and open_age == 0 else {}),
            "rate_limited_until_age":
                mono - h.rate_limited_until if h.rate_limited_until else 0.0,
            "last_error": h.last_error,
        }
    return out


def _health_age(value: Any) -> float:
    # Writers use signed finite numbers; missing/null is the old zero default.
    if value is None:
        return 0.0
    if type(value) not in (int, float):
        raise ValueError("invalid health deadline snapshot")
    try:
        age = float(value)
    except OverflowError:
        raise ValueError("invalid health deadline snapshot") from None
    if not math.isfinite(age):
        raise ValueError("invalid health deadline snapshot")
    return age


def _rebase_health_deadline(age: float, now: float, *,
                            circuit: bool, due: bool = False) -> float:
    if age < 0:
        # Negative age means the deadline was still in the future when saved.
        deadline = now - age
        if not math.isfinite(deadline) or deadline <= now:
            raise ValueError("unrepresentable health deadline snapshot")
        return deadline
    if not circuit or (age == 0 and not due):
        return 0.0
    # An elapsed circuit is HALF_OPEN, not closed. Preserve its due phase
    # even when the new monotonic origin is younger than the saved age.
    if now <= 0:
        raise ValueError("cannot represent due circuit at this restore clock")
    deadline = now - age
    return deadline if deadline > 0 else now


def _health_deadlines(data: MappingOrNone, now: float) -> dict[str, tuple[float, float]]:
    """Validate all health ages before any snapshot state is restored."""
    if not math.isfinite(now) or now < 0:
        raise ValueError("invalid health restore clock")
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        raise ValueError("invalid health deadline snapshot")
    deadlines: dict[str, tuple[float, float]] = {}
    for bid, d in data.items():
        if not isinstance(d, Mapping):
            raise ValueError("invalid health deadline snapshot")
        raw_open = d.get("open_until_age")
        open_age = _health_age(raw_open)
        rate_age = _health_age(d.get("rate_limited_until_age"))
        due = "open_until_set" in d
        if due and (d["open_until_set"] is not True
                    or type(raw_open) not in (int, float) or open_age != 0):
            raise ValueError("invalid health deadline snapshot marker")
        deadlines[bid] = (_rebase_health_deadline(open_age, now, circuit=True, due=due),
                          _rebase_health_deadline(rate_age, now, circuit=False))
    return deadlines


def _load_health(backends: Any, data: MappingOrNone,
                 deadlines: Mapping[str, tuple[float, float]]) -> None:
    if not data:
        return
    for bid, d in data.items():
        h = backends.health(bid)  # creates if the backend still exists
        h.successes = int(d.get("successes", 0))
        h.failures = int(d.get("failures", 0))
        h.consecutive_failures = int(d.get("consecutive_failures", 0))
        h.ewma_latency_ms = float(d.get("ewma_latency_ms", 0.0))
        h.p99_latency_ms = float(d.get("p99_latency_ms", 0.0))
        # in_flight and half_open_probes are deliberately NOT restored: the
        # requests they count died with the old process. Restoring them would
        # make a restart look like saturation.
        h.half_open_probes = 0
        h.in_flight = 0
        h.open_until, h.rate_limited_until = deadlines[bid]
        h.last_error = d.get("last_error")


def _dump_fingerprints(fpr: FingerprintRegistry) -> dict[str, Any]:
    return {
        "map": {
            fp: {"workload": sig.workload.value, "source": sig.source.value,
                 "confidence": sig.confidence, "reason": sig.reason}
            for fp, sig in fpr._map.items()
        },
        "seen_by_client": {c: sorted(fps) for c, fps in fpr._seen_by_client.items()},
    }


def _load_fingerprints(fpr: FingerprintRegistry, data: MappingOrNone) -> None:
    if not data:
        return
    from .signals import WorkloadSignal
    for fp, d in (data.get("map") or {}).items():
        fpr._map[fp] = WorkloadSignal(
            WorkloadClass(d["workload"]), WorkloadSource(d["source"]),
            float(d["confidence"]), str(d.get("reason", "")),
        )
    for c, fps in (data.get("seen_by_client") or {}).items():
        fpr._seen_by_client.setdefault(c, set()).update(fps)


def _dump_pairs(pairs: PairRegistry) -> dict[str, Any]:
    return {
        f"{lead}\x1f{side}": {
            "lead_model": lead, "sidekick_model": side,
            "rework_factor": p.rework_factor,
            "lead_overhead_tokens": p.lead_overhead_tokens,
            "sidekick_attempts": p.sidekick_attempts,
            "lead_share": p.lead_share,
            "measured_cost_per_task": p.measured_cost_per_task,
            "measured_score": p.measured_score,
        }
        for (lead, side), p in pairs.profiles.items()
    }


def _load_pairs(pairs: PairRegistry, data: MappingOrNone) -> None:
    if not data:
        return
    for d in data.values():
        pairs.profiles[(d["lead_model"], d["sidekick_model"])] = PairProfile(
            lead_model=d["lead_model"], sidekick_model=d["sidekick_model"],
            rework_factor=float(d.get("rework_factor", 1.0)),
            lead_overhead_tokens=float(d.get("lead_overhead_tokens", 800.0)),
            sidekick_attempts=float(d.get("sidekick_attempts", 1.0)),
            lead_share=float(d.get("lead_share", 0.5)),
            measured_cost_per_task=d.get("measured_cost_per_task"),
            measured_score=d.get("measured_score"),
        )


# --------------------------------------------------------------------------- #
# The snapshot pair
# --------------------------------------------------------------------------- #
def take_snapshot(router: Any) -> dict[str, Any]:
    """Capture every mutable learning state as a JSON-safe dict."""
    now = time.monotonic()
    identity = getattr(router, "identity", DEFAULT_IDENTITY)
    canonical = identity.scheme == CANONICAL_V2
    return {
        "format": CANONICAL_SNAPSHOT_FORMAT if canonical else SNAPSHOT_FORMAT,
        "version": 2 if canonical else SNAPSHOT_VERSION,
        **({"identity_namespace": identity.namespace, "writer_runtime": "python"} if canonical else {}),
        "saved_wall": time.time(),
        "sessions": _dump_sessions(router.sessions, now),
        "backend_health": _dump_health(router.backends, now),
        "fingerprints": _dump_fingerprints(router.resolver.fingerprints),
        "pairs": _dump_pairs(router.pairs),
        "counters": {
            "decisions": router._decisions,
            "cost_usd": router._cost_usd,
            "misroutes": router._misroutes,
            "delegations": router._delegations,
        },
    }


def restore_snapshot(router: Any, snap: Mapping[str, Any]) -> None:
    """Rebase timestamps onto the CURRENT monotonic clock and put state back.

    Unknown models/backends in the snapshot are kept verbatim: registries are
    mutable and a re-deploy may register them a moment later. A session whose
    pinned backend no longer exists simply fails the health check and gets
    migrated by the normal forced-failover path — which is the honest outcome.
    """
    _validate_snapshot_identity(router, snap)
    now = time.monotonic()
    deadlines = _health_deadlines(snap.get("backend_health"), now)
    session_deadlines = _session_deadlines(snap.get("sessions"), now)
    _load_sessions(router.sessions, snap.get("sessions"), now, session_deadlines)
    _load_health(router.backends, snap.get("backend_health"), deadlines)
    _load_fingerprints(router.resolver.fingerprints, snap.get("fingerprints"))
    _load_pairs(router.pairs, snap.get("pairs"))
    counters = snap.get("counters") or {}
    router._decisions = int(counters.get("decisions", router._decisions))
    router._cost_usd = float(counters.get("cost_usd", router._cost_usd))
    router._misroutes = int(counters.get("misroutes", router._misroutes))
    router._delegations = int(counters.get("delegations", router._delegations))


# --------------------------------------------------------------------------- #
# The file-backed store
# --------------------------------------------------------------------------- #
def _validate_snapshot_identity(router: Any, snap: Mapping[str, Any]) -> None:
    identity = getattr(router, "identity", DEFAULT_IDENTITY)
    if identity.scheme == CANONICAL_V2:
        if (snap.get("format") != CANONICAL_SNAPSHOT_FORMAT
                or snap.get("version") != 2
                or snap.get("identity_namespace") != identity.namespace
                or snap.get("writer_runtime") != "python"):
            raise ValueError("canonical-v2 state scheme, namespace or runtime mismatch; use a fresh state path")
    elif (snap.get("format") != SNAPSHOT_FORMAT
          or "identity_namespace" in snap or "writer_runtime" in snap):
        raise ValueError("not an llmrouter state snapshot for legacy-v1; use the original identity scheme")


def _unique_snapshot_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # A duplicate format/namespace/runtime key is ambiguous even when the
    # last value matches. Valid snapshots never contain duplicates.
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate state snapshot key")
        out[key] = value
    return out


def _validate_canonical_snapshot_values(value: Any) -> None:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            item.encode("utf-8", errors="strict")
        elif type(item) in (int, float):
            if not math.isfinite(item):
                raise ValueError("nonfinite state snapshot number")
        elif isinstance(item, dict):
            for key, entry in item.items():
                stack.extend((key, entry))
        elif isinstance(item, list):
            stack.extend(item)


def _decode_snapshot(router: Any, raw: bytes) -> Mapping[str, Any]:
    try:
        # UTF-8 is fatal (never replacement). Reject ambiguous object keys
        # before either scheme can accept a hidden conflicting envelope.
        snap = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_snapshot_object)
        if not isinstance(snap, dict):
            raise ValueError("state snapshot must be an object")
        if getattr(router, "identity", DEFAULT_IDENTITY).scheme == CANONICAL_V2:
            _validate_canonical_snapshot_values(snap)
        return snap
    except (ValueError, OverflowError, RecursionError):
        raise ValueError("invalid state snapshot JSON") from None


class FileStateStore:
    """JSON snapshot on disk. Zero dependencies, atomic writes.

    `autosave_every` bounds write amplification: state is folded in per
    decision, and fsyncing per decision is madness for a hot path. Tune to how
    much learning you can afford to lose a crash (default: 25 decisions ≈ the
    EWMA horizon).
    """

    def __init__(self, path: str, autosave_every: int = 25) -> None:
        self.path = path
        self.autosave_every = max(1, autosave_every)
        self._pending = 0
        self._validated_destination = None

    # ---- the router calls these ---------------------------------------- #
    def attach(self, router: Any) -> bool:
        """Load existing state into the router at construction. Returns whether
        a snapshot was found — the first boot legitimately has none."""
        restored = self.load(router)
        router._state_store = self  # type: ignore[attr-defined]
        return restored

    def tick(self, router: Any) -> None:
        self._pending += 1
        if self._pending >= self.autosave_every:
            self._pending = 0
            self.save(router)

    # ---- explicit I/O --------------------------------------------------- #
    def save(self, router: Any) -> None:
        identity = getattr(router, "identity", DEFAULT_IDENTITY)
        # A direct save without attach/load must not replace a snapshot from
        # a different scheme. The store is exclusively owned by one process.
        destination = (self.path, identity)
        if self._validated_destination != destination:
            if os.path.exists(self.path):
                with open(self.path, "rb") as f:
                    _validate_snapshot_identity(router, _decode_snapshot(router, f.read()))
        snap = take_snapshot(router)
        if identity.scheme == CANONICAL_V2:
            _validate_canonical_snapshot_values(snap)
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, sort_keys=True, allow_nan=identity.scheme != CANONICAL_V2)
        os.replace(tmp, self.path)
        self._validated_destination = destination

    def load(self, router: Any) -> bool:
        if not os.path.exists(self.path):
            return False
        with open(self.path, "rb") as f:
            restore_snapshot(router, _decode_snapshot(router, f.read()))
        self._validated_destination = (self.path, getattr(router, "identity", DEFAULT_IDENTITY))
        return True


__all__ = [
    "SNAPSHOT_FORMAT",
    "FileStateStore",
    "take_snapshot",
    "restore_snapshot",
]
