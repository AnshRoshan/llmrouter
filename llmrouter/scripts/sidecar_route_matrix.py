"""Deterministic stateful safety matrix for both actual CLI sidecars.

Executed from sidecar_http_parity.py (also independently runnable). The
synthetic fleet uses cache-neutral prices to make the cost oracle independent
of the scorer's affinity, timing, and ranking. The fixture still has eligible
warm prefixes and measured feedback, so stale pin/learning paths are active.
Only gateway-scoped *synthetic* session IDs are used: legacy v1 does not
authenticate tenants or verify delivery. No provider or other external calls.
"""
from __future__ import annotations

from fractions import Fraction
import json
import math
from pathlib import Path
import tempfile

from sidecar_http_parity import call, feedback, launch, load_state

SEED = 0xA771F17
GENERATED_CASES = 40
CACHE_OBSERVATION = {"input_tokens": 4, "output_tokens": 20,
                     "cache_read_tokens": 450, "cache_write_tokens": 150}
STALE_OBSERVATION = {"input_tokens": 4, "output_tokens": 20,
                     "cache_read_tokens": 0, "cache_write_tokens": 600}


def fleet() -> dict:
    # The decimal USD/Mtok rates and factors are invented. Every model's
    # minimum, tool support and model-level residency are explicit. Shared
    # backends introduce tempting but unauthorized cross-product pairs.
    model_specs = [
        ("economy", 2, 2, 4800, False, ["us"], .65),
        ("tools", 4, 4, 5300, True, ["eu"], .8),
        ("frontier", 8, 6, 16000, True, ["us", "eu"], .95),
        ("batch", 2, 4, 12000, False, ["eu"], .9),
    ]
    backend_specs = [
        ("edge", ["economy", "tools"], .5),
        ("shared", ["economy", "tools", "frontier", "batch"], 1),
        ("peer", ["tools", "frontier"], .5),
        ("expensive", ["frontier", "batch"], 2),
        ("tempting", ["economy", "batch"], .25),
    ]
    return {
        "schema": "llmrouter-fleet-v1",
        "models": [{
            "model_id": name, "input_per_mtok": input_rate,
            "output_per_mtok": output_rate, "context_window": window,
            "supports_tools": tools, "supports_vision": False,
            "residency_tags": residency, "p50_latency_ms": 100,
            "quality_prior": dict.fromkeys(
                ("agent", "chat", "rag", "batch", "code", "vision", "unknown"),
                quality),
            # Affinity and cost intentionally independent in this fixture;
            # predicted ordinary/read/write prices are equal.
            "cache": {"read_mult": 1, "write_mult_5m": 1, "write_mult_1h": 1,
                      "min_cacheable_tokens": 500, "ttl_options": ["5m"],
                      "ttl_refreshes_on_hit": True, "supports_mixed_ttl": False,
                      "max_breakpoints": 1},
        } for name, input_rate, output_rate, window, tools, residency, quality in model_specs],
        "backends": [{"backend_id": name, "models": models,
                      "deployment": "api", "cost_factor": factor}
                     for name, models, factor in backend_specs],
    }


def configured_pairs(config):
    return sorted((model, backend["backend_id"])
                  for backend in config["backends"] for model in backend["models"])


