"""Reprice one fixed declared workload at two pinned catalog instants, offline.

Reports configured estimates, never invoices, routing choices or cache residency.
"""
from __future__ import annotations

import argparse
from decimal import Decimal, Inexact, localcontext
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compile_fleet_tariffs as compiler

USAGE_SCHEMA = "llmrouter-tariff-usage-v1"
REPORT_SCHEMA = "llmrouter-tariff-usage-comparison-v1"
TOKEN_FIELDS = ("ordinary_input_tokens", "output_tokens", "cache_read_tokens",
                "cache_write_5m_tokens", "cache_write_1h_tokens")
MAX_TOKENS_PER_LANE = 10**12


def read_usage(raw, known):
    if len(raw) > compiler.MAX_CONFIG_BYTES:
        raise compiler.CompileError("usage: input exceeds 1 MiB")
    try:
        parsed = compiler.parse_catalog(raw)
    except compiler.CompileError:
        raise compiler.CompileError("usage: invalid or non-strict JSON") from None
    value = compiler.obj(parsed, ("schema", "evidence", "rows"), "usage")
    if value["schema"] != USAGE_SCHEMA:
        raise compiler.CompileError("usage: unsupported schema")
    if value["evidence"] not in ("synthetic", "operator_declared"):
        raise compiler.CompileError("usage: expected synthetic or operator_declared evidence")
    rows = {}
    for i, item in enumerate(compiler.array(value["rows"], "usage.rows")):
        where = f"usage.rows[{i}]"
        row = compiler.obj(item, (*compiler.PAIR_FIELDS, *TOKEN_FIELDS), where)
        key = compiler.pair(row, known, where)
        if key in rows:
            raise compiler.CompileError("usage: duplicate exact pair; aggregate it explicitly")
        for field in TOKEN_FIELDS:
            count = row[field]
            if type(count) is not int or not 0 <= count <= MAX_TOKENS_PER_LANE:
                raise compiler.CompileError(f"{where}.{field}: expected known nonnegative integer <= 10^12")
        rows[key] = {field: row[field] for field in TOKEN_FIELDS}
    if not rows:
        raise compiler.CompileError("usage: no exact pairs declared")
    return value["evidence"], rows


def money(value):
    # No currency rounding, negative zero or JSON binary64 re-rounding.
    if value == 0:
        return "0"
    decimal = format(value, "f")
    return decimal.rstrip("0").rstrip(".") if "." in decimal else decimal


def snapshot_metadata(report):
    return {key: report[key] for key in ("as_of_utc", "catalog_next_boundary_utc",
                                         "compiled_fleet_sha256")} | {
        "compile_report_sha256": compiler.sha256(compiler.json_bytes(report))}


def lane_costs(tokens, review):
    # Use the shortest decimal representation of the effective configured
    # binary64 rate reported by the real compiler (including retained v1
    # factors, never applied again). This is not an exact vendor dollar amount.
    return {token: Decimal(str(review["compiled_effective_rates"][rate])) * tokens[token] / 1_000_000
            for token, rate in zip(TOKEN_FIELDS, compiler.RATE_FIELDS)}


def estimate_delta(before, after):
    return {"before_usd": money(before), "after_usd": money(after),
            "after_minus_before_usd": money(after - before)}


def compare(base_raw, catalog_raw, usage_raw, before_utc, after_utc):
    before = compiler.utc(before_utc, "before as-of")
    after = compiler.utc(after_utc, "after as-of")
    if before >= after:
        raise compiler.CompileError("comparison requires before < after")
    _, old = compiler.compile_catalog(base_raw, catalog_raw, before)
    _, new = compiler.compile_catalog(base_raw, catalog_raw, after)
    old_pairs = {(v["model_id"], v["backend_id"]): v for v in old["pairs"]}
    new_pairs = {(v["model_id"], v["backend_id"]): v for v in new["pairs"]}
    evidence, usage = read_usage(usage_raw, old_pairs)
    # Binary64 has a bounded exponent range; these rates, <=10^12 tokens
    # per lane and <=4096 rows fit comfortably within 768 decimal digits.
    # Trap rounding so that an unexpected future range cannot silently clip.
    with localcontext() as ctx:
        ctx.prec = 768
        ctx.traps[Inexact] = True
        rows = []
        total_before = total_after = Decimal(0)
        for model, backend in sorted(usage):
            key = model, backend
            left, right = old_pairs[key], new_pairs[key]
            tokens = usage[key]
            a, b = lane_costs(tokens, left), lane_costs(tokens, right)
            a_total, b_total = sum(a.values()), sum(b.values())
            total_before += a_total
            total_after += b_total
            rows.append({"model_id": model, "backend_id": backend, "tokens": tokens,
                         "before_tariff": {k: left[k] for k in ("mode", "selected", "compiled_effective_rates")},
                         "after_tariff": {k: right[k] for k in ("mode", "selected", "compiled_effective_rates")},
                         "selection_changed": (left["mode"], left["selected"]) != (right["mode"], right["selected"]),
                         "rates_changed": left["compiled_effective_rates"] != right["compiled_effective_rates"],
                         "lane_estimates_usd": {lane: estimate_delta(a[lane], b[lane]) for lane in TOKEN_FIELDS},
                         "estimate_usd": estimate_delta(a_total, b_total)})
        return {"schema": REPORT_SCHEMA,
                "scope": "fixed_declared_exact_pair_usage_flat_tariff_estimate_not_billing_or_routing",
                "usage_evidence": evidence, "base_fleet_sha256": old["base_fleet_sha256"],
                "catalog_sha256": old["catalog_sha256"], "usage_sha256": compiler.sha256(usage_raw),
                "before_snapshot": snapshot_metadata(old), "after_snapshot": snapshot_metadata(new),
                "declared_pair_count": len(rows), "omitted_pair_count": len(old_pairs) - len(rows),
                "rows": rows, "declared_usage_estimate_usd": estimate_delta(total_before, total_after)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("base", "catalog", "usage"):
        parser.add_argument("--" + name, type=Path, required=True)
        parser.add_argument("--" + name + "-sha256", required=True)
    parser.add_argument("--before", required=True, help="explicit UTC tariff instant")
    parser.add_argument("--after", required=True, help="explicit later UTC tariff instant")
    args = parser.parse_args(argv)
    try:
        inputs = [compiler.read_pinned(getattr(args, label), getattr(args, label + "_sha256"), label)
                  for label in ("base", "catalog", "usage")]
        output = compiler.json_bytes(compare(*inputs, args.before, args.after))
    except compiler.CompileError as exc:
        print(f"tariff usage comparison: {exc}", file=sys.stderr)
        return 2
    except ArithmeticError:
        print("tariff usage comparison: estimate exceeds exact decimal arithmetic bounds", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
