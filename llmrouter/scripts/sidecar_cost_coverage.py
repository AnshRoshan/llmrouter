"""Black-box cost coverage checks against both real CLI sidecars.

No provider calls; all usage is synthetic. Run after building the Node package.
"""
from __future__ import annotations

import json
import math
import tempfile
import urllib.request
from pathlib import Path

from sidecar_http_parity import TOKEN, call, launch, row


def _text(base: str, path: str) -> str:
    req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=5) as response:
        return response.read().decode("utf-8")


def assert_view(base: str, reports: int, priced: int,
                subtotal: float | None) -> dict:
    status, stats, _ = call(base, "/stats")
    assert status == 200
    estimate = stats["cost_estimate"]
    assert estimate["scope"] == "process_local_usage_reports"
    assert estimate["usage_rows"] == reports
    assert estimate["priced_rows"] == priced
    assert estimate["unpriced_rows"] == reports - priced
    assert estimate["available"] is (priced > 0)
    assert estimate["complete"] is (priced > 0 and reports == priced)
    if subtotal is None:
        assert estimate["subtotal_usd"] is None
    else:
        assert math.isclose(estimate["subtotal_usd"], subtotal, abs_tol=1e-12)
    assert isinstance(stats["estimated_cost_usd"], (float, int))
    samples = dict(line.rsplit(" ", 1) for line in _text(base, "/metrics").splitlines()
                   if line and not line.startswith("#"))
    for key, count in (
        ("llmrouter_cost_estimate_available", int(priced > 0)),
        ("llmrouter_cost_estimate_complete", int(priced > 0 and priced == reports)),
        ("llmrouter_cost_usage_rows_total", reports),
        ("llmrouter_cost_priced_rows_total", priced),
        ("llmrouter_cost_unpriced_rows_total", reports - priced),
    ):
        assert float(samples[key]) == count, (key, samples)
    if subtotal is None:
        assert "llmrouter_cost_usd_total" not in samples
    else:
        assert math.isclose(float(samples["llmrouter_cost_usd_total"]), subtotal,
                            abs_tol=1e-12)
    html = _text(base, "/ui")
    assert f"{priced}/{reports} usage reports priced" in html
    assert "not billed cost" in html
    if subtotal is None:
        assert "estimated cost subtotal</div><div class='v acc'>unknown" in html
    elif subtotal == 0:
        assert "estimated cost subtotal</div><div class='v acc'>$0.000000" in html
    return stats