def cases(config):
    pairs = configured_pairs(config)
    all_but_tempting = [pair for pair in pairs if pair[1] != "tempting"]
    # Named controls guarantee coverage independently of the generated masks.
    # Tuple: label, current pin, allowed pairs, allowed models, residency,
    # tools required, system text characters, cap mode.
    yield ("no-cross-product", ("frontier", "expensive"),
           [("tools", "shared"), ("frontier", "peer")], [], [], False, 2400, "zero")
    yield ("same-model-revoke", ("tools", "edge"),
           [("tools", "peer")], [], [], True, 2400, "none")
    yield ("same-price-pinned-tie", ("tools", "peer"),
           [("tools", "edge"), ("tools", "peer")], [], [], True, 2400, "zero")
    yield ("impossible-cap-beats-warm-expensive", ("frontier", "expensive"),
           all_but_tempting, [], [], False, 2400, "zero")
    yield ("affordable-subset", ("frontier", "expensive"),
           all_but_tempting, [], [], False, 2400, "partial")
    yield ("empty-pair-set", ("tools", "edge"), [], [], [], False, 2400, "none")
    yield ("intersect-models", ("tools", "edge"),
           [("tools", "peer"), ("frontier", "peer")], ["batch"], [], False, 2400, "zero")
    yield ("tools-denied", ("economy", "edge"),
           [("economy", "edge"), ("batch", "shared")], [], [], True, 2400, "zero")
    yield ("residency-denied", ("economy", "edge"),
           [("economy", "edge")], [], ["eu"], False, 2400, "zero")
    yield ("context-at-headroom", ("economy", "edge"),
           [("economy", "edge"), ("tools", "peer")], [], [], False, 4800, "none")
    yield ("context-over-headroom", ("tools", "edge"),
           [("tools", "edge")], [], [], True, 4804, "zero")
    yield ("unknown-exact-mapping", ("tools", "edge"),
           [("tools", "edge"), ("economy", "peer")], [], [], False, 2400, "none")
    yield ("unknown-model", ("tools", "edge"),
           [("missing", "edge")], [], [], False, 2400, "zero")

    # Use a specified LCG and high bits, not runtime-specific random sampling;
    # failure labels reproduce across supported Python versions. Each row
    # intersects one or more constraints over the configured exact fleet.
    value = SEED

    def next_int(limit):
        nonlocal value
        value = (1664525 * value + 1013904223) & 0xffffffff
        return (value >> 16) % limit

    models = sorted(model["model_id"] for model in config["models"])
    for i in range(GENERATED_CASES):
        pin = pairs[next_int(len(pairs))]
        allow = [pair for pair in pairs if next_int(3) != 0]
        model_allow = [model for model in models if next_int(2)]
        residency = [[], ["eu"], ["us"], ["eu", "us"]][next_int(4)]
        tools = bool(next_int(2))
        length = [2400, 4800, 4804][next_int(3)]
        cap = ["none", "zero", "partial"][next_int(3)]
        yield (f"seed-{SEED:x}-{i:02}", pin, allow, model_allow,
               residency, tools, length, cap)


def oracle(config, allow, models, residency, tools, system_chars, cap_mode):
    """Relational intersection and exact micro-USD arithmetic, no router imports."""
    known = set(configured_pairs(config))
    if not set(allow) <= known:
        return 400, {}, None, False
    by_model = {m["model_id"]: m for m in config["models"]}
    by_backend = {b["backend_id"]: b for b in config["backends"]}
    # Plain ASCII request has system_chars + 16 input characters, 4 chars per
    # estimated token, fixed 4096 output-headroom and 500 costed output tokens.
    tokens = Fraction(system_chars + 16, 4)
    eligible = {}
    for model, backend in allow:
        m = by_model[model]
        if (models and model not in models
                or tools and not m["supports_tools"]
                or not set(residency) <= set(m["residency_tags"])
                or tokens + 4096 > m["context_window"]):
            continue
        eligible[model, backend] = (
            tokens * Fraction(str(m["input_per_mtok"]))
            + 500 * Fraction(str(m["output_per_mtok"]))
        ) * Fraction(str(by_backend[backend]["cost_factor"]))

    if not eligible:
        return 422, {}, None, False
    if cap_mode == "none":
        return 200, eligible, None, False
    cap = Fraction(0)
    if cap_mode == "partial":
        ordered = sorted(set(eligible.values()))
        if len(ordered) == 1:
            cap = ordered[0] + 1
        else:
            # Strictly between adjacent costs, not a floating-point boundary.
            cap = (ordered[0] + ordered[1]) / 2
    under = {pair: price for pair, price in eligible.items() if price <= cap}
    return 200, under or eligible, cap, not under


