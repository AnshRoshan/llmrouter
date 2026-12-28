"""Command-line surface: the learning layer's minimum viable loop.

Six commands; the first five run the PURE decision layer (no network, no keys):

  explain     route one prompt and print the full auditable decision
  calibrate   sweep the quality floor to hit a target strong-model share
              (the RouteLLM calibrate_threshold pattern, per-workload)
  eval        run a labeled case file, report quality/cost/mix/latency,
              and — with --ci — exit non-zero when quality drops below
              the floor (the pre-merge gate); --baseline adds the drift gate
  train       fit logistic quality heads from feedback JSONL and write a
              checkpoint the engines load (the offline half of the loop)
  serve       expose the same decision over HTTP for LiteLLM/Bifrost/custom
              gateways (POST /decide -> Decision JSON; the serve module owns
              this one)
  trace       inspect a JSONL flight-recorder file: summarize / tail / show /
              export (CSV) / report (self-contained HTML) — see traceview.py

Case file format: one JSON object per line. Shorthand is `{"text": "..."}`;
full form is `{"messages": [...], "workload": "chat", "session_id": "s1",
"expected_model": "claude-haiku-class"}`. `expected_model` turns eval into a
misroute audit. Lines starting with `#` are comments.

Eval assertions (all optional, per line):
  expected_model        exact model id the router must pick
  expected_workload     workload class the router must resolve (declared or
                        inferred) — this is what tests the classifier
  expected_tier         "strong" | "mid" | "weak" — the quality-prior rank the
                        pick must land in (stable against card price edits)
  expect_reused_session assert the session was already pinned (turn 2+ of a
                        multi-line sequence sharing one session_id)
  expect_switch         assert the decision switched models (or stayed, with
                        false)
  pair_id / perturbed   a robustness pair: both members must route identically
  constraints           {max_cost_usd, max_latency_ms, require_tools,
                        allowed_models} — hard constraints under test
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from dataclasses import replace
from typing import Any, Iterable, Mapping, Sequence

from .fleet_config import load_fleet_with_digest
from .learning import (CHECKPOINT_FORMAT, PORTABLE_CHECKPOINT_FORMAT,
                       QualityModel, count_split, held_out_groups, load_feedback,
                       train_heads)
from .policy import PolicyEngine, RouterConfig, Weights
from . import __version__
from .router import Router
from .traceview import (
    export_csv,
    find_event,
    follow_events,
    iter_events,
    render_report_html,
    summarize,
)
from .types import Constraints, Message, RoutingRequest, WorkloadClass

#: Decision-latency alarm (ms). The decision layer is pure arithmetic; if the
#: p50 approaches this the router is costing more than it saves.
DECISION_LATENCY_ALARM_MS = 10.0


# --------------------------------------------------------------------------- #
# A pure decision engine over the bundled defaults
# --------------------------------------------------------------------------- #
def pure_engine(config: RouterConfig | None = None,
                quality_model: QualityModel | None = None) -> PolicyEngine:
    """Decision-only engine: bundled price cards, one logical backend per
    provider, no keys and no network. This is what the CLI runs on."""
    return Router.pure(config=config, quality_model=quality_model).engine


def _quality_model_from(args: argparse.Namespace) -> QualityModel | None:
    path = getattr(args, "quality_model", None)
    return QualityModel.load(path) if path else None


def build_request(args: argparse.Namespace) -> RoutingRequest:
    tools: tuple[Mapping[str, Any], ...] = ()
    if getattr(args, "tools", None):
        with open(args.tools, encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, list):
            loaded = [loaded]
        tools = tuple(loaded)

    messages: list[Message] = []
    if getattr(args, "system", None):
        messages.append(Message("system", args.system))
    messages.append(Message("user", args.prompt))

    workload = getattr(args, "workload", None)
    return RoutingRequest(
        messages=tuple(messages),
        workload=WorkloadClass(workload) if workload else None,
        session_id=getattr(args, "session_id", None),
        tools=tools,
    )


# --------------------------------------------------------------------------- #
# Case files
# --------------------------------------------------------------------------- #
def load_cases(path: str) -> list[tuple[int, Mapping[str, Any], tuple[Message, ...]]]:
    """Parse a JSONL case file into (line_number, meta, messages)."""
    if path == "-":
        raw = sys.stdin.read()
    else:
        with open(path, encoding="utf-8") as f:
            raw = f.read()

    cases: list[tuple[int, Mapping[str, Any], tuple[Message, ...]]] = []
    for lineno, line in enumerate(raw.split("\n"), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            raise ValueError(f"line {lineno}: invalid JSON") from None
        if not isinstance(obj, dict):
            raise ValueError(f"line {lineno}: expected a JSON object")
        if "messages" in obj:
            # Content passes through UNCOERCED: a string stays a string and a
            # content-block array (image, tool_result) stays an array, so
            # structural inference (has_images, has_tool_results) can see it.
            msgs = tuple(
                Message(str(m.get("role", "user")), m.get("content", ""))
                for m in obj["messages"]
            )
        else:
            text = obj.get("text", obj.get("prompt"))
            if text is None:
                raise ValueError(
                    f"line {lineno}: case needs 'messages' or 'text'"
                )
            msgs = (Message("user", str(text)),)
        _check_pair_fields(lineno, obj)
        cases.append((lineno, obj, msgs))
    return cases


def _pairs(raw: Any) -> frozenset[tuple[str, str]]:
    """Read a list of pairs exactly as the wire's `constraints.allowed_pairs`."""
    return RoutingRequest.from_payload({
        "messages": [{}], "constraints": {"allowed_pairs": raw},
    }).constraints.allowed_pairs