def scenario(runtime: str, folder: Path) -> None:
    state = folder / f"{runtime}-state.json"
    # No trace configured: pricing coverage must be independent of JSONL.
    with launch(runtime, state, None) as base:
        assert_view(base, 0, 0, None)
        assert call(base, "/decide", row("known"))[0] == 200
        assert_view(base, 0, 0, None)
        # Explicit zero counters, previously pinned, known model and backend.
        assert call(base, "/decide", row("known", turn=2, usage={
            "input_tokens": 0, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
        }))[0] == 200
        assert_view(base, 1, 1, 0.0)

        # A report for a nonexistent prior session is unpriced; no execution
        # is inferred just because the current request will pin a new session.
        assert call(base, "/decide", row("unknown", usage={"input_tokens": 99}))[0] == 200
        assert_view(base, 2, 1, 0.0)
        # Disjoint inputs/reads, implicit-cache misses for learning only.
        assert call(base, "/decide", row("known", turn=3, usage={
            "input_tokens": 80, "output_tokens": 12,
            "cache_read_tokens": 20, "cache_miss_tokens": 80,
        }))[0] == 200
        subtotal = (80 * .75 + 20 * .075 + 12 * 3) / 1e6
        assert_view(base, 3, 2, subtotal)
        # A report containing only non-billed cache-learning counters does not
        # falsely add a priced zero row.
        assert call(base, "/decide", row("known", turn=4,
                    usage={"cache_miss_tokens": 100}))[0] == 200
        assert_view(base, 4, 2, subtotal)
        # Previous pinned pair excluded by current exact-pair authorization:
        # do not price or learn that prior usage in legacy v1.
        claude = {"allowed_pairs": [{
            "model_id": "claude-haiku-class", "backend_id": "anthropic",
        }]}
        assert call(base, "/decide", row("known", turn=5, constraints=claude,
                    usage={"input_tokens": 10_000}))[0] == 200
        assert_view(base, 5, 2, subtotal)

        # Billing normalization includes explicit write tier subsets, but not
        # miss metadata, and prices the prior pair (Claude) before scoring.
        assert call(base, "/decide", row("known", turn=6, constraints=claude,
                    usage={"input_tokens": 100, "output_tokens": 5,
                           "cache_read_tokens": 200, "cache_write_tokens": 100,
                           "cache_write_1h_tokens": 40,
                           "cache_miss_tokens": 500}))[0] == 200
        subtotal += (100 + 200 * .1 + 60 * 1.25 + 40 * 2 + 5 * 5) / 1e6
        assert_view(base, 6, 3, subtotal)

        before = state.read_bytes()
        assert call(base, "/decide", {"requests": [
            row("known", turn=7, constraints=claude, usage={"input_tokens": 100}),
            row("bad", usage={"input_tokens": -1}),
        ]})[0] == 400
        assert state.read_bytes() == before
        assert_view(base, 6, 3, subtotal)
        assert call(base, "/decide", row("restore"))[0] == 200
        previous_legacy = assert_view(base, 6, 3, subtotal)["estimated_cost_usd"]
        assert previous_legacy > 0

    # State continues to route previous pins, but the legacy restored
    # cost counter does not create historical priced rows.
    with launch(runtime, state, None) as base:
        restored = assert_view(base, 0, 0, None)
        if runtime == "python":
            assert restored["estimated_cost_usd"] == previous_legacy
        else:
            assert restored["estimated_cost_usd"] == 0
        status, decision, _ = call(base, "/decide", row("restore", turn=2,
            usage={"input_tokens": 100}))
        assert status == 200 and decision["reused_session"] is True
        assert_view(base, 1, 1, 100 * .75 / 1e6)

    # With tracing, the same normalized price is written and accumulated.
    trace = folder / f"{runtime}-cost-trace.jsonl"
    with launch(runtime, folder / f"{runtime}-trace-state.json", trace) as base:
        assert call(base, "/decide", row("trace-session"))[0] == 200
        status, _, _ = call(base, "/decide", row("trace-session", turn=2,
            observed_usage={"cache_read_tokens": 20, "input_tokens": 80, "output_tokens": 12}))
        assert status == 200
        expected = (80 * .75 + 20 * .075 + 12 * 3) / 1e6
        assert_view(base, 1, 1, expected)
        assert call(base, "/decide", row("trace-session", turn=3,
                    usage={"cache_miss_tokens": 100}))[0] == 200
        assert_view(base, 2, 1, expected)
    usage = [event for line in trace.read_text().splitlines()
             if (event := json.loads(line))["event"] == "usage"]
    assert len(usage) == 2
    assert math.isclose(usage[0]["cost_usd"], expected, abs_tol=1e-12)
    assert usage[1]["cost_usd"] is None


def pair_tariff_scenario(runtime: str, folder: Path) -> None:
    """Opt-in configured deployment quotes must not price legacy feedback."""
    fleet = Path(__file__).resolve().parents[2] / "docs" / "fleet-config.v2.example.json"
    trace = folder / f"{runtime}-pair-tariff-trace.jsonl"
    with launch(runtime, None, trace, extra=("--fleet-config", str(fleet))) as base:
        assert_view(base, 0, 0, None)
        for backend, expected in (("cloud-region-a", .00101), ("cloud-region-b", .004002)):
            payload = {
                "messages": [{"role": "user", "content": "xxxx"}],
                "workload": "chat", "session_id": backend,
                "constraints": {"allowed_pairs": [{
                    "model_id": "example/cloud-large", "backend_id": backend,
                }]},
            }
            status, first, _ = call(base, "/decide", payload)
            assert status == 200 and first["backend_id"] == backend
            assert len(first["candidates"]) == 1
            candidate = first["candidates"][0]
            assert math.isclose(candidate["cost_usd"], expected, abs_tol=1e-12)
            assert "price_source=pair_tariff" in candidate["reasons"]
            payload["observed_usage"] = {
                "input_tokens": 1000, "output_tokens": 500,
                "cache_read_tokens": 100, "cache_write_tokens": 10,
            }
            status, second, _ = call(base, "/decide", payload)
            assert status == 200 and second["backend_id"] == backend
        assert_view(base, 2, 0, None)
    usage = [event for line in trace.read_text().splitlines()
             if (event := json.loads(line))["event"] == "usage"]
    assert len(usage) == 2 and all(e["cost_usd"] is None for e in usage)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="llmrouter-cost-coverage-") as temp:
        for runtime in ("python", "node"):
            scenario(runtime, Path(temp))
            pair_tariff_scenario(runtime, Path(temp))
            print(f"{runtime}: LIVE COST COVERAGE OK (CLI, state restore, trace on/off, explicit pair tariffs)")


if __name__ == "__main__":
    main()