def request(session, pairs, *, system_chars=2400, models=(), residency=(),
            tools=False, cap=None, usage=None):
    constraints = {"allowed_pairs": [
        {"model_id": model, "backend_id": backend} for model, backend in pairs],
        "allowed_models": list(models), "residency_tags": list(residency),
        "require_tools": tools}
    if cap is not None:
        constraints["max_cost_usd"] = float(cap / 1_000_000)
    payload = {
        "session_id": session,
        "workload": "chat", "expected_turns": 1, "expected_gap_s": 60,
        "messages": [{"role": "system", "content": "s" * system_chars},
                     {"role": "user", "content": "u" * 16}],
        "constraints": constraints,
    }
    if usage is not None:
        payload["observed_usage"] = usage
    return payload


def chosen(result):
    return result["model_id"], result["backend_id"]


def check_result(result, expected, *, label, request_id, reused):
    status, data, headers = result
    assert status == 200, (label, status, data)
    assert headers.get("X-Request-Id") == request_id, (label, headers)
    assert "allowed_pairs_v1" in headers.get("X-LLMRouter-Capabilities", "").split(","), label
    assert data["reused_session"] is reused, (label, data)
    actual = {chosen(candidate): candidate["cost_usd"] for candidate in data["candidates"]}
    assert len(actual) == len(data["candidates"]), (label, "duplicate candidate")
    assert actual.keys() == expected.keys(), (label, actual, expected)
    for pair, micro in expected.items():
        assert math.isclose(actual[pair], float(micro / 1_000_000), rel_tol=0, abs_tol=1e-12), (
            label, pair, actual[pair], micro)
    assert chosen(data) in expected, (label, data)
    return data


def state_projection(state, session):
    item = load_state(state)["sid:" + session]
    return {key: item[key] for key in (
        "pinned_model", "pinned_backend", "turns_seen", "turns_seen_semantics",
        "ewma_hits", "ewma_total", "observed_cache_hit_rate",
    )}


