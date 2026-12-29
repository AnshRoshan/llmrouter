"""Compare declared cache lifecycle metadata with a pinned fleet's limited shape."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

# Source-checkout entrypoint, including python -ISB; existing strict byte-pinned
# local contract helpers, not a second compiler or a new runtime loader.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import compile_fleet_tariffs as catalog

SCHEMA = "llmrouter-cache-contract-declarations-v1"
REPORT = "llmrouter-cache-contract-audit-v1"
TTL_SECONDS = {"5m": 300, "1h": 3600}
DIMENSIONS = ("ttl_seconds", "retention_kind", "read_refresh",
              "mixed_ttl", "min_cacheable_tokens", "max_breakpoints",
              "flat_five_lane_shape")
ALL_FIELDS = (*catalog.PAIR_FIELDS, "deployment_ref", "api_scope_ref", "valid_from",
              "valid_until", "provenance", "placement", *DIMENSIONS)


def opaque(value, where):
    if type(value) is not str or catalog.SOURCE.fullmatch(value) is None:
        raise catalog.CompileError(f"{where}: expected opaque metadata reference")
    return value


def enum(value, choices, where):
    if value is not None and (type(value) is not str or value not in choices):
        raise catalog.CompileError(f"{where}: invalid declared value")
    return value


def integer(value, low, high, where):
    if value is not None and (type(value) is not int or not low <= value <= high):
        raise catalog.CompileError(f"{where}: invalid declared integer")
    return value


def boolean(value, where):
    if value is not None and type(value) is not bool:
        raise catalog.CompileError(f"{where}: expected boolean or null")
    return value


def validate(row, known, where):
    row = catalog.obj(row, ALL_FIELDS, where)
    key = catalog.pair(row, known, where)
    for field in ("deployment_ref", "api_scope_ref"):
        opaque(row[field], where)
    start = catalog.utc(row["valid_from"], where)
    end = catalog.utc(row["valid_until"], where)
    if start >= end:
        raise catalog.CompileError(f"{where}: empty or reversed validity interval")
    catalog.provenance(row["provenance"], where)
    durations = row["ttl_seconds"]
    if durations is not None:
        if (type(durations) is not list or len(durations) > 16
                or any(type(v) is not int or not 1 <= v <= 604800 for v in durations)
                or len(set(durations)) != len(durations)):
            raise catalog.CompileError(f"{where}: invalid bounded distinct retention tiers")
    enum(row["retention_kind"], ("nominal_tier_duration", "minimum_billing_coverage", "best_effort"), where)
    enum(row["read_refresh"], ("same_tier_restart", "no_refresh", "tier_specific"), where)
    enum(row["placement"], ("implicit", "explicit", "explicit_or_implicit", "none"), where)
    boolean(row["mixed_ttl"], where)
    boolean(row["flat_five_lane_shape"], where)
    integer(row["min_cacheable_tokens"], 0, 10**9, where)
    integer(row["max_breakpoints"], 0, 10**9, where)
    # "none" attests there is no placement/breakpoint control, not that
    # the deployment has no physical cache or named retention options.
    if row["placement"] == "none" and (
            row["mixed_ttl"] is True or
            (row["max_breakpoints"] is not None and row["max_breakpoints"] > 0)):
        raise catalog.CompileError(f"{where}: contradictory no-placement metadata")
    # A known mixed declaration needs multiple tiers and places to select them.
    if row["mixed_ttl"] is True and ((durations is not None and len(durations) < 2)
                                    or (row["max_breakpoints"] is not None and row["max_breakpoints"] < 2)):
        raise catalog.CompileError(f"{where}: contradictory mixed TTL metadata")
    return key


def configured(card):
    sem = card.cache
    return {"ttl_seconds": sorted(TTL_SECONDS[v] for v in sem.ttl_options),
            "read_refresh": "same_tier_restart" if sem.ttl_refreshes_on_hit else "no_refresh",
            "mixed_ttl": sem.supports_mixed_ttl,
            "min_cacheable_tokens": sem.min_cacheable_tokens,
            "max_breakpoints": sem.max_breakpoints}


def compare(shape, declaration):
    unknown = [k for k in DIMENSIONS if declaration[k] is None]
    different = []
    for k, base in shape.items():
        actual = declaration[k]
        if actual is not None:
            if k == "ttl_seconds":
                actual = sorted(actual)
            if actual != base:
                different.append(k)
    # These two fields report representability limits, not price correctness
    # or actually implemented runtime retention/refresh.
    if declaration["retention_kind"] not in (None, "nominal_tier_duration"):
        different.append("retention_kind")
    if declaration["flat_five_lane_shape"] is False:
        different.append("flat_five_lane_shape")
    if declaration["placement"] is None:
        unknown.append("placement")
    return different, unknown


def audit(fleet_raw, declared_raw, at_utc):
    at = catalog.utc(at_utc, "as-of")
    if max(len(fleet_raw), len(declared_raw)) > catalog.MAX_CONFIG_BYTES:
        raise catalog.CompileError("input exceeds 1 MiB")
    try:
        fleet = json.loads(fleet_raw.decode("utf-8"))
        prices, backends = catalog.parse_fleet_json(fleet_raw.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise catalog.CompileError("fleet: invalid fleet JSON") from None
    if fleet["schema"] != catalog.FLEET_SCHEMA_V2:
        raise catalog.CompileError("fleet: expected exact static fleet-v2 artifact")
    known = {(m, b["backend_id"]) for b in fleet["backends"] for m in b["models"]}
    if len(known) > catalog.MAX_ROWS:
        raise catalog.CompileError("fleet: exceeds 4096 exact pair audit bound")
    declarations = catalog.obj(catalog.parse_catalog(declared_raw),
                               ("schema", "fleet_sha256", "evidence", "records"), "declarations")
    if declarations["schema"] != SCHEMA or declarations["evidence"] not in ("synthetic", "operator_declared"):
        raise catalog.CompileError("declarations: unsupported schema or evidence")
    if declarations["fleet_sha256"] != catalog.sha256(fleet_raw):
        raise catalog.CompileError("declarations: fleet content binding mismatch")
    by_pair = {}
    for i, row in enumerate(catalog.array(declarations["records"], "declarations.records")):
        key = validate(row, known, f"declarations.records[{i}]")
        if key in by_pair:
            raise catalog.CompileError("declarations: duplicate exact pair")
        by_pair[key] = row
    rows = []
    for model, backend in sorted(known):
        card, _ = prices.pair_price(model, backend, backends.spec(backend).cost_factor)
        shape = configured(card)
        record = by_pair.get((model, backend))
        active = (record is not None and record["valid_from"] <= at < record["valid_until"]
                  and record["provenance"]["recorded_at_utc"] <= at)
        if not active:
            status, diff, unknown = "unknown", [], [*DIMENSIONS, "placement"]
            reason = "missing_declaration" if record is None else (
                "declared_after_as_of" if record["provenance"]["recorded_at_utc"] > at
                else "outside_declared_validity")
        else:
            diff, unknown = compare(shape, record)
            status = "mismatch" if diff else ("unknown" if unknown else "limited_shape_match_not_verified")
            reason = "compare_declared_metadata"
        rows.append({"model_id": model, "backend_id": backend,
                     "configured_model_metadata": shape, "declaration": record,
                     "configured_rate_basis": "flat_exact_pair" if card.pair_tariff is not None else "retained_v1",
                     "status": status, "reason": reason, "mismatches": diff, "unknown_fields": unknown,
                     "source_document_verified": False, "placement_compared": False,
                     "physical_cache_residency": "unknown"})
    return {"schema": REPORT, "evidence": declarations["evidence"],
            "as_of_utc": at, "fleet_sha256": catalog.sha256(fleet_raw),
            "declarations_sha256": catalog.sha256(declared_raw),
            "pairs": rows, "counts": {status: sum(r["status"] == status for r in rows)
                       for status in ("mismatch", "unknown", "limited_shape_match_not_verified")},
            "scope": "offline_model_metadata_shape_only_not_provider_or_billing_validation"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("fleet", "declarations"):
        parser.add_argument("--" + name, type=Path, required=True)
        parser.add_argument("--" + name + "-sha256", required=True)
    parser.add_argument("--at", required=True)
    args = parser.parse_args(argv)
    try:
        fleet = catalog.read_pinned(args.fleet, args.fleet_sha256, "fleet")
        declared = catalog.read_pinned(args.declarations, args.declarations_sha256, "declarations")
        result = audit(fleet, declared, args.at)
    except catalog.CompileError as exc:
        print(f"cache contract audit: {exc}", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(catalog.json_bytes(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
