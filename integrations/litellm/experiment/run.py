"""Matched synthetic LiteLLM SDK routing experiment, using only loopback fixtures."""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import io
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
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(INTEGRATION))
sys.path.insert(0, str(INTEGRATION / "tests"))
sys.path.insert(0, str(GATEWAY_EVAL))
sys.path.insert(0, str(ROOT / "llmrouter" / "src"))

from llmrouter import __version__ as CORE_VERSION
from local_mock import FLEET_PATH, MOCK_KEY, LocalProvider, SidecarProcess, system_prefix
from report import SCHEMA, read_jsonl, report
import task_report
from tariffs import SCENARIOS, CacheMeter, Clock, fixture_charge, scenario_fleet

PIN = "1.115.1"
VIRTUAL_MODEL = "fixture-auto"
BASELINES = ("native-default", "native-affinity")
POLICIES = (*BASELINES, "sidecar")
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


class HarnessError(RuntimeError):
    """Bounded diagnostics authored by the fixture, never SDK error bodies."""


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
                raise HarnessError("unexpected fixture provider model")
            return {"provider": provider, "model": model, "backend": allowed}
    raise HarnessError("unapproved fixture backend")


def _fleet(scenario: str | None) -> Record:
    fleet = json.loads(FLEET_PATH.read_text(encoding="utf-8"))
    return scenario_fleet(fleet, SCENARIOS[scenario]) if scenario else fleet


def _sdk_rates(fleet: Record, backend: str) -> Record:
    """Explicit fictional SDK rates, matching the sidecar card for this fleet."""
    for pair in fleet.get("pair_tariffs", ()):
        if pair["backend_id"] == backend:
            return {
                "input_cost_per_token": pair["input_per_mtok"] / 1_000_000,
                "output_cost_per_token": pair["output_per_mtok"] / 1_000_000,
                "cache_read_input_token_cost": pair["cache_read_per_mtok"] / 1_000_000,
                "cache_creation_input_token_cost": pair["cache_write_5m_per_mtok"] / 1_000_000,
                "cache_creation_input_token_cost_above_1hr": pair["cache_write_1h_per_mtok"] / 1_000_000,
            }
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
        raise HarnessError("fixture response was not successful")
    ordinary, read, write, output = (
        record[k] for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")
    )
    total = ordinary + read + write
    observed_usage = response.usage
    if (observed_usage.prompt_tokens != total
            or observed_usage.completion_tokens != output
            or observed_usage.prompt_tokens_details.cached_tokens != read):
        raise HarnessError("SDK usage did not match actual fixture response")
    usage = {"source": "fixture", "input_tokens": ordinary,
             "cache_read_tokens": read, "cache_write_tokens": write,
             "total_input_tokens": total, "output_tokens": output}
    if "cache_write_1h_tokens" in record:
        usage["cache_write_1h_tokens"] = record["cache_write_1h_tokens"]
    return usage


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


