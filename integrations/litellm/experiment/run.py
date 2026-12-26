"""Matched synthetic LiteLLM SDK routing experiment, using only loopback fixtures."""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
INTEGRATION = HERE.parent
GATEWAY_EVAL = ROOT / "llmrouter" / "eval" / "gateway"
sys.path.insert(0, str(INTEGRATION))
sys.path.insert(0, str(INTEGRATION / "tests"))
sys.path.insert(0, str(GATEWAY_EVAL))
sys.path.insert(0, str(ROOT / "llmrouter" / "src"))

from llmrouter import __version__ as CORE_VERSION
from local_mock import FLEET_PATH, MOCK_KEY, LocalProvider, SidecarProcess
from report import SCHEMA, read_jsonl, report

PIN = "1.115.1"
VIRTUAL_MODEL = "fixture-auto"
POLICIES = ("native-default", "native-affinity", "sidecar")
ROUTES = (
    ("fixture-chat", "local-primary", "openai/gpt-4o-mini"),
    ("fixture-chat", "local-alternate", "openai/gpt-4o"),
)
POLICY_CONFIG = {
    "routing_strategy": "simple-shuffle",
    "enable_pre_call_checks": True,
    "num_retries": 0,
    "max_fallbacks": 0,
    "cache_responses": False,
    "fallback_on_unsupported_params": False,
    "default_fallbacks": [],
    "fallbacks": [],
    "context_window_fallbacks": [],
    "content_policy_fallbacks": [],
    "enable_weighted_failover": False,
    "enable_mid_stream_fallback_continuation": False,
}
NATIVE_AFFINITY_CONFIG = {
    "optional_pre_call_checks": ["session_affinity"],
    "deployment_affinity_ttl_seconds": 3600,
    "session_affinity_repin_on_failover": True,
}
AFFINITY_TTL_SECONDS = NATIVE_AFFINITY_CONFIG["deployment_affinity_ttl_seconds"]
MAX_TOKENS = 32
WORKER_DEADLINE_SECONDS = 240
Record = dict[str, Any]


def workload(seed: int) -> list[Record]:
    """Fixed transcripts, not previous model outputs: matched prompts by design."""
    prefixes = {
        "s01": "synthetic alpha stable prefix " * 400,
        "s02": "synthetic beta stable prefix " * 400,
        "s03": "brief prefix",
    }
    histories = {s: [{"role": "system", "content": text}] for s, text in prefixes.items()}
    rng = random.Random(seed)
    cases = []
    for turn in range(1, 5):
        order = list(prefixes)
        rng.shuffle(order)
        for session in order:
            history = histories[session]
            history.append({"role": "user", "content": f"Synthetic replay turn {turn}."})
            cases.append({
                "case_id": f"{session}-t{turn:02d}", "session_id": session,
                "messages": copy.deepcopy(history),
                "expect_failure": False,
            })
            history.append({"role": "assistant", "content": "Synthetic replay response."})
    cases.append({
        "case_id": "outage-t01", "session_id": "outage",
        "messages": [{"role": "system", "content": "outage fixture"},
                     {"role": "user", "content": "Synthetic outage request."}],
        "expect_failure": True,
    })
    return cases


def _hash(value: Any) -> str:
    # Only the fixed, non-sensitive synthetic workload and fleet are hashed.
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _route(backend: str, actual_model: str | None = None) -> Record:
    for _, allowed, deployment in ROUTES:
        if backend == allowed:
            provider, model = deployment.split("/", 1)
            if actual_model is not None and actual_model != model:
                raise RuntimeError("unexpected fixture provider model")
            return {"provider": provider, "model": model, "backend": allowed}
    raise RuntimeError("unapproved fixture backend")


def _sdk_rates(fleet: Record, backend: str) -> Record:
    """Explicit fictional SDK rates, matching the sidecar card for this fleet."""
    card = fleet["models"][0]
    factor = next(b["cost_factor"] for b in fleet["backends"] if b["backend_id"] == backend)
    base = card["input_per_mtok"] * factor / 1_000_000
    return {
        "input_cost_per_token": base,
        "output_cost_per_token": card["output_per_mtok"] * factor / 1_000_000,
        "cache_read_input_token_cost": base * card["cache"]["read_mult"],
        "cache_creation_input_token_cost": base * card["cache"]["write_mult_5m"],
    }


