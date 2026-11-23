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

Zero dependencies; a single append handle, flushed per line, guarded by a lock
for the threaded sidecar. The one rule that shapes the API: **observability
must never break routing.** A failing sink degrades to one stderr warning and
then silence — a full disk slows you down, it does not take the hot path down.

Traces contain prompt text (the first user turn) — that is what makes them
replayable as training data. Point the sink somewhere with sane permissions.
"""
from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol

TRACE_FORMAT = "llmrouter-trace-v1"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class TraceSink:
    """Append-only JSONL event log. One process, one file, one handle."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._fh: Any = None
        self._disabled = False
        self._warned = False

    def _handle(self) -> Any:
        if self._fh is None:
            self._fh = open(self.path, "a", encoding="utf-8")
        return self._fh

    def write(self, event: str, fields: Mapping[str, Any]) -> None:
        """Append one event. Never raises — a broken sink is not a routing
        problem. After the first write failure the sink disables itself with a
        single warning (retrying per-call would add latency to every decide)."""
        if self._disabled:
            return
        row = {"schema": TRACE_FORMAT, "ts": _now_iso(), "event": event}
        row.update(fields)
        line = json.dumps(row, sort_keys=True, default=str)
        try:
            with self._lock:
                fh = self._handle()
                fh.write(line + "\n")
                fh.flush()
        except OSError as exc:
            self._disable(f"trace sink {self.path!r} failed ({exc}); tracing disabled")

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                finally:
                    self._fh = None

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
                 cost_usd: float | None) -> dict[str, Any]:
    """The `usage` event body: provider counters plus the cost priced off the
    card (`cost_usd=None` when no card is registered for the model)."""
    return {
        "session_key": session_key,
        "model_id": model_id,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "cost_usd": cost_usd,
    }


__all__ = ["TRACE_FORMAT", "TraceSink", "decision_fields", "usage_fields"]