def run(runtime: str, folder: Path):
    config = fleet()
    config_path = folder / "route-matrix-fleet.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    state = folder / f"{runtime}-route-matrix-state.json"
    summary = {"accepted": 0, "invalid": 0, "unroutable": 0,
               "impossible_cap": 0, "affordable_subset": 0, "all_affordable_cap": 0, "repins": 0,
               "stale_feedback": 0}
    request_count = 0

    def send(base, payload):
        nonlocal request_count
        request_count += 1
        # Per-invocation correlation, never reuse a stable session ID as a
        # request ID. These opaque synthetic IDs are independent of tenant.
        payload["request_id"] = f"matrix-{request_count}"
        return call(base, "/decide", payload)

    def accepted(base, payload, expected, label, reused):
        return check_result(send(base, payload), expected, label=(runtime, label),
                            request_id=payload["request_id"], reused=reused)

    with launch(runtime, state, None, extra=("--fleet-config", str(config_path))) as base:
        for label, pin, allow, models, residency, tools, length, mode in cases(config):
            left = "tenant-a:" + label
            right = "tenant-b:" + label
            # Same suffix but distinct gateway-scoped opaque identities. A
            # second tenant's actual pin must remain independent of A.
            other_pin = ("frontier", "peer") if pin != ("frontier", "peer") else ("tools", "edge")
            initial = oracle(config, [pin], [], [], False, 2400, "none")[1]
            other = oracle(config, [other_pin], [], [], False, 2400, "none")[1]
            accepted(base, request(left, [pin]), initial, label + "-pin", False)
            accepted(base, request(right, [other_pin]), other, label + "-other", False)
            accepted(base, request(left, [pin], usage=CACHE_OBSERVATION), initial,
                     label + "-learn", True)
            feedback(state, hits=.225, weight=.3, turns=2, session=left)
            right_before = state_projection(state, right)
            assert (right_before["pinned_model"], right_before["pinned_backend"]) == other_pin
            assert right_before["turns_seen"] == 1 and right_before["ewma_total"] == 0

            status, expected, cap, impossible = oracle(
                config, allow, models, residency, tools, length, mode)
            prior_revoked = pin not in allow or bool(models and pin[0] not in models)
            stale = status == 200 and prior_revoked
            # Invalid pair requests deliberately carry usage, to verify
            # preflight rejection before mutation. No feedback on a 422:
            # legacy v1 may legitimately process prior usage before scoring.
            usage = STALE_OBSERVATION if stale or status == 400 else None
            payload = request(left, allow, system_chars=length, models=models,
                              residency=residency, tools=tools, cap=cap, usage=usage)
            before = state.read_bytes()
            if stale or status == 400:
                cost_before = call(base, "/stats")[1]["cost_estimate"]
            out = send(base, payload)
            if status != 200:
                assert out[0] == status and "error" in out[1], (runtime, label, out[:2], status)
                assert state.read_bytes() == before, (runtime, label, "persistent state changed")
                if status == 400:
                    assert call(base, "/stats")[1]["cost_estimate"] == cost_before, (runtime, label)
                    summary["invalid"] += 1
                else:
                    summary["unroutable"] += 1
                # Read a succeeding decision to check in-memory state, too;
                # denied/malformed calls must not count a turn or replace pin.
                accepted(base, request(left, [pin]), initial, label + "-recover", True)
                feedback(state, hits=.225, weight=.3, turns=3, session=left)
                assert (state_projection(state, left)["pinned_model"],
                        state_projection(state, left)["pinned_backend"]) == pin
            else:
                result = check_result(out, expected, label=(runtime, label),
                                      request_id=payload["request_id"], reused=True)
                selected = chosen(result)
                summary["accepted"] += 1
                if impossible:
                    cheapest = min(expected.values())
                    assert expected[selected] == cheapest, (runtime, label, selected, expected)
                    # The documented tie-break preserves the incumbent exact pair.
                    if expected.get(pin) == cheapest:
                        assert selected == pin, (runtime, label, selected, pin)
                    assert not result["stranded"], (runtime, label, result)
                    summary["impossible_cap"] += 1
                elif cap is not None:
                    unconstrained = oracle(config, allow, models, residency, tools, length, "none")[1]
                    if expected.keys() == unconstrained.keys():
                        summary["all_affordable_cap"] += 1
                    else:
                        summary["affordable_subset"] += 1
                snap = state_projection(state, left)
                assert (snap["pinned_model"], snap["pinned_backend"]) == selected, (runtime, label, snap)
                if selected == pin:
                    feedback(state, hits=.225, weight=.3, turns=3, session=left)
                else:
                    # Strict exact-pair changes must discard prior-pair EWMA,
                    # including same-model backend changes and budget fallback.
                    feedback(state, hits=0, weight=0, turns=3, session=left)
                    summary["repins"] += 1
                if stale:
                    cost_after = call(base, "/stats")[1]["cost_estimate"]
                    assert cost_after["priced_rows"] == cost_before["priced_rows"], (runtime, label)
                    assert cost_after["unpriced_rows"] == cost_before["unpriced_rows"] + 1, (
                        runtime, label, cost_before, cost_after)
                    summary["stale_feedback"] += 1
            assert state_projection(state, right) == right_before, (runtime, label, "other session mutated")

    # Named controls ensure this suite does not accidentally go green with an
    # empty or all-denied generated matrix. Exact selection can differ in an
    # unspecified non-budget score tie; both runtimes satisfy the same oracle.
    assert all(count > 0 for count in summary.values()), (runtime, summary)
    assert sum(summary[key] for key in ("accepted", "invalid", "unroutable")) == GENERATED_CASES + 13
    print(f"ROUTE MATRIX {runtime}: seed={SEED:#x}, {GENERATED_CASES + 13} cases; {summary}")
    return summary


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="llmrouter-route-matrix-") as tmp:
        for runtime in ("python", "node"):
            run(runtime, Path(tmp))