def _usage(record: Record, response: Any) -> Record:
    if record["status"] != 200:
        raise RuntimeError("fixture response was not successful")
    ordinary, read, write, output = (
        record[k] for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")
    )
    total = ordinary + read + write
    observed_usage = response.usage
    if (observed_usage.prompt_tokens != total
            or observed_usage.completion_tokens != output
            or observed_usage.prompt_tokens_details.cached_tokens != read):
        raise RuntimeError("SDK usage did not match actual fixture response")
    return {"source": "fixture", "input_tokens": ordinary,
            "cache_read_tokens": read, "cache_write_tokens": write,
            "total_input_tokens": total, "output_tokens": output}


def _env(home: Path) -> dict[str, str]:
    # Workers inherit neither provider credentials nor proxy/SDK configuration.
    # Explicit endpoints/keys are the fixture's 127.0.0.1 servers only.
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TMPDIR", "TEMP", "TMP")
           if k in os.environ}
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CACHE_HOME": str(home / "cache"),
        "PYTHONPATH": str(ROOT / "llmrouter" / "src"),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "LITELLM_OFFLINE_MODE": "True",
        "LITELLM_TELEMETRY_GROUPS": "",
        "LITELLM_LOG": "ERROR",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "no_proxy": "127.0.0.1,localhost,::1",
    })
    return env


async def _worker(policy: str, cases: list[Record], directory: Path) -> Record:
    from bridge import AuthorizationScope, LiteLLMBridge, Route, SidecarClient
    from litellm import Router
    from litellm.router_utils.pre_call_checks.deployment_affinity_check import DeploymentAffinityCheck

    if version("litellm") != PIN:
        raise RuntimeError("install the pinned LiteLLM integration version")
    if policy not in POLICIES:
        raise ValueError("unknown replay policy")
    rows = []
    outages = []
    by_session: dict[str, list[str]] = {}
    with ExitStack() as stack:
        providers = {
            backend: stack.enter_context(LocalProvider(backend))
            for _, backend, _ in ROUTES
        }
        fleet = json.loads(FLEET_PATH.read_text(encoding="utf-8"))
        deployments = [
            {"model_name": VIRTUAL_MODEL,
             "litellm_params": {"model": model,
                                "api_base": providers[backend].api_base,
                                "api_key": MOCK_KEY, "max_retries": 0, "timeout": 5},
             "model_info": {"id": "fixture-" + backend, **_sdk_rates(fleet, backend)}}
            for _, backend, model in ROUTES
        ]
        routes = [Route(*route) for route in ROUTES]
        available = frozenset(r.pair for r in routes)
        if policy == "sidecar":
            sidecar = stack.enter_context(SidecarProcess(FLEET_PATH, directory / "trace.jsonl"))
            client = await SidecarClient(sidecar.endpoint, sidecar.token,
                                         deadline_s=2).with_exact_pairs()
            gateway = LiteLLMBridge(virtual_model=VIRTUAL_MODEL, routes=routes,
                                    model_list=deployments, sidecar=client,
                                    namespace_key=b"synthetic-fixture-only-key-32bytes")
            native_affinity_enabled = False
        else:
            extra = NATIVE_AFFINITY_CONFIG if policy == "native-affinity" else {}
            gateway = Router(model_list=copy.deepcopy(deployments),
                             **copy.deepcopy(POLICY_CONFIG), **copy.deepcopy(extra))
            affinity = [cb for cb in (gateway.optional_callbacks or [])
                        if isinstance(cb, DeploymentAffinityCheck)
                        and cb.enable_session_id_affinity]
            native_affinity_enabled = bool(affinity)
            if native_affinity_enabled != (policy == "native-affinity"):
                raise RuntimeError("pinned native session-affinity setting was not applied")
            if affinity and not all(cb.ttl_seconds == AFFINITY_TTL_SECONDS
                                    and cb.session_affinity_repin_on_failover for cb in affinity):
                raise RuntimeError("pinned native session-affinity settings differ")

        for index, case in enumerate(cases):
            before = {name: len(p.calls) for name, p in providers.items()}
            if case["expect_failure"]:
                # Both endpoints fail their next request. This is the final case
                # so the unchosen server's queued fault cannot contaminate a later turn.
                for provider in providers.values():
                    provider.fail_next()
            response = None
            failed = False
            session = policy + "-" + case["session_id"]
            began = time.perf_counter()
            try:
                if policy == "sidecar":
                    response = await asyncio.wait_for(gateway.acompletion(
                        model=VIRTUAL_MODEL, messages=case["messages"], max_tokens=MAX_TOKENS,
                        scope=AuthorizationScope("fixture-tenant", available, session),
                    ), timeout=15)
                else:
                    response = await asyncio.wait_for(gateway.acompletion(
                        model=VIRTUAL_MODEL, messages=case["messages"], max_tokens=MAX_TOKENS,
                        metadata={"session_id": session, "user_api_key_user_id": "fixture-tenant"},
                    ), timeout=15)
            except Exception:
                # A success-arm exception or an unexpected attempt is a harness
                # failure, not a fabricated observation. Never print SDK bodies.
                failed = True
            elapsed_ms = (time.perf_counter() - began) * 1000
            attempts = [call for name, p in providers.items() for call in p.calls[before[name]:]]
            if len(attempts) != 1 or failed != case["expect_failure"]:
                raise RuntimeError(f"{policy} {case['case_id']}: unexpected logical/HTTP attempt count or status")
            attempt = attempts[0]
            observed_route = _route(attempt["backend"], attempt["model"])
            if attempt["status"] != (503 if failed else 200):
                raise RuntimeError("unexpected fixture HTTP status")
            outcome: Record = {
                "case_id": case["case_id"], "session_id": case["session_id"],
                "request_id": f"{policy}-r{index + 1:02d}",
                "status": "failure" if failed else "success",
                "fallback": False, "response_cache_hit": False,
                "latency_ms": elapsed_ms,
            }
            if policy == "sidecar":
                decisions = sidecar.decision_rows()
                if len(decisions) != index + 1:
                    raise RuntimeError("expected exactly one sidecar recommendation per call")
                decision = decisions[-1]
                if (decision["model_id"], decision["backend_id"]) not in available:
                    raise RuntimeError("sidecar recommendation escaped eligible routes")
                outcome["selected_route"] = _route(decision["backend_id"])
                if outcome["selected_route"] != observed_route:
                    raise RuntimeError("sidecar recommendation disagreed with actual HTTP route")
            if not failed:
                if response._hidden_params.get("model_id") != "fixture-" + attempt["backend"]:
                    raise RuntimeError("SDK served deployment differed from actual HTTP endpoint")
                outcome["served_route"] = observed_route
                outcome["usage"] = _usage(attempt, response)
                by_session.setdefault(case["session_id"], []).append(attempt["backend"])
            else:
                # A failed attempt has no served inference or billing observation.
                outages.append({"case_id": case["case_id"], "attempted_route": observed_route,
                                "http_status": attempt["status"]})
            rows.append(outcome)

        if policy == "native-affinity" and any(len(set(routes)) != 1 for routes in by_session.values()):
            raise RuntimeError("native affinity failed to keep an eligible session on one deployment")

    return {
        "policy": policy, "observations": rows,
        "audit": {
            "native_affinity_callback_enabled": native_affinity_enabled,
            "backend_routes_by_session": by_session,
            "failed_attempts": outages,
            "provider_http_attempts": sum(len(p.calls) for p in providers.values()),
        },
    }