def _check_pair_fields(lineno: int, meta: Mapping[str, Any]) -> None:
    constraints = meta.get("constraints") or {}
    if "allowed_pairs" in constraints:
        try:
            _pairs(constraints["allowed_pairs"])
        except ValueError as exc:
            raise ValueError(f"line {lineno}: {exc}") from None
    if "expected_candidate_pairs" in meta:
        try:
            _pairs(meta["expected_candidate_pairs"])
        except ValueError:
            raise ValueError(f"line {lineno}: expected_candidate_pairs must be an "
                             "array of model_id/backend_id pairs") from None
    if "expected_backend" in meta and not (
            isinstance(meta["expected_backend"], str) and meta["expected_backend"]):
        raise ValueError(f"line {lineno}: expected_backend must be a backend ID")


def _case_request(meta: Mapping[str, Any], msgs: tuple[Message, ...],
                  default_workload: str) -> RoutingRequest:
    # "auto" (the new default) passes workload=None so the resolver's declared/
    # inferred/fallback paths actually run — assuming "chat" up front would mask
    # the entire inference layer an eval suite exists to test.
    raw = meta.get("workload", default_workload)
    workload = WorkloadClass(str(raw)) if raw and raw != "auto" else None
    # A case-level system prompt is part of the fingerprint material, so it is
    # ALSO the isolation mechanism: without it, every systemless case shares
    # one memoized fingerprint and the first resolution poisons the rest.
    if meta.get("system"):
        msgs = (Message("system", str(meta["system"])),) + msgs
    c = meta.get("constraints") or {}
    constraints = Constraints(
        max_cost_usd=c.get("max_cost_usd"),
        max_latency_ms=c.get("max_latency_ms"),
        require_tools=bool(c.get("require_tools")),
        allowed_models=frozenset(str(m) for m in (c.get("allowed_models") or ())),
        allowed_pairs=_pairs(c["allowed_pairs"]) if "allowed_pairs" in c else None,
    )
    return RoutingRequest(
        messages=msgs,
        workload=workload,
        session_id=meta.get("session_id"),
        tools=tuple(meta.get("tools", ()) or ()),
        retrieved=tuple(str(r) for r in (meta.get("retrieved", ()) or ())),
        tags=frozenset(str(t) for t in (meta.get("tags", ()) or ())),
        constraints=constraints,
        client_id=meta.get("client_id"),
    )


def _strong_models(engine: PolicyEngine, workload: WorkloadClass) -> set[str]:
    """A model is 'strong' for a workload when it carries the best quality prior
    available. Mirrors RouteLLM's strong/weak split for N>2 candidates."""
    qualities = {
        c.model_id: c.quality(workload.value) for c in engine.prices.all()
    }
    if not qualities:
        return set()
    top = max(qualities.values())
    return {m for m, q in qualities.items() if q == top}


#: Quality-prior rank names, best first. The bundled cards carry three distinct
#: tiers; a card set with more distinct values extends as tier3, tier4, ...
TIER_NAMES = ("strong", "mid", "weak")


def _tier_models(engine: PolicyEngine, workload: WorkloadClass
                 ) -> dict[str, set[str]]:
    """Group the price cards into tiers by their quality prior for `workload`.

    Tiers, not exact model ids, are what the eval suite asserts: the *policy*
    contract is "agent work goes to a strong model", and naming exact ids would
    break every time a price card is edited while saying nothing about routing.
    Priors only — a loaded quality checkpoint shifts blends, not tier membership.
    """
    qualities = {
        c.model_id: c.quality(workload.value) for c in engine.prices.all()
    }
    values = sorted({q for q in qualities.values()}, reverse=True)
    tiers: dict[str, set[str]] = {}
    for q, name in zip(values, TIER_NAMES):
        tiers[name] = {m for m, mq in qualities.items() if mq == q}
    for i in range(len(TIER_NAMES), len(values)):
        tiers[f"tier{i}"] = {m for m, mq in qualities.items()
                             if mq == values[i]}
    return tiers


# --------------------------------------------------------------------------- #
# explain
# --------------------------------------------------------------------------- #
def cmd_explain(args: argparse.Namespace) -> int:
    engine = pure_engine(quality_model=_quality_model_from(args))
    decision = engine.decide(build_request(args))
    print(decision.explain())
    return 0


# --------------------------------------------------------------------------- #
# calibrate
# --------------------------------------------------------------------------- #
def cmd_calibrate(args: argparse.Namespace) -> int:
    cases = load_cases(args.data)
    if not cases:
        print("no cases found in", args.data, file=sys.stderr)
        return 2

    base = pure_engine().config
    grid = [round(0.05 * i, 2) for i in range(20)]  # 0.00 .. 0.95
    target = args.target_strong_pct

    rows: list[tuple[float, float, int]] = []  # (threshold, strong_share, unroutable)
    for threshold in grid:
        engine = pure_engine(RouterConfig(
            weights=replace(base.weights, min_quality=threshold)))
        strong_hits = 0
        unroutable = 0
        for _, meta, msgs in cases:
            req = _case_request(meta, msgs, args.workload)
            strong = _strong_models(engine, req.workload)
            try:
                d = engine.decide(req)
            except RuntimeError:
                unroutable += 1
                continue
            if d.model_id in strong:
                strong_hits += 1
        share = strong_hits / len(cases)
        rows.append((threshold, share, unroutable))

    valid = [r for r in rows if r[2] < len(cases)]
    if not valid:
        print("every threshold unrouted every case — the quality floor exceeds "
              "all bundled quality priors", file=sys.stderr)
        return 2

    # Closest share to the target; ties resolve toward the HIGHER floor, which
    # is the more conservative operating point.
    best = min(valid, key=lambda r: (abs(r[1] - target), -r[0]))

    if not args.quiet:
        print(f"{'min_quality':>12} {'strong_share':>13} {'unroutable':>11}")
        for t, share, unroutable in rows:
            marker = "  <-- calibrated" if t == best[0] else ""
            print(f"{t:>12.2f} {share:>13.3f} {unroutable:>11}{marker}")

    print(f"\ncalibrated min_quality = {best[0]:.2f} "
          f"(target strong-model share {target:.2f}, achieved {best[1]:.3f} "
          f"on {len(cases)} cases)")
    print("set it with: RouterConfig(weights=Weights(min_quality="
          f"{best[0]}))")
    return 0