async def _worker(policy: str, cases: list[Record], directory: Path, scenario: str | None = None) -> Record:
    import httpx
    from bridge import AuthorizationScope, LiteLLMBridge, Route, RoutingUnavailable, SidecarClient
    from litellm import Router
    from litellm.router_utils.pre_call_checks.deployment_affinity_check import DeploymentAffinityCheck

    if version("litellm") != PIN:
        raise HarnessError("install the pinned LiteLLM integration version")
    if policy not in POLICIES:
        raise ValueError("unknown replay policy")
    rows = []
    outages = []
    by_session: dict[str, list[str]] = {}
    sidecar_http: list[Record] = []
    plan = SCENARIOS[scenario] if scenario else None
    clock = Clock()
    meters = {backend: None for _, backend, _ in ROUTES}
    if plan:
        prefixes = {case["session_id"]: system_prefix(case["messages"])[0] for case in cases}
        meters = {backend: CacheMeter.of(plan, backend, clock, prefixes) for backend in meters}

    class SidecarHTTPAudit(httpx.AsyncBaseTransport):
        # Real HTTP transport, same no-retry/no-proxy settings as the bridge.
        # Each SidecarClient RPC opens and closes its own HTTP client. Record
        # only method/status/cancellation type; never headers, URL or body.
        def __init__(self):
            self.inner = None

        async def handle_async_request(self, request):
            self.inner = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
            record = {"method": request.method, "status": None}
            sidecar_http.append(record)
            try:
                response = await self.inner.handle_async_request(request)
            except BaseException as exc:
                record["exception"] = type(exc).__name__
                raise
            record["status"] = response.status_code
            return response

        async def aclose(self):
            if self.inner is not None:
                await self.inner.aclose()
                self.inner = None

    with ExitStack() as stack:
        providers = {
            backend: stack.enter_context(LocalProvider(backend, meters[backend]))
            for _, backend, _ in ROUTES
        }
        fleet = _fleet(scenario)
        fleet_path = FLEET_PATH
        if plan:
            fleet_path = directory / "fleet.json"
            fleet_path.write_text(json.dumps(fleet), encoding="utf-8")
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
            try:
                sidecar = stack.enter_context(SidecarProcess(fleet_path, directory / "trace.jsonl"))
            except RuntimeError as exc:
                # The reusable fixture emits its own bounded process/readiness
                # diagnostics. The subprocess SDK/provider error body is never copied.
                raise HarnessError(f"sidecar fixture startup failed: {type(exc).__name__}") from None
            client = await SidecarClient(sidecar.endpoint, sidecar.token, deadline_s=2,
                                         transport=SidecarHTTPAudit()).with_exact_pairs()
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
                raise HarnessError("pinned native session-affinity setting was not applied")
            if affinity and not all(cb.ttl_seconds == AFFINITY_TTL_SECONDS
                                    and cb.session_affinity_repin_on_failover for cb in affinity):
                raise HarnessError("pinned native session-affinity settings differ")

        for index, case in enumerate(cases):
            if plan:
                clock.now_s = plan.at_s(case)
            before = {name: len(p.calls) for name, p in providers.items()}
            before_sidecar_http = len(sidecar_http)
            if case["expect_failure"]:
                # Both endpoints fail their next request. This is the final case
                # so the unchosen server's queued fault cannot contaminate a later turn.
                for provider in providers.values():
                    provider.fail_next()
            response = None
            failed = False
            error_kind = None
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
            except Exception as exc:
                # A success-arm exception or an unexpected attempt is a harness
                # failure, not a fabricated observation. Type only, never an SDK body.
                failed = True
                error_kind = type(exc).__name__
                # This adapter exposes a fixed allowlist of sanitized errors.
                # Preserve only known messages, never arbitrary SDK text.
                if isinstance(exc, RoutingUnavailable) and str(exc) in {
                    "invalid sidecar decision", "sidecar unavailable or response invalid",
                    "sidecar unavailable", "decision lacks exact-pair capability proof",
                    "sidecar response too large",
                }:
                    error_kind += ": " + str(exc)
            elapsed_ms = (time.perf_counter() - began) * 1000
            attempts = [call for name, p in providers.items() for call in p.calls[before[name]:]]
            if len(attempts) != 1 or failed != case["expect_failure"]:
                raise HarnessError(
                    f"{policy} {case['case_id']}: expected failure={case['expect_failure']}, "
                    f"observed failure={failed}, HTTP attempts={len(attempts)}, "
                    f"statuses={[a['status'] for a in attempts]}, exception={error_kind}, "
                    f"elapsed_ms={elapsed_ms:.0f}, "
                    f"decision_rows={len(sidecar.decision_rows()) if policy == 'sidecar' else 'n/a'}, "
                    f"sidecar_http={sidecar_http[before_sidecar_http:]}"
                )
            attempt = attempts[0]
            observed_route = _route(attempt["backend"], attempt["model"])
            if attempt["status"] != (503 if failed else 200):
                raise HarnessError("unexpected fixture HTTP status")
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
                    raise HarnessError("expected exactly one sidecar recommendation per call")
                decision = decisions[-1]
                if (decision["model_id"], decision["backend_id"]) not in available:
                    raise HarnessError("sidecar recommendation escaped eligible routes")
                outcome["selected_route"] = _route(decision["backend_id"])
                if outcome["selected_route"] != observed_route:
                    raise HarnessError("sidecar recommendation disagreed with actual HTTP route")
            if plan:
                usd = fixture_charge(plan.backends[attempt["backend"]].rates, attempt)
                if usd is not None:
                    outcome["cost"] = {"source": "fixture", "usd": usd}
            if not failed:
                if response._hidden_params.get("model_id") != "fixture-" + attempt["backend"]:
                    raise HarnessError("SDK served deployment differed from actual HTTP endpoint")
                outcome["served_route"] = observed_route
                outcome["usage"] = _usage(attempt, response)
                by_session.setdefault(case["session_id"], []).append(attempt["backend"])
            else:
                # A failed attempt has no served inference or billing observation.
                outages.append({"case_id": case["case_id"], "attempted_route": observed_route,
                                "http_status": attempt["status"]})
            rows.append(outcome)

        if policy == "native-affinity" and any(len(set(routes)) != 1 for routes in by_session.values()):
            raise HarnessError("native affinity failed to keep an eligible session on one deployment")
        if policy == "sidecar" and sidecar_http != (
            [{"method": "GET", "status": 200}] + [{"method": "POST", "status": 200}] * len(cases)
        ):
            raise HarnessError("unexpected sidecar HTTP request/status audit")

    return {
        "policy": policy, "observations": rows,
        "audit": {
            "native_affinity_callback_enabled": native_affinity_enabled,
            "backend_routes_by_session": by_session,
            "failed_attempts": outages,
            "provider_http_attempts": sum(len(p.calls) for p in providers.values()),
            "sidecar_http": sidecar_http,
        },
    }


