"""Train a portable v2 checkpoint and exercise both actual CLIs/sidecars.

The shared fixture is synthetic; this gate compares routing and quality scores
for those inputs. Existing modeled prompt-cost estimates can differ across
runtimes (see docs/portable-quality.md), and neither quality nor cost estimates
establish real-provider outcomes. No provider keys or calls are needed.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile

from sidecar_http_parity import ROOT, call, launch

FIXTURE = ROOT / "llmrouter/tests/fixtures/quality-features.json"
TRAINED_HEADS = {"gpt-mini-class": .75, "gpt-frontier-class": .25}


def train(cases: list[dict], folder: Path) -> Path:
    feedback = folder / "feedback.jsonl"
    checkpoint = folder / "portable.json"
    # Moderate, deterministic labels/SGD rather than forcing all trained
    # candidate quality values to clamp to zero or one.
    rows = [{**case["request"], "model": model, "outcome": outcome}
            for case in cases for _ in range(4)
            for model, outcome in TRAINED_HEADS.items()]
    feedback.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    result = subprocess.run([sys.executable, "-m", "llmrouter", "train", "--portable",
                             "--data", str(feedback), "--out", str(checkpoint),
                             "--epochs", "2", "--lr", "0.05", "--holdout", "0", "--seed", "13"],
                            cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, (result.returncode, result.stderr)
    model = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert model["format"] == "llmrouter-quality-v2"
    assert set(model["heads"]) == TRAINED_HEADS.keys()
    assert all(any(abs(w) > 1e-12 for w in head["weights"]) for head in model["heads"].values())
    return checkpoint


def decisions(runtime: str, cases: list[dict], checkpoint: Path | None) -> list:
    extra = ("--quality-model", str(checkpoint)) if checkpoint is not None else ()
    result = []
    with launch(runtime, None, None, extra=extra) as base:
        for i, case in enumerate(cases):
            code, d, _ = call(base, "/decide", {**case["request"], "session_id": f"portable-quality-{i}"})
            assert code == 200, (runtime, case["label"], code, d)
            qualities = {(c["model_id"], c["backend_id"]): c["quality"] for c in d["candidates"]}
            pair = (d["model_id"], d["backend_id"])
            assert pair in qualities, (runtime, case["label"], pair)
            assert all(math.isfinite(q) and 0 <= q <= 1 for q in qualities.values())
            result.append((pair, d["workload"], qualities))
    return result


def checked_eval(runtime: str, command: list[str], cases_file: Path, checkpoint: Path, count: int) -> dict:
    p = subprocess.run(command + ["eval", "--data", str(cases_file), "--quality-model", str(checkpoint), "--json"],
                       cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, (runtime, p.returncode, p.stderr)
    report = json.loads(p.stdout)
    assert report["schema"] == "llmrouter-eval-v1"
    assert report["cases"] == report["routed"] == count
    # The base estimator's compact JSON text lengths and wall-clock timings
    # are independent of the portable learned-quality contract.
    for key in ("decision_p50_ms", "decision_p95_ms", "est_cost_usd",
                "est_cost_frontier_baseline_usd", "savings_vs_frontier_pct"):
        report.pop(key, None)
    return report


def main() -> None:
    cases = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
    assert cases
    with tempfile.TemporaryDirectory(prefix="llmrouter-portable-quality-") as tmp:
        folder = Path(tmp)
        checkpoint = train(cases, folder)
        # Compare to untrained priors, not just runtimes to each other: a gate
        # that silently ignored a checkpoint could otherwise pass.
        prior = decisions("python", cases, None)
        py = decisions("python", cases, checkpoint)
        js = decisions("node", cases, checkpoint)
        changed = False
        for case, before, p, j in zip(cases, prior, py, js):
            pair, workload, qualities = p
            assert (pair, workload) == j[:2], (case["label"], p[:2], j[:2])
            assert qualities.keys() == j[2].keys(), (case["label"], qualities.keys(), j[2].keys())
            for candidate, q in qualities.items():
                assert math.isclose(q, j[2][candidate], rel_tol=0, abs_tol=1e-12), (case["label"], candidate, q, j[2][candidate])
                if candidate[0] in TRAINED_HEADS and candidate in before[2]:
                    changed |= 0 < q < 1 and not math.isclose(q, before[2][candidate], rel_tol=0, abs_tol=1e-12)
        assert changed, "trained checkpoint did not affect any non-clamped candidate quality"
        cases_file = folder / "cases.jsonl"
        cases_file.write_text("\n".join(json.dumps(case["request"]) for case in cases) + "\n", encoding="utf-8")
        python_report = checked_eval("python", [sys.executable, "-m", "llmrouter"], cases_file, checkpoint, len(cases))
        node_report = checked_eval("node", ["node", str(ROOT / "npm/llmrouter/dist/cli.js")], cases_file, checkpoint, len(cases))
        assert python_report == node_report, (python_report, node_report)
    print(f"Portable quality v2: Python-trained checkpoint, both actual CLI eval reports (non-cost/non-latency), "
          f"and identical route/candidate learned quality on {len(cases)} shared loopback sidecar inputs PASS")


if __name__ == "__main__":
    main()
