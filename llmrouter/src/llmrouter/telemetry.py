"""Process-local modeled usage coverage, never a gateway invoice.

Kept separate from durable routing state and the legacy cumulative cost
counter: an old snapshot contains no evidence of how many rows were priced.
"""
from __future__ import annotations

import math
import threading
from typing import Any


class LiveCostEstimate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._usage_rows = 0
        self._priced_rows = 0
        self._subtotal = 0.0

    def record(self, price: float | None) -> float | None:
        """Record one usage report. Return its modeled price only if usable."""
        with self._lock:
            self._usage_rows += 1
            if (price is None or not math.isfinite(price) or price < 0
                    or not math.isfinite(self._subtotal + price)):
                return None
            self._subtotal += price
            self._priced_rows += 1
            return price

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            available = self._priced_rows > 0
            return {
                "scope": "process_local_usage_reports",
                "subtotal_usd": self._subtotal if available else None,
                "usage_rows": self._usage_rows,
                "priced_rows": self._priced_rows,
                "unpriced_rows": self._usage_rows - self._priced_rows,
                "available": available,
                "complete": available and self._priced_rows == self._usage_rows,
            }
