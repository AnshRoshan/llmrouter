"""Trusted in-process, request-bound latency enrichment; not authentication."""
from __future__ import annotations

from itertools import islice
from math import floor, isfinite
import re
from types import MappingProxyType
from typing import Mapping, TypedDict

MAX_PAIRS = 16
MAX_MS = (1 << 53) - 1
MAX_WINDOW_MS = 60_000
MAX_SAMPLES = 1_000_000
MAX_LATENCY_MS = 3_600_000
METRIC = "successful_completed_exact_pair_attempt_p50_ms"


class LatencyContext(TypedDict):
    # Private coordinator key, supplied separately from the observation.
    session_key: str
    scope_ref: str
    frame_ref: str
    source_ref: str
    source_epoch: str
    cohort_ref: str
    max_age_ms: int
    max_window_ms: int
    min_samples: int


class PairLatencyRow(TypedDict):
    model_id: str
    backend_id: str
    sample_count: int
    p50_ms: int | None


class PairLatencySnapshot(TypedDict):
    version: int
    metric: str
    scope_ref: str
    frame_ref: str
    source_ref: str
    source_epoch: str
    cohort_ref: str
    window_start_ms: int
    window_end_ms: int
    accepted_at_ms: int
    rows: list[PairLatencyRow]


_BINDINGS = ("scope_ref", "frame_ref", "source_ref", "source_epoch", "cohort_ref")
_CONTEXT = frozenset((*_BINDINGS, "session_key", "max_age_ms", "max_window_ms", "min_samples"))
_SNAPSHOT = frozenset((*_BINDINGS, "version", "metric", "window_start_ms",
                       "window_end_ms", "accepted_at_ms", "rows"))
_ROW = frozenset(("model_id", "backend_id", "sample_count", "p50_ms"))
_HEX = re.compile(r"[0-9a-f]{64}", re.ASCII)
_LABEL = re.compile(r"[A-Za-z0-9._:-]{1,64}", re.ASCII)


def _bad() -> ValueError:
    # No arbitrary source, scope, pair or frame IDs in errors.
    return ValueError("invalid trusted latency snapshot or context")


def _obj(value, fields):
    if type(value) is not dict:
        raise _bad()
    # Copy at most the permitted field count + 1 before validation.
    try:
        items = tuple(islice(value.items(), len(fields) + 1))
    except RuntimeError:
        raise _bad() from None
    if len(items) != len(fields) or any(type(k) is not str for k, _ in items):
        raise _bad()
    copy = dict(items)
    if copy.keys() != fields:
        raise _bad()
    return copy


def _int(value, lo, hi):
    if type(value) is not int or not lo <= value <= hi:
        raise _bad()
    return value


def _bound_labels(context):
    for name in _BINDINGS:
        value = context[name]
        pattern = _HEX if name in ("scope_ref", "frame_ref") else _LABEL
        if type(value) is not str or len(value) > 64 or pattern.fullmatch(value) is None:
            raise _bad()


def _pair_id(value) -> bool:
    return (type(value) is str and 1 <= len(value) <= 256
            and not any(0xD800 <= ord(ch) <= 0xDFFF for ch in value))


def resolve_pair_latencies(
    context: LatencyContext,
    signals: PairLatencySnapshot | None,
    allowed_pairs: frozenset[tuple[str, str]],
    session_key: str,
    now: float,
) -> Mapping[tuple[str, str], int] | None:
    """Return a private immutable exact-pair map, or whole-cohort baseline.

    Caller has independently validated request/fleet membership. Host clock
    is the same seconds domain as detached session/health scoring; convert
    to integer ms only for comparing evidence ages. The snapshot does not
    provide either authorization or clock. This SDK seam is for trusted local
    callers, never a parser for a client request.
    """
    ctx = _obj(context, _CONTEXT)
    _bound_labels(ctx)
    if type(ctx["session_key"]) is not str or ctx["session_key"] != session_key:
        raise _bad()
    max_age = _int(ctx["max_age_ms"], 1, MAX_WINDOW_MS)
    max_window = _int(ctx["max_window_ms"], 1, MAX_WINDOW_MS)
    min_samples = _int(ctx["min_samples"], 1, MAX_SAMPLES)
    if (type(now) not in (int, float) or not 0 <= now <= MAX_MS / 1000
            or not isfinite(now)):
        raise _bad()
    now_ms = floor(now * 1000)
    if now_ms > MAX_MS or not allowed_pairs:
        raise _bad()
    if signals is None:
        return None
    snap = _obj(signals, _SNAPSHOT)
    _bound_labels(snap)
    if (type(snap["version"]) is not int or snap["version"] != 1
            or type(snap["metric"]) is not str or snap["metric"] != METRIC
            or any(snap[k] != ctx[k] for k in _BINDINGS)):
        raise _bad()
    start = _int(snap["window_start_ms"], 0, now_ms)
    end = _int(snap["window_end_ms"], start + 1, now_ms)
    _int(snap["accepted_at_ms"], end, now_ms)
    if end - start > max_window:
        raise _bad()
    # Acceptance can be late; it does not reset sample/window age.
    rows = snap["rows"]
    if type(rows) is not list:
        raise _bad()
    copied_rows = rows[:MAX_PAIRS + 1]
    if len(copied_rows) > MAX_PAIRS:
        raise _bad()
    seen: set[tuple[str, str]] = set()
    measured: dict[tuple[str, str], int] = {}
    for raw in copied_rows:
        row = _obj(raw, _ROW)
        model, backend = row["model_id"], row["backend_id"]
        if not _pair_id(model) or not _pair_id(backend):
            raise _bad()
        pair = (model, backend)
        if pair not in allowed_pairs or pair in seen:
            raise _bad()
        seen.add(pair)
        count = _int(row["sample_count"], 0, MAX_SAMPLES)
        p50 = row["p50_ms"]
        if p50 is not None:
            value = _int(p50, 0, MAX_LATENCY_MS)
            if count == 0:
                raise _bad()
            if count >= min_samples:
                measured[pair] = value
    # Validate every supplied row even for stale/partial/over-cap cohorts.
    # Never use measured latency for some routes and static priors for others.
    if (now_ms - end >= max_age or len(allowed_pairs) > MAX_PAIRS
            or measured.keys() != allowed_pairs):
        return None
    return MappingProxyType(measured)