def _run_worker(policy: str, seed: int, directory: Path) -> Record:
    directory.mkdir()
    result = directory / "result.json"
    # Fresh process isolates SDK global callbacks, caches, client state, imports,
    # process-local randomness and model maps. Fresh provider servers and sidecar
    # state isolate prefix-cache/session memory even if model names are identical.
    command = [sys.executable, "-B", str(Path(__file__).resolve()),
               "--worker", policy, "--seed", str(seed), "--out", str(result)]
    try:
        subprocess.run(command, env=_env(directory), cwd=ROOT, timeout=WORKER_DEADLINE_SECONDS,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        raise RuntimeError(f"{policy} loopback worker failed or timed out; run --worker locally for diagnostics") from None
    return json.loads(result.read_text(encoding="utf-8"))


def run(seed: int, out: Path) -> Record:
    if version("litellm") != PIN:
        raise RuntimeError("install the pinned LiteLLM integration version")
    try:
        source_revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
                                         capture_output=True, text=True).stdout.strip()
        source_dirty = bool(subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, check=True,
                                          capture_output=True, text=True).stdout)
    except (OSError, subprocess.CalledProcessError):
        source_revision, source_dirty = None, None
    out.mkdir(parents=True, exist_ok=False)
    cases = workload(seed)
    order = list(POLICIES)
    random.Random(seed).shuffle(order)
    with tempfile.TemporaryDirectory(prefix="llmrouter-experiment-") as tmp:
        results = {policy: _run_worker(policy, seed, Path(tmp) / policy) for policy in order}

    # The same executed sidecar replay is paired with each native run in its
    # own experiment group. Do not pool those groups as independent trials.
    observations = []
    for baseline in ("native-default", "native-affinity"):
        for policy in (baseline, "sidecar"):
            for row in results[policy]["observations"]:
                observations.append({
                    "schema": SCHEMA,
                    "experiment_id": f"loopback-{baseline}-v1-seed-{seed}",
                    "gateway": f"litellm-sdk-{PIN}", "evidence": "synthetic",
                    "arm": "sidecar" if policy == "sidecar" else "native_baseline",
                    **row,
                })
    encoded = [json.dumps(row, sort_keys=True, allow_nan=False) for row in observations]
    scorecard = report(read_jsonl(encoded))
    fleet = json.loads(FLEET_PATH.read_text(encoding="utf-8"))
    manifest = {
        "schema": "llmrouter-loopback-experiment-v1",
        "evidence": "synthetic",
        "sdk_version": PIN, "core_package_version": CORE_VERSION,
        "source_revision": source_revision, "source_worktree_dirty": source_dirty,
        "seed": seed, "execution_order": order,
        "seed_scope": "workload interleaving and arm order, not SDK/native random selection or wall timing",
        "case_ids": [c["case_id"] for c in cases],
        "workload_sha256": _hash(cases), "fleet_sha256": _hash(fleet),
        "cases_per_policy": len(cases), "physical_policy_runs": len(results),
        "logical_rows": len(observations),
        "sidecar_replay_reused_across_pairwise_groups": True,
        "fixture_fleet_model": fleet["models"][0],
        "eligible_backends": [b for b in fleet["backends"]
                              if b["backend_id"] in {r[1] for r in ROUTES}],
        "excluded_backends": [b["backend_id"] for b in fleet["backends"]
                              if b["backend_id"] not in {r[1] for r in ROUTES}],
        "deployment_mapping": [{"model_id": m, "backend_id": b, "sdk_model": d} for m, b, d in ROUTES],
        "fictional_sdk_rates": {b: _sdk_rates(fleet, b) for _, b, _ in ROUTES},
        "rate_card": "fictional fleet rates supplied to SDK and sidecar; not invoice or comparable paid usage prices",
        "native_policy_controls": POLICY_CONFIG,
        "native_affinity_additions": NATIVE_AFFINITY_CONFIG,
        "sidecar_contract": "v1 SDK candidate narrowing with negotiated exact pairs; offline usage observations only",
        "output_token_cap": MAX_TOKENS, "concurrency": 1,
        "cache_assumptions": "fresh backend-local toy exact-system-prefix caches, min 32 whitespace words; no expiry or provider cache writes",
        "usage": "fixture whitespace counts from actual loopback HTTP response and log; not provider/tokenizer evidence",
        "failure_case": "final request queues 503 on both eligible endpoints; no implicit retry/fallback",
        "timing_boundary": "local SDK logical async request wall time, includes sidecar RPC when enabled, excludes startup; not provider latency/SLA/throughput",
        "missing_evidence": [
            "per-request cost and paid billing (all rows)", "quality judgments (all rows)",
            "TTFT and separately timed sidecar RPC (all rows)",
            "native pre-dispatch prediction (all native rows)",
            "served inference/usage for expected 503 failures", "cache expiry, load, real provider behavior",
        ],
        "policy_audit": {p: results[p]["audit"] for p in POLICIES},
    }
    (out / "observations.jsonl").write_text("\n".join(encoded) + "\n", encoding="utf-8")
    (out / "report.json").write_text(json.dumps(scorecard, indent=2, sort_keys=True, allow_nan=False) + "\n",
                                      encoding="utf-8")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + "\n",
                                        encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new directory for normalized outputs")
    parser.add_argument("--seed", type=int, default=11, help="workload/arm-order seed")
    parser.add_argument("--worker", choices=POLICIES, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not 0 <= args.seed <= 2**32 - 1:
        parser.error("seed must fit an unsigned 32-bit integer")
    try:
        if args.worker:
            if os.environ.get("LITELLM_OFFLINE_MODE") != "True" or os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP") != "True":
                raise RuntimeError("use the parent command; workers require offline fixture mode")
            result = asyncio.run(_worker(args.worker, workload(args.seed), args.out.parent))
            args.out.write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
            return 0
        manifest = run(args.seed, args.out)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"experiment failed: {exc}", file=sys.stderr)
        return 2
    print(f"Synthetic experiment: {manifest['physical_policy_runs']} isolated policy runs, "
          f"{manifest['cases_per_policy']} cases each; wrote manifest.json, observations.jsonl, report.json.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