def _run_worker(policy: str, seed: int, directory: Path, scenario: str | None = None) -> Record:
    directory.mkdir()
    result = directory / "result.json"
    # Fresh process isolates SDK global callbacks, caches, client state, imports,
    # process-local randomness and model maps. Fresh provider servers and sidecar
    # state isolate prefix-cache/session memory even if model names are identical.
    command = [sys.executable, "-B", str(Path(__file__).resolve()),
               "--worker", policy, "--seed", str(seed), "--out", str(result)]
    if scenario:
        command += ["--scenario", scenario]
    try:
        subprocess.run(command, env=_env(directory), cwd=ROOT, timeout=WORKER_DEADLINE_SECONDS,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True)
    except subprocess.TimeoutExpired:
        raise HarnessError(f"{policy} loopback worker exceeded {WORKER_DEADLINE_SECONDS}s") from None
    except subprocess.CalledProcessError:
        # The worker's own failure envelope includes only controlled invariant
        # diagnostics or an exception class name, not arbitrary provider/SDK text.
        detail = "no sanitized diagnostic"
        if result.is_file() and result.stat().st_size <= 4096:
            try:
                failure = json.loads(result.read_text(encoding="utf-8"))
                if isinstance(failure.get("worker_error"), str):
                    detail = failure["worker_error"]
            except (AttributeError, OSError, ValueError):
                pass
        raise HarnessError(f"{policy} loopback worker failed: {detail}") from None
    return json.loads(result.read_text(encoding="utf-8"))


def _write_json(path: Path, value: Record) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")


def _group(name: str, baseline: str, seed: int) -> Record:
    return {"experiment_id": f"{name}-{baseline}-v1-seed-{seed}",
            "gateway": f"litellm-sdk-{PIN}", "evidence": "synthetic"}


def _declare_task_groups(out: Path, cases: list[Record], name: str, seed: int) -> dict[str, Record]:
    # This denominator is derived from the planned workload, never surviving
    # observations. Write it before any policy executes. It is not an adjudication.
    by_session: dict[str, list[str]] = {}
    for case in cases:
        by_session.setdefault(case["session_id"], []).append(case["case_id"])
    tasks = [{"task_id": session, "case_ids": ids} for session, ids in sorted(by_session.items())]
    manifests = {}
    for baseline in BASELINES:
        manifest = {"schema": task_report.MANIFEST, **_group(name, baseline, seed), "tasks": tasks}
        task_report.task_manifest(manifest)
        directory = out / "task-evidence" / baseline
        directory.mkdir(parents=True, exist_ok=False)
        _write_json(directory / "manifest.json", manifest)
        manifests[baseline] = manifest
    return manifests


