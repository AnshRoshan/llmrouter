"""Time pure routing decisions on synthetic fleets. No provider, network or key.

The Node twin is benchmark.mjs. Both read workload.json and print the same rows.
"""
import argparse
import json
import platform
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))

from llmrouter import Message, Router, RoutingRequest, WorkloadResolver  # noqa: E402
from llmrouter.fleet_config import parse_fleet  # noqa: E402

WORKLOADS = ("agent", "chat", "rag", "batch", "code", "vision", "unknown")
MAX_DECISIONS = 10000  # per row, as in benchmark.mjs


def fleet(work, pairs):
    """`pairs` eligible pairs: every model on every backend."""
    models = [
        {**work["model"], "model_id": f"synthetic/model-{i:03d}", "input_per_mtok": 1 + i % 7,
         "quality_prior": {name: 0.5 + i % 9 / 20 for name in WORKLOADS}}
        for i in range(pairs // len(work["backends"]))
    ]
    ids = [model["model_id"] for model in models]
    return parse_fleet({
        "schema": "llmrouter-fleet-v1", "models": models,
        "backends": [{"backend_id": name, "models": ids, "deployment": "api", "priority": i}
                     for i, name in enumerate(work["backends"])],
    })


def measure(work, case, pairs, mode, iterations, warmup):
    prices, backends = fleet(work, pairs)
    router = Router(prices=prices, backends=backends, resolver=WorkloadResolver())
    request = RoutingRequest(
        messages=tuple(Message(m["role"], m["text"] * m["repeat"]) for m in work["prompts"][case]),
        session_id="synthetic-session")
    if mode == "warm":
        router.note_decision(request, router.decide(request))

        def decide():
            return router.decide(request)
    else:
        def decide():
            return router.engine.decide(request, stateless=True)

    for _ in range(warmup):
        decide()
    samples = []
    for _ in range(iterations):
        start = time.perf_counter_ns()
        decision = decide()
        samples.append((time.perf_counter_ns() - start) / 1e6)
    samples.sort()
    if len(decision.candidates) != pairs or decision.reused_session != (mode == "warm"):
        raise RuntimeError(f"{case}/{pairs}/{mode}: the workload does not exercise this case")
    return {
        "case": case, "eligible_pairs": pairs, "mode": mode,
        "chosen_pair": [decision.model_id, decision.backend_id],
        "decision_p50_ms": round(statistics.median(samples), 4),
        "decision_p95_ms": round(samples[(95 * iterations + 99) // 100 - 1], 4),  # nearest rank
    }


def count(text):
    value = int(text) if text.isascii() and text.isdigit() and len(text) < 10 else 0
    if not 1 <= value <= MAX_DECISIONS:
        raise argparse.ArgumentTypeError(f"must be a whole number from 1 to {MAX_DECISIONS}")
    return value


def main(argv=None):
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--iterations", type=count, default=500,
                      help=f"timed decisions per row, 1 to {MAX_DECISIONS} (default 500)")
    args.add_argument("--warmup", type=count, default=50,
                      help=f"untimed decisions before them, 1 to {MAX_DECISIONS} (default 50)")
    args.add_argument("--json", action="store_true", help="print the report as JSON")
    opt = args.parse_args(argv)
    work = json.loads((HERE / "workload.json").read_text(encoding="utf-8"))
    report = {
        "schema": "llmrouter-routing-benchmark-v1", "evidence": work["evidence"],
        "runtime": f"{platform.python_implementation()} {platform.python_version()}",
        "platform": f"{platform.system()} {platform.machine()}",
        "iterations": opt.iterations, "warmup": opt.warmup,
        "rows": [measure(work, case, pairs, mode, opt.iterations, opt.warmup)
                 for case in work["prompts"] for pairs in work["eligible_pairs"]
                 for mode in ("cold", "warm")],
    }
    if opt.json:
        print(json.dumps(report, indent=2))
        return 0
    print(f"{report['runtime']}, {report['platform']}; {opt.iterations} synthetic decisions per row")
    print("case  | pairs | mode | p50 ms   | p95 ms   | chosen pair")
    for row in report["rows"]:
        print(f"{row['case']:<5} | {row['eligible_pairs']:>5} | {row['mode']} | "
              f"{row['decision_p50_ms']:>8.4f} | {row['decision_p95_ms']:>8.4f} | {'@'.join(row['chosen_pair'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