# --------------------------------------------------------------------------- #
# eval — the CI gate
# --------------------------------------------------------------------------- #
#: Float tolerance for baseline comparisons. The suite is deterministic, so
#: identical engine+cases reproduce identical numbers bit-for-bit; anything
#: beyond tolerance is a real change (cases, cards, or policy) and MUST gate.
_EPS = 1e-9


def _fmt(value: float | None, spec: str = ".3f") -> str:
    """Format a possibly-None metric (nothing routed yet) without crashing."""
    return f"{value:{spec}}" if value is not None else "n/a"


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _pair_set_json(pairs: Iterable[tuple[str, str]]) -> str:
    """The set of pairs as JSON, in the order of Node's sort (UTF-16)."""
    return "[" + ",".join(sorted(map(_compact_json, pairs),
                                 key=lambda pair: pair.encode("utf-16-be"))) + "]"


def _p95(values: Sequence[float]) -> float:
    """Nearest-rank p95 (the plain quantiles() interpolation surprises nobody
    with small n)."""
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(len(ordered) * 0.95 + 0.999) - 1))
    return ordered[idx]


def evaluate_cases(router: Router,
                   cases: Sequence[tuple[int, Mapping[str, Any],
                                            tuple[Message, ...]]],
                   *, default_workload: str = "chat",
                   measure_latency: bool = True,
                   verbose: bool = False) -> dict[str, Any]:
    """Run every case through the router and produce the eval report.

    Runs on `Router.pure` (not the bare PolicyEngine) so session sequences
    exercise the real affinity path: decide + note_decision is exactly the
    sidecar's pattern, so turn 2+ of a shared session_id is sticky the same
    way production turns are.

    Metrics follow the research dossier (research/04 §4.3): best-selection
    rate (RouterArena's optimal-acc), cost vs the frontier-only baseline (the
    explicit trade), per-workload quality (per-route, not aggregate),
    stickiness on session sequences, and robustness on perturbation pairs.
    Latency is wall-clock and excluded from every baseline comparison.
    """
    mix: dict[str, int] = {}
    per_wl: dict[str, dict[str, Any]] = {}
    wl_q: dict[str, list[float]] = {}
    qualities: list[float] = []
    chosen_cost = 0.0
    frontier_cost = 0.0
    best_selection_hits = 0
    latencies: list[float] = []
    misroutes: list[str] = []
    workload_mismatches: list[str] = []
    tier_violations: list[str] = []
    pair_violations: list[str] = []
    unroutable: list[int] = []
    reused = switched = sequence_turns = 0
    stickiness_violations: list[str] = []
    pair_picks: dict[str, list[tuple[str, str]]] = {}

    def wl_bucket(workload: str) -> dict[str, Any]:
        if workload not in per_wl:
            per_wl[workload] = {"n": 0, "avg_quality": 0.0, "mix": {},
                                "misroutes": 0, "tier_violations": 0}
        return per_wl[workload]

    for lineno, meta, msgs in cases:
        req = _case_request(meta, msgs, default_workload)
        try:
            router.engine.validate_allowed_pairs(req)
        except ValueError as exc:
            raise ValueError(f"line {lineno}: {exc}") from None
        try:
            d = router.decide(req)
        except RuntimeError as exc:
            unroutable.append(lineno)
            if verbose:
                print(f"line {lineno}: UNROUTABLE: {exc}")
            continue
        # Pin the session for THIS turn so the next line of a shared sequence
        # is sticky — mirroring the decide-sidecar exactly.
        router.note_decision(req, d)

        # Decision latency: measured on a second decide() because the decision
        # is pure and deterministic — the reported number is real wall-clock.
        if measure_latency:
            import time
            t0 = time.perf_counter()
            router.decide(req)
            latencies.append((time.perf_counter() - t0) * 1000.0)

        card = router.prices.require(d.model_id)
        chosen = next(
            (c for c in d.candidates
             if c.model_id == d.model_id and c.backend_id == d.backend_id),
            None,
        )
        q = chosen.quality if chosen else card.quality(d.workload.value)
        qualities.append(q)
        chosen_cost += chosen.cost_usd if chosen else 0.0

        # Frontier-only baseline: what always-strongest would have cost on
        # THIS case's candidate pool (strongest = the best-quality candidate;
        # a tie takes the first, which is the engine's own tie-break order).
        oracle = max(d.candidates, key=lambda c: c.quality) if d.candidates \
            else None
        if oracle is not None:
            frontier_cost += oracle.cost_usd
            if chosen is not None and chosen.quality >= oracle.quality - _EPS:
                best_selection_hits += 1

        wl = d.workload.value
        bucket = wl_bucket(wl)
        bucket["n"] += 1
        bucket["mix"][d.model_id] = bucket["mix"].get(d.model_id, 0) + 1
        wl_q.setdefault(wl, []).append(q)

        mix[d.model_id] = mix.get(d.model_id, 0) + 1
        if verbose:
            print(f"line {lineno}: {d.model_id}@{d.backend_id} q={q:.2f}")
        expected = meta.get("expected_model")
        if expected and d.model_id != expected:
            misroutes.append(f"line {lineno}: expected {expected}, got {d.model_id}")
            bucket["misroutes"] += 1
        expected_backend = meta.get("expected_backend")
        if expected_backend and d.backend_id != expected_backend:
            pair_violations.append(
                f"line {lineno}: expected backend {_compact_json(expected_backend)}, "
                f"got {_compact_json(d.backend_id)}")
        if "expected_candidate_pairs" in meta:
            want = _pairs(meta["expected_candidate_pairs"])
            got = {(c.model_id, c.backend_id) for c in d.candidates}
            if got != want:
                pair_violations.append(
                    f"line {lineno}: expected candidate pairs "
                    f"{_pair_set_json(want)}, got {_pair_set_json(got)}")
        expected_wl = meta.get("expected_workload")
        if expected_wl and d.workload.value != str(expected_wl):
            workload_mismatches.append(
                f"line {lineno}: expected workload {expected_wl}, "
                f"resolved {d.workload.value} "
                f"(source={d.workload_source.value})")
        tier = meta.get("expected_tier")
        if tier:
            tiers = _tier_models(router.engine, d.workload)
            if d.model_id not in tiers.get(str(tier), set()):
                members = ", ".join(sorted(tiers.get(str(tier), set()))) or "?"
                tier_violations.append(
                    f"line {lineno}: expected tier {tier} ({members}), "
                    f"got {d.model_id}")
                bucket["tier_violations"] += 1
        if "expect_reused_session" in meta or "expect_switch" in meta:
            sequence_turns += 1
            if d.reused_session:
                reused += 1
            if d.switched:
                switched += 1
            want_reused = bool(meta.get("expect_reused_session", False))
            if want_reused and not d.reused_session:
                stickiness_violations.append(
                    f"line {lineno}: expected a reused session, was cold")
            expect_switch = meta.get("expect_switch")
            if expect_switch is not None and d.switched != bool(expect_switch):
                stickiness_violations.append(
                    f"line {lineno}: expected switched={bool(expect_switch)}, "
                    f"got {d.switched}")
        pair_id = meta.get("pair_id")
        if pair_id:
            pair_picks.setdefault(str(pair_id), []).append(
                (d.model_id, d.backend_id))

    for wl, qs in wl_q.items():
        per_wl[wl]["avg_quality"] = round(statistics.mean(qs), 4)

    p50 = statistics.median(latencies) if latencies else float("nan")
    p95 = _p95(latencies) if latencies else float("nan")
    avg_q = statistics.mean(qualities) if qualities else 0.0

    pair_agreed = 0
    for picks in pair_picks.values():
        if len(picks) >= 2 and all(p == picks[0] for p in picks[1:]):
            pair_agreed += 1

    savings = (round((frontier_cost - chosen_cost) / frontier_cost * 100.0, 2)
               if frontier_cost > 0 else None)

    report = {
        "schema": "llmrouter-eval-v1",
        "cases": len(cases),
        "routed": len(qualities),
        "unroutable": unroutable,
        "routing_mix": mix,
        "avg_quality": round(avg_q, 4),
        "best_selection_rate": round(best_selection_hits / len(qualities), 4)
                               if qualities else None,
        "est_cost_usd": round(chosen_cost, 6),
        "est_cost_frontier_baseline_usd": round(frontier_cost, 6),
        "savings_vs_frontier_pct": savings,
        "per_workload": per_wl,
        "decision_p50_ms": round(p50, 3) if p50 == p50 else None,
        "decision_p95_ms": round(p95, 3) if p95 == p95 else None,
        "misroutes": misroutes,
        "workload_mismatches": workload_mismatches,
        "tier_violations": tier_violations,
        "stickiness": {
            "asserted_turns": sequence_turns,
            "reused": reused,
            "switched": switched,
            "violations": stickiness_violations,
        },
        "robustness": {
            "pairs": len(pair_picks),
            "agreed": pair_agreed,
            "agreement_rate": round(pair_agreed / len(pair_picks), 4)
                              if pair_picks else None,
        },
    }
    # Only with a pair assertion, so that other reports keep their fields.
    if any("expected_backend" in meta or "expected_candidate_pairs" in meta
           for _, meta, _ in cases):
        report["pair_violations"] = pair_violations
    return report


