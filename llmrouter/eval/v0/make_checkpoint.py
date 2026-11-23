"""Generates the learned-suite's quality checkpoint, deterministically.

    cd llmrouter && python eval/v0/make_checkpoint.py

The checkpoint is COMMITTED (quality-checkpoint.json) so the learned eval suite
runs without this step; the script exists for provenance — anyone can reproduce
the artifact byte-for-byte (fixed seed, fixed data, stdlib SGD).

Feedback recipe: the parity harness's synthetic tie set — for 12 near-identical
chat questions, claude-haiku-class wins and gpt-mini-class loses. Two logistic
heads, one per model, ~24 samples each. This teaches the router a *preference
within the weak tier*, nothing about frontier models (they keep their priors),
which is exactly what the learned suite asserts: preference shifts picks INSIDE
a tier, calibrated on feedback — not made-up quality for models we never tested.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from llmrouter.learning import (  # noqa: E402
    FeedbackSample,
    extract_features,
    train_heads,
)
from llmrouter.types import Message, RoutingRequest, WorkloadClass  # noqa: E402

HERE = Path(__file__).resolve().parent


def main() -> None:
    samples: list[FeedbackSample] = []
    for i in range(12):
        req = RoutingRequest(
            messages=(Message("user", f"tie question {i}"),),
            workload=WorkloadClass.CHAT,
        )
        x = extract_features(req, WorkloadClass.CHAT)
        samples.append(FeedbackSample(x, "claude-haiku-class", 1.0))
        samples.append(FeedbackSample(x, "gpt-mini-class", 0.0))
    checkpoint, reports = train_heads(samples, epochs=120)
    for r in reports:
        print(f"{r.model_id}: n={r.samples} train_acc={r.train_accuracy:.3f}")
    out = HERE / "quality-checkpoint.json"
    out.write_text(checkpoint.to_json() + "\n", encoding="utf-8")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
