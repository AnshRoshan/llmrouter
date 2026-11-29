"""The decision trace: observability and training data in one append-only file.

Every decision the router makes is already computable and auditable in memory
(`Decision.explain`, `stats()`); what was missing is *persistence* — the flight
recorder. A trace is a JSONL file where each line is one event with a
discriminator, so one stream carries the whole loop:

    decision  a decide() completed: what was picked, by which policy, why
    usage     provider counters arrived (acomplete(), note_usage, sidecar)
    feedback  a human/eval judgement (report_feedback), in the EXACT row format
              `llmrouter train` consumes — see learning.py's feedback schema

Because feedback rows are stored verbatim in training format, the same file is
both the audit log and the training corpus: `llmrouter train --data trace.jsonl`
works directly (load_feedback skips rows it does not own).

Zero dependencies. The one rule that shapes the API: **observability must never
break routing.** A failing sink degrades to one stderr warning and then
silence — a full disk slows you down, it does not take the hot path down.

STORAGE. Raw JSONL is verbose (~1 KB per turn, prompt text dominating) but its
repeated keys compress 8–12x, so the sink rotates size-based and gzips every
closed segment (`trace.1.jsonl.gz` … `trace.N.jsonl.gz`, oldest dropped). That
beats CSV on effective bytes per event while keeping the nested event schema —
CSV is an export format (`llmrouter trace export`), not the storage format.

Traces contain prompt text (that is what makes them replayable as training
data) unless `redact=True`, which replaces text with a sha256 prefix — privacy
at the cost of trainability. Point the sink somewhere with sane permissions.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol

TRACE_FORMAT = "llmrouter-trace-v1"

#: Rotate the active segment past this size (the .gz history carries the rest).
DEFAULT_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_FILES = 10


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _segment(path: str, i: int) -> str:
    """Segment filename: `trace.jsonl` -> `trace.1.jsonl.gz`. For paths
    without the .jsonl suffix: `app.log` -> `app.log.1.gz`."""
    if path.endswith(".jsonl"):
        return f"{path[:-len('.jsonl')]}.{i}.jsonl.gz"
    return f"{path}.{i}.gz"


class TraceSink:
    """Append-only JSONL event log with size-based rotation and gzip history.

    One process, one active handle. Sampling applies to `decision` events only
    (usage/feedback are always recorded — they are the bill and the judgement).
    """

    def __init__(self, path: str,
                 max_bytes: int = DEFAULT_MAX_BYTES,
                 max_files: int = DEFAULT_MAX_FILES,
                 sample_rate: int = 1,
                 redact: bool = False) -> None:
        self.path = path
        self.max_bytes = max(1024, int(max_bytes))
        self.max_files = max(1, int(max_files))
        self.sample_rate = max(1, int(sample_rate))
        self.redact = bool(redact)
        self._lock = threading.Lock()
        self._fh: Any = None
        self._bytes = 0
        self._seen_decisions = 0
        self._pending: dict[str, Any] = {}
        self._disabled = False
        self._warned = False

    # ---- writing --------------------------------------------------------- #
    def _handle(self) -> Any:
        if self._fh is None:
            self._fh = open(self.path, "a", encoding="utf-8")
            self._bytes = os.path.getsize(self.path) if os.path.exists(self.path) else 0
        return self._fh

    def annotate(self, **fields: Any) -> None:
        """Merge `fields` into the NEXT event written (e.g. the sidecar tags a
        gateway `request_id` onto the decision it is about to cause). Call it
        immediately before the write it applies to — under the sidecar's decide
        lock the pairing is exact."""
        self._pending.update(fields)

    def write(self, event: str, fields: Mapping[str, Any]) -> None:
        """Append one event. Never raises — a broken sink is not a routing
        problem. After the first write failure the sink disables itself with a
        single warning (retrying per-call would add latency to every decide)."""
        if self._disabled:
            return
        if event == "decision" and self.sample_rate > 1:
            self._seen_decisions += 1
            if (self._seen_decisions - 1) % self.sample_rate != 0:
                return
        row: dict[str, Any] = {"schema": TRACE_FORMAT, "ts": _now_iso(),
                               "event": event}
        if self._pending:
            row.update(self._pending)
            self._pending.clear()
        row.update(fields)
        if self.redact and "text" in row:
            row["text"] = hashlib.sha256(
                str(row["text"]).encode("utf-8")).hexdigest()[:16]
        line = json.dumps(row, sort_keys=True, default=str)
        try:
            with self._lock:
                if self._bytes >= self.max_bytes:
                    self._rotate_locked()
                fh = self._handle()
                fh.write(line + "\n")
                fh.flush()
                self._bytes += len(line) + 1
        except OSError as exc:
            self._disable(f"trace sink {self.path!r} failed ({exc}); tracing disabled")

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                finally:
                    self._fh = None

    # ---- rotation -------------------------------------------------------- #
    def _rotate_locked(self) -> None:
        """Close the active segment, gzip it into slot 1, shift the history.
        `os.replace` both moves and overwrites, so the oldest segment past
        `max_files` is dropped by the shift itself."""
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        self._bytes = 0
        if not os.path.exists(self.path) or os.path.getsize(self.path) == 0:
            return
        for i in range(self.max_files - 1, 0, -1):
            src, dst = _segment(self.path, i), _segment(self.path, i + 1)
            if os.path.exists(src):
                os.replace(src, dst)
        tmp = _segment(self.path, 1) + ".tmp"
        with open(self.path, "rb") as fsrc, gzip.open(tmp, "wb") as fdst:
            shutil.copyfileobj(fsrc, fdst)
        os.replace(tmp, _segment(self.path, 1))
        os.remove(self.path)

    def _disable(self, message: str) -> None:
        self._disabled = True
        self.close()
        if not self._warned:
            self._warned = True
            print(f"llmrouter: {message}", file=sys.stderr)


class Traceable(Protocol):
    """Anything the Router can emit to; TraceSink is the bundled impl."""

    def write(self, event: str, fields: Mapping[str, Any]) -> None: ...


def decision_fields(req: Any, decision: Any) -> dict[str, Any]:
    """The `decision` event body, built from objects both runtimes share.

    Field names mirror Decision.to_payload (snake_case wire format) so a trace
    written by the Python sidecar parses identically to one from the TS sidecar.
    """
    picked = decision.candidates[0] if decision.candidates else None
    return {
        "model_id": decision.model_id,
        "backend_id": decision.backend_id,
        "workload": decision.workload.value,
        "workload_source": decision.workload_source.value,
        "workload_confidence": decision.workload_confidence,
        "sticky_key": decision.sticky_key,
        "session_key": decision.session_key,
        "is_first_turn": decision.is_first_turn,
        "reused_session": decision.reused_session,
        "switched": decision.switched,
        "stranded": decision.stranded,
        "ttl_by_segment": {k.value: v for k, v in decision.ttl_by_segment.items()},
        "picked": {
            "score": picked.score,
            "quality": picked.quality,
            "cost_usd": picked.cost_usd,
            "latency_ms": picked.latency_ms,
            "affinity": picked.affinity,
        } if picked else None,
        "n_candidates": len(decision.candidates),
        "reasons": list(decision.reasons),
        "text": req.first_user_text(),
        "turn_index": req.turn_index,
        "client_id": req.client_id,
    }


def usage_fields(session_key: str, model_id: str, usage: Any,
                 cost_usd: float | None,
                 latency_ms: float | None = None) -> dict[str, Any]:
    """The `usage` event body: provider counters, cost priced off the card
    (`cost_usd=None` when no card is registered), and the MEASURED wall-clock
    latency when the execution layer knows it (`None` for decide-only callers).
    """
    return {
        "session_key": session_key,
        "model_id": model_id,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "cost_usd": cost_usd,
        "latency_ms": latency_ms,
    }


__all__ = [
    "TRACE_FORMAT", "DEFAULT_MAX_BYTES", "DEFAULT_MAX_FILES",
    "TraceSink", "decision_fields", "usage_fields",
]