def _baseline_failures(report: Mapping[str, Any],
                       baseline: Mapping[str, Any]) -> list[str]:
    """Named diffs between the current report and a committed baseline.

    Quality/selection/savings/robustness must not drop; violation and
    unroutable counts must not grow. Latency is deliberately NOT compared —
    it is wall-clock and machine-dependent (the --ci latency alarm covers it).
    """
    failures: list[str] = []

    def cur(key: str, default: Any = None) -> Any:
        return report.get(key, default)

    def base(key: str, default: Any = None) -> Any:
        return baseline.get(key, default)

    bq, cq = base("avg_quality"), cur("avg_quality")
    if bq is not None and cq is not None and cq < bq - _EPS:
        failures.append(f"avg_quality regressed: {cq} < baseline {bq}")

    br, cr = base("best_selection_rate"), cur("best_selection_rate")
    if br is not None and cr is not None and cr < br - _EPS:
        failures.append(f"best_selection_rate regressed: {cr} < baseline {br}")

    bs, cs = base("savings_vs_frontier_pct"), cur("savings_vs_frontier_pct")
    if bs is not None and cs is not None and cs < bs - _EPS:
        failures.append(
            f"savings_vs_frontier_pct regressed: {cs}% < baseline {bs}%")

    ra, rr = base("robustness", {}).get("agreement_rate"), \
        cur("robustness", {}).get("agreement_rate")
    if ra is not None and rr is not None and rr < ra - _EPS:
        failures.append(f"robustness agreement regressed: {rr} < baseline {ra}")

    for key in ("misroutes", "tier_violations", "workload_mismatches",
                "pair_violations", "unroutable"):
        b, c = base(key) or [], cur(key) or []
        if len(c) > len(b):
            failures.append(f"{key} grew: {len(c)} vs baseline {len(b)}")

    sv = base("stickiness", {}).get("violations") or []
    cv = cur("stickiness", {}).get("violations") or []
    if len(cv) > len(sv):
        failures.append(
            f"stickiness violations grew: {len(cv)} vs baseline {len(sv)}")

    return failures


