"""Read-only preflight of a byte-pinned compiler report and static fleet artifact.

Checks a declared review interval, not provider prices, authorization or rollout.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

# The existing source-checkout compiler owns catalog parsing and tariff maths.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import compile_fleet_tariffs as compiler

SCHEMA = "llmrouter-tariff-snapshot-review-v1"
# A compile report includes the entire bounded fleet plus expanded reviews
# of up to 4096 pairs; unlike the original inputs, it may exceed 1 MiB.
MAX_REPORT_BYTES = 16 * 1024 * 1024


def verify(base_raw: bytes, catalog_raw: bytes, report_raw: bytes,
           fleet_raw: bytes, at_utc: str):
    """Reproduce the exact existing compiler output, then check its interval."""
    at = compiler.utc(at_utc, "check time")
    if len(report_raw) > MAX_REPORT_BYTES or len(fleet_raw) > compiler.MAX_CONFIG_BYTES:
        raise compiler.CompileError("report or fleet exceeds preflight byte bounds")
    try:
        supplied = compiler.parse_catalog(report_raw)
    except compiler.CompileError:
        raise compiler.CompileError("report: invalid or non-strict JSON") from None
    if type(supplied) is not dict or supplied.get("schema") != compiler.REPORT_SCHEMA:
        raise compiler.CompileError("report: expected tariff compile report v1")
    reviewed_at = compiler.utc(supplied.get("as_of_utc"), "report.as_of_utc")
    # Only the valid timestamp above has been consulted; never trust supplied
    # provenance, embedded fleet, prices, hashes or validity deadline. Entire
    # byte equality also refuses duplicate/extra keys and rewritten reports.
    expected_fleet, expected_report = compiler.compile_catalog(base_raw, catalog_raw, reviewed_at)
    if report_raw != compiler.json_bytes(expected_report):
        raise compiler.CompileError("report: does not reproduce exact compiler output from pinned inputs")
    if fleet_raw != expected_fleet:
        raise compiler.CompileError("fleet: does not reproduce exact compiler artifact from pinned inputs")
    boundary = expected_report["catalog_next_boundary_utc"]
    if boundary is None:
        # Current targeted rows have finite future valid_until; do not turn a
        # missing review deadline into indefinite validity if that ever changes.
        raise compiler.CompileError("report: missing finite catalog review deadline")
    if at < reviewed_at:
        raise compiler.CompileError("check time precedes compiler review as-of")
    if at >= boundary:
        raise compiler.CompileError("catalog review interval expired; recompile and review")
    return {"schema": SCHEMA,
            "status": "matches_reviewed_static_snapshot",
            "check_at_utc": at, "compiled_as_of_utc": reviewed_at,
            "catalog_next_boundary_utc": boundary,
            "base_fleet_sha256": expected_report["base_fleet_sha256"],
            "catalog_sha256": expected_report["catalog_sha256"],
            "compile_report_sha256": compiler.sha256(report_raw),
            "compiled_fleet_sha256": expected_report["compiled_fleet_sha256"],
            "scope": "operator_pinned_bytes_and_catalog_interval_only_not_provider_or_rollout_validation"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("base", "catalog", "report", "fleet"):
        parser.add_argument("--" + name, type=Path, required=True)
        parser.add_argument("--" + name + "-sha256", required=True)
    parser.add_argument("--at", required=True, help="explicit check UTC instant, YYYY-MM-DDTHH:MM:SSZ")
    args = parser.parse_args(argv)
    try:
        base = compiler.read_pinned(args.base, args.base_sha256, "base")
        catalog = compiler.read_pinned(args.catalog, args.catalog_sha256, "catalog")
        report = compiler.read_pinned(args.report, args.report_sha256, "report", limit=MAX_REPORT_BYTES)
        fleet = compiler.read_pinned(args.fleet, args.fleet_sha256, "fleet")
        result = verify(base, catalog, report, fleet, args.at)
    except compiler.CompileError as exc:
        print(f"tariff snapshot preflight: {exc}", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(compiler.json_bytes(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