def _write_task_evidence(out: Path, manifests: dict[str, Record], observations: list[Record]) -> None:
    # Reuse the exact v1 logical rows and existing task audit. No task verdict
    # is implied by an HTTP status, expected fixture failure or cost counters.
    groups = {task_report.group(manifest): baseline for baseline, manifest in manifests.items()}
    task_maps = {baseline: task_report.task_manifest(manifest) for baseline, manifest in manifests.items()}
    expected = {baseline: {case: task for task, cases in tasks.items() for case in cases}
                for baseline, tasks in task_maps.items()}
    lines: dict[str, list[str]] = {baseline: [] for baseline in manifests}
    for row in observations:
        baseline = groups.get(task_report.group(row))
        if baseline is None:
            raise HarnessError("task evidence outside predeclared replay groups")
        if row.get("case_id") not in expected[baseline] or row.get("session_id") != expected[baseline][row["case_id"]]:
            raise HarnessError("task evidence does not match predeclared case/session")
        lines[baseline].append(json.dumps(row, sort_keys=True, allow_nan=False))
    outputs = {}
    for baseline, manifest in manifests.items():
        data = "".join(line + "\n" for line in lines[baseline])
        arms = task_report.read_observations(io.BytesIO(data.encode("utf-8")), task_report.group(manifest),
                                             set(expected[baseline]))
        audited = task_report.build_report(manifest, task_maps[baseline], arms, None, {})
        outputs[baseline] = (data, audited)
    for baseline, (data, audited) in outputs.items():
        directory = out / "task-evidence" / baseline
        (directory / "observations.jsonl").write_text(data, encoding="utf-8")
        _write_json(directory / "report.json", audited)


def run(seed: int, out: Path, scenario: str | None = None, *, task_evidence: bool = False) -> Record:
    if version("litellm") != PIN:
        raise HarnessError("install the pinned LiteLLM integration version")
    try:
        source_revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
                                         capture_output=True, text=True).stdout.strip()
        source_dirty = bool(subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, check=True,
                                          capture_output=True, text=True).stdout)
    except (OSError, subprocess.CalledProcessError):
        source_revision, source_dirty = None, None
    out.mkdir(parents=True, exist_ok=False)
    cases = workload(seed)
    name = f"loopback-{scenario}" if scenario else "loopback"
    task_groups = _declare_task_groups(out, cases, name, seed) if task_evidence else {}
    order = list(POLICIES)
    random.Random(seed).shuffle(order)
    with tempfile.TemporaryDirectory(prefix="llmrouter-experiment-") as tmp:
        results = {policy: _run_worker(policy, seed, Path(tmp) / policy, scenario) for policy in order}

    # The same executed sidecar replay is paired with each native run in its
    # own experiment group. Do not pool those groups as independent trials.
    observations = []
    for baseline in BASELINES:
        for policy in (baseline, "sidecar"):
            for row in results[policy]["observations"]:
                observations.append({
                    "schema": SCHEMA,
                    **_group(name, baseline, seed),
                    "arm": "sidecar" if policy == "sidecar" else "native_baseline",
                    **row,
                })
    encoded = [json.dumps(row, sort_keys=True, allow_nan=False) for row in observations]
    scorecard = report(read_jsonl(encoded))
    fleet = _fleet(scenario)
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
            "paid billing (all rows)" if scenario else "per-request cost and paid billing (all rows)",
            "quality judgments (all rows)",
            "TTFT and separately timed sidecar RPC (all rows)",
            "native pre-dispatch prediction (all native rows)",
            "served inference/usage for expected 503 failures",
            "load, real provider behavior" if scenario else "cache expiry, load, real provider behavior",
        ],
        "policy_audit": {p: results[p]["audit"] for p in POLICIES},
    }
    if scenario:
        plan = SCENARIOS[scenario]
        manifest.update({
            "scenario": scenario, "scenario_card": plan.card(),
            "case_at_virtual_s": {c["case_id"]: plan.at_s(c) for c in cases},
            "pair_tariffs": fleet["pair_tariffs"],
            "cache_assumptions": (
                f"backend-local toy exact-system-prefix caches, min {plan.min_cacheable_tokens} whitespace words, one "
                "fixed TTL per backend, renewed by each read, on a virtual clock; prewarmed entries are set before "
                "the first request, the same for each policy, and are neither charged nor counted"),
            "cost": (
                "synthetic charge of the counters logged by the backend that served, at the rates of the scenario; "
                "a terminal 503 is a known zero, since the fixture answers it before any inference"),
            "not_observable_by_any_policy": "the virtual clock, expiry and prewarmed entries",
        })
    (out / "observations.jsonl").write_text("\n".join(encoded) + "\n", encoding="utf-8")
    _write_json(out / "report.json", scorecard)
    _write_json(out / "manifest.json", manifest)
    if task_evidence:
        _write_task_evidence(out, task_groups, observations)
    return manifest