def _unique_baseline_fields(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate baseline field")
        result[key] = value
    return result


def _read_baseline(path: str) -> dict[str, Any]:
    def nonfinite(_value: str) -> None:
        raise ValueError("invalid baseline number")

    with open(path, encoding="utf-8") as stream:
        baseline = json.load(stream, object_pairs_hook=_unique_baseline_fields,
                             parse_constant=nonfinite)
    if not isinstance(baseline, dict):
        raise ValueError("baseline must be an object")
    return baseline


def _valid_scoped_baseline(baseline: Mapping[str, Any]) -> bool:
    """Require the drift-bearing fields, not merely a matching fingerprint."""
    def number(value: Any) -> bool:
        try:
            return type(value) in (float, int) and math.isfinite(value)
        except OverflowError:
            return False

    def metric(row: Mapping[str, Any], key: str) -> bool:
        return key in row and (row[key] is None or number(row[key]))

    robust, sticky = baseline.get("robustness"), baseline.get("stickiness")
    return (
        baseline.get("schema") == "llmrouter-eval-v1"
        and number(baseline.get("avg_quality"))
        and metric(baseline, "best_selection_rate")
        and metric(baseline, "savings_vs_frontier_pct")
        and isinstance(robust, dict) and metric(robust, "agreement_rate")
        and isinstance(sticky, dict) and isinstance(sticky.get("violations"), list)
        and all(isinstance(baseline.get(key), list)
                for key in ("misroutes", "tier_violations", "workload_mismatches", "unroutable"))
        and isinstance(baseline.get("pair_violations", []), list)
    )


def cmd_eval(args: argparse.Namespace) -> int:
    paths = args.fleet_config or []
    if len(paths) > 1 or (paths and not paths[0]):
        print("error: --fleet-config requires one path", file=sys.stderr)
        return 2
    if args.baseline == "" or args.write_baseline == "":
        print("error: baseline options require a file path", file=sys.stderr)
        return 2

    base = RouterConfig() if paths else pure_engine().config
    config = RouterConfig(weights=replace(base.weights, min_quality=args.min_quality))
    fleet_digest = None
    if paths:
        try:
            prices, backends, fleet_digest = load_fleet_with_digest(paths[0])
        except (OSError, ValueError, RecursionError):
            print("error: cannot read fleet config", file=sys.stderr)
            return 2
        router = Router(prices=prices, backends=backends, config=config,
                        quality_model=_quality_model_from(args))
    else:
        router = Router.pure(config=config, quality_model=_quality_model_from(args))

    # Read the comparison baseline before writing anything. The input and
    # output paths may be the same, and a scoped baseline must not be replaced
    # merely because a different fleet was accidentally selected.
    baseline = None
    if args.baseline and (args.ci or fleet_digest is not None):
        try:
            baseline = _read_baseline(args.baseline)
        except (OSError, ValueError, RecursionError):
            print("error: cannot read baseline", file=sys.stderr)
            return 2
        if (fleet_digest is None and "fleet_config_sha256" in baseline
                or fleet_digest is not None and baseline.get("fleet_config_sha256") != fleet_digest):
            print("error: baseline fleet scope does not match selected fleet", file=sys.stderr)
            return 2
        if fleet_digest is not None and not _valid_scoped_baseline(baseline):
            print("error: cannot read baseline", file=sys.stderr)
            return 2

    cases = load_cases(args.data)
    if not cases:
        print("no cases found in", args.data, file=sys.stderr)
        return 2

    report = evaluate_cases(router, cases, default_workload=args.workload,
                            verbose=args.verbose)
    if fleet_digest is not None:
        report["fleet_config_sha256"] = fleet_digest

    if args.write_baseline:
        with open(args.write_baseline, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, sort_keys=True)
            f.write("\n")
        print(f"baseline written -> {args.write_baseline}")

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        mix = report["routing_mix"]
        print(f"cases: {report['cases']}  routed: {report['routed']}  "
              f"unroutable: {len(report['unroutable'])}")
        print(f"routing mix: {json.dumps(mix, sort_keys=True)}")
        print(f"avg quality: {report['avg_quality']:.3f}  "
              f"best-selection: {_fmt(report['best_selection_rate'])}  "
              f"est cost: ${report['est_cost_usd']:.5f}")
        if report["savings_vs_frontier_pct"] is not None:
            print(
                f"vs frontier-only baseline: "
                f"${report['est_cost_frontier_baseline_usd']:.5f} -> "
                f"${report['est_cost_usd']:.5f} "
                f"({report['savings_vs_frontier_pct']:.1f}% saved)")
        print(f"decision p50: {_fmt(report['decision_p50_ms'], '.2f')}ms  "
              f"p95: {_fmt(report['decision_p95_ms'], '.2f')}ms")
        for key, label in (("misroutes", "misroutes"),
                           ("workload_mismatches", "workload mismatches"),
                           ("tier_violations", "tier violations"),
                           ("pair_violations", "pair violations")):
            items = report.get(key)
            if items:
                print(f"{label} ({len(items)}):")
                for m in items[:10]:
                    print(f"  {m}")
        s = report["stickiness"]
        if s["violations"]:
            print(f"stickiness violations ({len(s['violations'])}):")
            for m in s["violations"][:10]:
                print(f"  {m}")
        r = report["robustness"]
        if r["pairs"]:
            print(f"robustness pairs: {r['agreed']}/{r['pairs']} agreed")

    if args.ci:
        failures: list[str] = []
        if report["routed"] and report["avg_quality"] < args.quality_floor:
            failures.append(
                f"avg quality {report['avg_quality']:.3f} < floor "
                f"{args.quality_floor:.3f}")
        if report["unroutable"]:
            failures.append(
                f"{len(report['unroutable'])} case(s) unroutable")
        if report["misroutes"] and args.fail_on_misroute:
            failures.append(
                f"{len(report['misroutes'])} misroute(s) vs expected_model")
        if report["tier_violations"]:
            failures.append(
                f"{len(report['tier_violations'])} tier violation(s)")
        if report["workload_mismatches"]:
            failures.append(
                f"{len(report['workload_mismatches'])} workload mismatch(es)")
        if report.get("pair_violations"):
            failures.append(
                f"{len(report['pair_violations'])} pair violation(s)")
        s = report["stickiness"]
        if s["violations"]:
            failures.append(f"{len(s['violations'])} stickiness violation(s)")
        r = report["robustness"]
        if r["pairs"] and r["agreed"] < r["pairs"]:
            failures.append(
                f"{r['pairs'] - r['agreed']} robustness pair(s) disagree")
        p50 = report["decision_p50_ms"]
        if p50 is not None and p50 > DECISION_LATENCY_ALARM_MS:
            failures.append(
                f"decision p50 {p50:.2f}ms > {DECISION_LATENCY_ALARM_MS:.0f}ms")

        if baseline is not None:
            failures.extend(_baseline_failures(report, baseline))
            gate_label = f"CI gate vs baseline {args.baseline}"
        else:
            gate_label = "CI gate"

        if args.json and failures:
            print(json.dumps({"gate": "failed", "failures": failures},
                             indent=2))
        elif args.json:
            print(json.dumps({"gate": "passed"}, indent=2))
        elif failures:
            print(f"{gate_label} FAILED: " + "; ".join(failures))
            return 1
        else:
            print(f"{gate_label} passed "
                  f"(floor {args.quality_floor:.2f}, "
                  f"latency <{DECISION_LATENCY_ALARM_MS:.0f}ms)")
        if failures:
            return 1
    return 0


# --------------------------------------------------------------------------- #
# train — the feedback loop's offline half
# --------------------------------------------------------------------------- #
def cmd_train(args: argparse.Namespace) -> int:
    checkpoint_format = PORTABLE_CHECKPOINT_FORMAT if args.portable else CHECKPOINT_FORMAT
    samples = load_feedback(args.data, checkpoint_format=checkpoint_format,
                            require_group=args.group_holdout)
    if not samples:
        print("no feedback samples found in", args.data, file=sys.stderr)
        return 2
    model, reports = train_heads(
        samples, epochs=args.epochs, lr=args.lr, l2=args.l2,
        holdout=args.holdout, min_samples=args.min_samples, seed=args.seed,
        shrinkage_k=args.shrinkage_k, checkpoint_format=checkpoint_format,
        group_holdout=args.group_holdout,
    )
    if not model.heads:
        print(f"no model reached min_samples={args.min_samples} — the "
              "checkpoint is empty and every decision keeps its prior",
              file=sys.stderr)
    if not args.quiet:
        print(f"samples: {len(samples)}  heads trained: {len(model.heads)}\n")
        if args.group_holdout:
            total = count_split(samples, held_out_groups(samples, holdout=args.holdout, seed=args.seed))
            print(f"training: {total.train_rows} rows in {total.train_groups} groups  "
                  f"held out: {total.holdout_rows} rows in {total.holdout_groups} groups\n")
        print(f"{'model':>24} {'n':>5} {'mean y':>7} "
              f"{'train acc':>9} {'eval acc':>9}"
              + (f" {'train rows/groups':>18} {'held-out rows/groups':>21}" if args.group_holdout else ""))
        for r in sorted(reports, key=lambda r: r.model_id):
            ev = f"{r.eval_accuracy:.3f}" if r.eval_accuracy is not None else "  n/a"
            ta = f"{r.train_accuracy:.3f}" if r.train_accuracy is not None else "  n/a"
            sides = ""
            if r.split is not None:
                sides = (f" {f'{r.split.train_rows}/{r.split.train_groups}':>18}"
                         f" {f'{r.split.holdout_rows}/{r.split.holdout_groups}':>21}")
                if r.train_accuracy is None:
                    sides += "  no head: too few training rows, keeps its prior"
            print(f"{r.model_id:>24} {r.samples:>5} {r.mean_outcome:>7.3f} "
                  f"{ta:>9} {ev:>9}{sides}")
        print(f"\nmax shrinkage lambda (trust in the learned delta at the "
              f"best-sampled head): "
              f"{max((h.samples / (h.samples + model.shrinkage_k) for h in model.heads.values()), default=0.0):.2f}")
    model.save(args.out)
    print(f"wrote {len(model.heads)} quality head(s) -> {args.out}")
    print('use it: Router.with_defaults(quality_model=QualityModel.load('
          f'"{args.out}"))')
    return 0


# --------------------------------------------------------------------------- #
# trace — the flight-recorder inspector
# --------------------------------------------------------------------------- #
def cmd_trace(args: argparse.Namespace) -> int:
    path = args.file
    if args.action == "summarize":
        report = summarize(path)
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            events = report["events"]
            print(f"window: {report['first_ts']} -> {report['last_ts']}")
            print(f"events: " + "  ".join(
                f"{k}={v}" for k, v in sorted(events.items())))
            print(f"routing mix: {json.dumps(report['routing_mix'])}")
            print(f"workloads:   {json.dumps(report['per_workload'])}")
            cache = report["cache"]
            hit = (f"{cache['hit_rate'] * 100:.1f}%"
                   if cache["hit_rate"] is not None else "n/a")
            print(f"cache: read={cache['read_tokens']:,} "
                  f"write={cache['write_tokens']:,} hit={hit}")
            from .traceview import format_cost_subtotal
            coverage = report["cost_coverage"]
            print(f"modeled cost subtotal: {format_cost_subtotal(report['cost_usd'])} "
                  f"({coverage['priced_rows']}/{coverage['usage_rows']} usage rows priced; "
                  "not billed cost)")
            lat = report["latency_ms"]
            if lat["n"]:
                print(f"latency (measured): p50={lat['p50']:.1f}ms "
                      f"p95={lat['p95']:.1f}ms over {lat['n']} usage events")
            sess = report["sessions"]
            print(f"sessions: {sess['distinct']} distinct, "
                  f"{sess['reused_turns']} reused turns, "
                  f"{sess['switches']} switches")
            outcomes = report["outcomes"]
            if outcomes["count"]:
                print(f"feedback: {outcomes['count']} rows, "
                      f"mean outcome {outcomes['mean']}")
            if report["top_reasons"]:
                print("top reasons:")
                for r, n in report["top_reasons"][:5]:
                    print(f"  {n:>6}  {r}")
        return 0

    if args.action == "tail":
        n = max(1, args.lines)
        recent: list[dict] = []
        if not args.follow:
            for row in iter_events(path):
                recent.append(row)
                if len(recent) > n:
                    recent.pop(0)
            for row in recent:
                print(json.dumps(row, sort_keys=True))
            return 0
        # follow: print the existing tail first, then stream live
        for row in iter_events(path):
            recent.append(row)
            if len(recent) > n:
                recent.pop(0)
        for row in recent:
            print(json.dumps(row, sort_keys=True), flush=True)
        from .traceview import follow_events
        try:
            for row in follow_events(path):
                print(json.dumps(row, sort_keys=True), flush=True)
        except KeyboardInterrupt:
            print("\nstopped")
        return 0

    if args.action == "show":
        found = find_event(path, line_no=args.line,
                           request_id=args.request_id)
        if found is None:
            needle = (f"line {args.line}" if args.line is not None
                      else f"request_id {args.request_id}")
            print(f"no event matches {needle}", file=sys.stderr)
            return 1
        global_no, row = found
        print(f"# event {global_no}")
        print(json.dumps(row, indent=2, sort_keys=True))
        return 0

    if args.action == "export":
        if args.out is None:
            print("export needs --out PATH", file=sys.stderr)
            return 2
        rows = export_csv(path, args.out)
        print(f"wrote {rows} decision row(s) -> {args.out}")
        return 0

    if args.action == "report":
        html = render_report_html(summarize(path))
        out = args.out or "llmrouter-trace-report.html"
        with open(out, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"report written -> {out}")
        if args.open:
            import webbrowser
            webbrowser.open(f"file://{os.path.abspath(out)}")
        return 0

    return 2  # argparse constrains action; unreachable


def _cmd_trace(args: argparse.Namespace) -> int:
    try:
        return cmd_trace(args)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


# --------------------------------------------------------------------------- #
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m llmrouter",
        description="Cache-aware LLM routing — decision-layer CLI "
                    "(no network, no keys)",
    )
    parser.add_argument("--version", action="version",
                        version=f"llmrouter {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("explain", help="route one prompt and explain it")
    p.add_argument("--prompt", required=True)
    p.add_argument("--system", default=None)
    p.add_argument("--workload", default=None,
                   choices=[w.value for w in WorkloadClass])
    p.add_argument("--session-id", default=None)
    p.add_argument("--tools", default=None,
                   help="path to a JSON array of tool schemas")
    p.add_argument("--quality-model", default=None,
                   help="quality checkpoint from `llmrouter train`")
    p.set_defaults(func=cmd_explain)

    p = sub.add_parser("calibrate",
                       help="pick the quality floor hitting a target "
                            "strong-model share")
    p.add_argument("--data", required=True,
                   help="JSONL case file ('-' for stdin)")
    p.add_argument("--target-strong-pct", type=float, default=0.5)
    p.add_argument("--workload", default="auto",
                   help="default workload for cases without one ('auto' lets "
                        "the resolver infer it)")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_calibrate)

    p = sub.add_parser("eval", allow_abbrev=False,
                       help="run labeled cases; --ci gates on the quality floor")
    p.add_argument("--data", required=True)
    p.add_argument("--workload", default="auto",
                   help="default workload for cases without one ('auto' lets "
                        "the resolver infer it)")
    p.add_argument("--min-quality", type=float, default=0.0,
                   help="the operating point under test")
    p.add_argument("--quality-floor", type=float, default=0.75)
    p.add_argument("--ci", action="store_true",
                   help="exit 1 when quality/latency gates fail")
    p.add_argument("--fail-on-misroute", action="store_true",
                   help="also fail when expected_model disagrees")
    p.add_argument("--baseline", default=None,
                   help="drift gate: compare against a committed eval report; "
                        "regressions fail the run")
    p.add_argument("--write-baseline", default=None, dest="write_baseline",
                   help="write the report as the new baseline (use to accept "
                        "an intentional change)")
    p.add_argument("--json", action="store_true",
                   help="machine-readable report (CI artifact)")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--quality-model", default=None,
                   help="score with trained quality heads from a checkpoint")
    p.add_argument("--fleet-config", action="append", default=None, metavar="FILE",
                   help="evaluate a validated local fleet instead of bundled defaults")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("train",
                       help="fit per-model logistic quality heads from "
                            "feedback JSONL and write a checkpoint")
    p.add_argument("--data", required=True,
                   help="feedback JSONL ('-' for stdin); rows are pointwise "
                        "(model+outcome) or pairwise (model_a+model_b+winner)")
    p.add_argument("--out", default="quality.json")
    p.add_argument("--portable", action="store_true",
                   help="train a v2 checkpoint with portable Python/Node features (retrain; not a v1 relabel)")
    p.add_argument("--epochs", type=int, default=200)
    p.add_argument("--lr", type=float, default=0.25)
    p.add_argument("--l2", type=float, default=1e-4)
    p.add_argument("--holdout", type=float, default=0.2,
                   help="share held out for eval acc: rows of each model, or dataset "
                        "groups with --group-holdout (default 0.2)")
    p.add_argument("--group-holdout", action="store_true",
                   help="hold out whole dataset groups, the same for every model: each row "
                        "needs an opaque \"group\" string, and only training rows count "
                        "for a head's samples and --min-samples")
    p.add_argument("--min-samples", type=int, default=8,
                   help="models below this sample count keep the prior")
    p.add_argument("--shrinkage-k", type=float, default=20.0)
    p.add_argument("--seed", type=int, default=13)
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_train)

    p = sub.add_parser("serve",
                       help="run the decision engine as an HTTP decide-sidecar "
                            "(POST /decide, GET /stats, GET /healthz)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--token", default=None,
                   help="require Authorization: Bearer <token>")
    p.add_argument("--quality-model", default=None,
                   help="score with trained quality heads from a checkpoint")
    p.add_argument("--identity-scheme", choices=("legacy-v1", "canonical-v2"),
                   default="legacy-v1")
    p.add_argument("--identity-namespace", default=None,
                   help="trusted operator namespace for canonical-v2")
    p.add_argument("--fleet-config", default=None, metavar="FILE",
                   help="explicit operator fleet JSON (no bundled defaults)")
    p.add_argument("--state", default=None,
                   help="JSON file for durable session/health state")
    p.add_argument("--trace", default=None,
                   help="append every decision/usage/feedback event to "
                        "this JSONL flight-recorder file")
    p.add_argument("--trace-max-mb", type=float, default=32.0,
                   dest="trace_max_mb",
                   help="rotate the trace past this many MB (default 32)")
    p.add_argument("--trace-files", type=int, default=10, dest="trace_files",
                   help="gzipped history segments to keep (default 10)")
    p.add_argument("--trace-sample", type=int, default=1, dest="trace_sample",
                   help="trace every Nth decision when N > 1")
    p.add_argument("--trace-redact", action="store_true", dest="trace_redact",
                   help="replace prompt text with a sha256 prefix")
    p.add_argument("--max-connections", type=int, default=256,
                   help="maximum admitted HTTP sockets (default 256)")
    p.add_argument("--read-timeout-s", type=float, default=15,
                   help="absolute header/body read timeout in seconds (default 15)")
    p.add_argument("--outcomes-v2", action="store_true",
                   help="enable authenticated stateless decision/attempt feedback v2")
    p.add_argument("--outcomes-ttl-s", type=float, default=3600)
    p.add_argument("--outcomes-max-decisions", type=int, default=1024)
    p.add_argument("--outcomes-max-pairs", type=int, default=64)
    p.add_argument("--outcomes-max-attempts", type=int, default=16)
    p.add_argument("--verbose", action="store_true")
    from .serve import add_affinity_arguments
    add_affinity_arguments(p)
    p.set_defaults(func=_cmd_serve)

    p = sub.add_parser("trace",
                       help="inspect a JSONL flight-recorder file "
                            "(written by Router(trace=...) or `serve --trace`)")
    p.add_argument("action",
                   choices=["summarize", "tail", "show", "export", "report"])
    p.add_argument("file")
    p.add_argument("--lines", type=int, default=20,
                   help="tail: how many events")
    p.add_argument("--follow", action="store_true",
                   help="tail: keep streaming as events arrive (tail -f)")
    p.add_argument("--line", type=int, default=None,
                   help="show: physical event number")
    p.add_argument("--request-id", default=None, dest="request_id",
                   help="show: the event tagged with this gateway request id")
    p.add_argument("--out", "--html", default=None, dest="out",
                   help="export/report: output path")
    p.add_argument("--open", action="store_true",
                   help="report: open the HTML in a browser")
    p.add_argument("--json", action="store_true",
                   help="summarize: machine-readable report")
    p.set_defaults(func=_cmd_trace)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _cmd_serve(args: argparse.Namespace) -> int:
    from .serve import cmd_serve
    return cmd_serve(args)


__all__ = ["main", "pure_engine", "load_cases", "build_request"]