def run_suite(seed: int, out: Path, *, task_evidence: bool = False) -> Record:
    """Every declared scenario, one after another. The aggregate files are written only when all are complete."""
    out.mkdir(parents=True, exist_ok=False)
    manifests = {}
    for name in SCENARIOS:
        directory = out / name
        # Preserve the pre-existing three-argument replay seam unless the
        # caller explicitly opts into the new task-evidence export.
        manifests[name] = (run(seed, directory, name, task_evidence=True)
                           if task_evidence else run(seed, directory, name))
        if task_evidence:
            # Request-level pair coverage only compares surviving matched rows.
            # The predeclared task cohort catches a case absent in both arms.
            # Preserve the scenario evidence, but never emit a complete suite
            # aggregate for a missing declared task case.
            for baseline in BASELINES:
                task_audit = json.loads((directory / "task-evidence" / baseline / "report.json").read_text(encoding="utf-8"))
                if not task_audit["comparison"]["complete_request_cohort"] or any(
                    arm["expected_cases"] != manifests[name]["cases_per_policy"]
                    or arm["observed_cases"] != manifests[name]["cases_per_policy"]
                    for arm in task_audit["arms"].values()
                ):
                    raise HarnessError(f"{name}/{baseline}: incomplete predeclared task cohort")
    lines = [line for name in SCENARIOS
             for line in (out / name / "observations.jsonl").read_text(encoding="utf-8").splitlines()]
    scorecard = report(read_jsonl(lines))
    for group in scorecard["groups"]:
        if (not group["paired_comparison"]["complete_pair_coverage"]
                or any(arm["cost"]["rows_without_cost"] for arm in group["arms"].values())):
            raise HarnessError(f"{group['experiment_id']}: incomplete pairs or fixture charges")
    if len(scorecard["groups"]) != 2 * len(SCENARIOS):
        raise HarnessError("expected two separate groups per scenario")
    manifest = {
        "schema": "llmrouter-loopback-tariff-suite-v1", "evidence": "synthetic", "seed": seed,
        "scenarios": list(manifests),
        "physical_policy_runs": sum(m["physical_policy_runs"] for m in manifests.values()),
        "logical_requests": sum(m["physical_policy_runs"] * m["cases_per_policy"] for m in manifests.values()),
        "logical_rows": len(lines), "matched_groups": len(scorecard["groups"]),
        "sidecar_replay_reused_across_pairwise_groups": True,
        "reading": "one synthetic run per scenario; compare within a group, never pool groups or scenarios",
    }
    (out / "observations.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _write_json(out / "report.json", scorecard)
    _write_json(out / "manifest.json", manifest)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new directory for normalized outputs")
    parser.add_argument("--seed", type=int, default=11, help="workload/arm-order seed")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--scenario", choices=tuple(SCENARIOS), help="replay one declared tariff scenario")
    which.add_argument("--tariff-suite", action="store_true", help="replay every declared tariff scenario")
    parser.add_argument("--task-evidence", action="store_true",
                        help="also export predeclared task cohorts and unlabeled audits per comparison")
    parser.add_argument("--worker", choices=POLICIES, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not 0 <= args.seed <= 2**32 - 1:
        parser.error("seed must fit an unsigned 32-bit integer")
    try:
        if args.worker:
            if args.task_evidence:
                raise HarnessError("task evidence must be declared by the parent command")
            if os.environ.get("LITELLM_OFFLINE_MODE") != "True" or os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP") != "True":
                raise HarnessError("use the parent command; workers require offline fixture mode")
            try:
                result = asyncio.run(_worker(args.worker, workload(args.seed), args.out.parent,
                                             args.scenario))
            except Exception as exc:
                # Only messages composed by this harness are safe to publish.
                # Some SDK exceptions include headers, credentials or payloads.
                detail = str(exc) if isinstance(exc, HarnessError) else type(exc).__name__
                args.out.write_text(json.dumps({"worker_error": detail[:1000]}), encoding="utf-8")
                return 2
            args.out.write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
            return 0
        if args.tariff_suite:
            manifest = run_suite(args.seed, args.out, task_evidence=args.task_evidence)
            print(f"Synthetic tariff suite: {len(manifest['scenarios'])} scenarios, "
                  f"{manifest['physical_policy_runs']} isolated policy runs, {manifest['logical_rows']} rows in "
                  f"{manifest['matched_groups']} separate groups; wrote one folder per scenario and the aggregate files.")
            return 0
        manifest = run(args.seed, args.out, args.scenario, task_evidence=args.task_evidence)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"experiment failed: {exc}", file=sys.stderr)
        return 2
    print(f"Synthetic experiment: {manifest['physical_policy_runs']} isolated policy runs, "
          f"{manifest['cases_per_policy']} cases each; wrote manifest.json, observations.jsonl, report.json.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
