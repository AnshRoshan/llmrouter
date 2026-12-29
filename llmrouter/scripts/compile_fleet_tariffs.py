"""Compile a byte-pinned, local operator tariff catalog into a static fleet-v2.

No network discovery, provider calls, tariff inference, or runtime policy changes.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "llmrouter" / "src"))
from llmrouter.fleet_config import (  # noqa: E402
    FLEET_SCHEMA, FLEET_SCHEMA_V2, MAX_CONFIG_BYTES, parse_fleet_json,
)

CATALOG_SCHEMA = "llmrouter-tariff-catalog-v1"
REPORT_SCHEMA = "llmrouter-tariff-compile-report-v1"
RATE_FIELDS = ("input_per_mtok", "output_per_mtok", "cache_read_per_mtok",
               "cache_write_5m_per_mtok", "cache_write_1h_per_mtok")
PAIR_FIELDS = ("model_id", "backend_id")
MAX_ROWS = 4096
MAX_RATE = 1_000_000_000
UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", re.ASCII)
DIGEST = re.compile(r"[0-9a-f]{64}", re.ASCII)
SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)


class CompileError(ValueError):
    """Safe diagnostic; never echo arbitrary file contents or provider data."""


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def read_pinned(path: Path, expected: str, label: str, *, limit: int = MAX_CONFIG_BYTES) -> bytes:
    if type(expected) is not str or DIGEST.fullmatch(expected) is None:
        raise CompileError(f"{label}: expected a lowercase SHA-256 digest")
    try:
        # Refuse special streams; one bounded read of the bytes to be hashed and parsed.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise CompileError(f"{label}: expected a regular local file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(limit + 1)
        finally:
            os.close(fd)
        if len(raw) > limit:
            raise CompileError(f"{label}: file exceeds {limit // (1024 * 1024)} MiB")
    except OSError:
        raise CompileError(f"{label}: cannot read local file") from None
    if sha256(raw) != expected:
        raise CompileError(f"{label}: SHA-256 mismatch")
    return raw


def obj(value, fields, where):
    if type(value) is not dict or value.keys() != set(fields):
        raise CompileError(f"{where}: missing or unsupported object fields")
    return value


def array(value, where):
    if type(value) is not list or len(value) > MAX_ROWS:
        raise CompileError(f"{where}: expected bounded array")
    return value


def utc(value, where):
    if type(value) is not str or UTC.fullmatch(value) is None:
        raise CompileError(f"{where}: expected YYYY-MM-DDTHH:MM:SSZ")
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise CompileError(f"{where}: invalid UTC timestamp") from None
    # Fixed-width, zero-offset validated timestamps sort chronologically.
    return value


def unique_json(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise CompileError("catalog: duplicate JSON object field")
        data[key] = value
    return data


def nonfinite(_):
    raise CompileError("catalog: nonfinite JSON number")


def parse_catalog(raw):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_json,
                          parse_float=Decimal, parse_constant=nonfinite)
    except (UnicodeError, json.JSONDecodeError, RecursionError, OverflowError):
        raise CompileError("catalog: invalid JSON or UTF-8") from None
    except CompileError:
        raise
    except (ValueError, ArithmeticError):
        raise CompileError("catalog: invalid numeric declaration") from None


def rate(value, where):
    if value is None:
        return None  # Explicit unknown, never an inferred zero/ordinary price.
    if type(value) not in (int, Decimal) or not 0 <= value <= MAX_RATE:
        raise CompileError(f"{where}: expected flat USD/Mtok number or null")
    result = float(value)
    # The runtime consumes binary64. Do not let a nonzero decimal become free.
    if not isfinite(result) or (result == 0 and value != 0):
        raise CompileError(f"{where}: cannot represent rate without underflow")
    return 0 if result == 0 else result


def pair(value, known, where):
    model, backend = (value[k] for k in PAIR_FIELDS)
    if type(model) is not str or type(backend) is not str or (model, backend) not in known:
        raise CompileError(f"{where}: unknown configured exact pair")
    return model, backend


def provenance(value, where):
    src = obj(value, ("source_ref", "source_sha256", "recorded_at_utc"), where)
    ref, digest = src["source_ref"], src["source_sha256"]
    if type(ref) is not str or SOURCE.fullmatch(ref) is None:
        raise CompileError(f"{where}: expected opaque non-sensitive source reference")
    if digest is not None and (type(digest) is not str or DIGEST.fullmatch(digest) is None):
        raise CompileError(f"{where}: invalid declared source digest")
    utc(src["recorded_at_utc"], where)
    # Catalog bytes are verified; referenced external document bytes are not.
    return dict(src)


@dataclass(frozen=True)
class Tariff:
    valid_from: str
    valid_until: str
    rates: dict
    source: dict
    layer: str

    def active(self, at):
        return self.valid_from <= at < self.valid_until


def read_layer(rows, known, layer):
    result = {}
    for i, value in enumerate(array(rows, f"catalog.{layer}")):
        where = f"catalog.{layer}[{i}]"
        row = obj(value, (*PAIR_FIELDS, "valid_from", "valid_until", "rates", "provenance"), where)
        key = pair(row, known, where)
        start = utc(row["valid_from"], f"{where}.valid_from")
        end = utc(row["valid_until"], f"{where}.valid_until")
        if start >= end:
            raise CompileError(f"{where}: empty or reversed validity interval")
        raw_rates = obj(row["rates"], RATE_FIELDS, f"{where}.rates")
        rates = {k: rate(raw_rates[k], f"{where}.rates.{k}") for k in RATE_FIELDS}
        src = provenance(row["provenance"], f"{where}.provenance")
        result.setdefault(key, []).append(Tariff(start, end, rates, src, layer))
    for records in result.values():
        records.sort(key=lambda t: t.valid_from)
        if any(a.valid_until > b.valid_from for a, b in zip(records, records[1:])):
            raise CompileError(f"catalog.{layer}: overlapping validity intervals for exact pair")
    return result


def legacy_rates(card, factor):
    # Use the actual existing v1 card algebra: full input/output and cache rates.
    # Derived values can exceed the v2 tariff limit; report, never clamp/import.
    values = (card.input_cost(1_000_000), card.output_cost(1_000_000),
              card.cache_read_cost(1_000_000), card.cache_write_cost(1_000_000, "5m"),
              card.cache_write_cost(1_000_000, "1h"))
    return {key: value * factor for key, value in zip(RATE_FIELDS, values)}


def compile_catalog(base_raw: bytes, catalog_raw: bytes, at_utc: str):
    """Return (exact validated fleet bytes, review report). No I/O."""
    at = utc(at_utc, "as-of")
    if len(base_raw) > MAX_CONFIG_BYTES or len(catalog_raw) > MAX_CONFIG_BYTES:
        raise CompileError("input exceeds 1 MiB")
    try:
        text = base_raw.decode("utf-8")
        prices, backends = parse_fleet_json(text)
        base = json.loads(text)  # identical already strict-validated immutable text
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise CompileError("base: invalid fleet JSON") from None
    if base["schema"] != FLEET_SCHEMA:
        raise CompileError("base: expected original fleet-v1, not an already compiled v2")
    pairs = {(model, row["backend_id"]) for row in base["backends"] for model in row["models"]}
    cat = obj(parse_catalog(catalog_raw), ("schema", "tariffs", "overrides", "retain_v1_pairs"), "catalog")
    if cat["schema"] != CATALOG_SCHEMA:
        raise CompileError("catalog: unsupported schema")
    groups = [array(cat[k], f"catalog.{k}") for k in ("tariffs", "overrides", "retain_v1_pairs")]
    if sum(map(len, groups)) > MAX_ROWS:
        raise CompileError("catalog: exceeds total 4096-row limit")
    catalog = read_layer(groups[0], pairs, "tariffs")
    overrides = read_layer(groups[1], pairs, "overrides")
    retained = set()
    for i, value in enumerate(groups[2]):
        where = f"catalog.retain_v1_pairs[{i}]"
        key = pair(obj(value, PAIR_FIELDS, where), pairs, where)
        if key in retained:
            raise CompileError("catalog: duplicate retained pair")
        retained.add(key)
    targeted = set(catalog) | set(overrides)
    if targeted & retained:
        raise CompileError("catalog: retained pair also has tariff declarations")
    if targeted | retained != pairs:
        raise CompileError("catalog: each configured pair requires tariff history or explicit retain_v1")
    if not targeted:
        raise CompileError("catalog: no exact tariffs requested; use the original fleet-v1")

    # Snapshot static prices at the requested instant; next boundary is conservative.
    boundaries = [t for records in (*catalog.values(), *overrides.values())
                  for row in records for t in (row.valid_from, row.valid_until) if t > at]
    tariffs, review = [], []
    for model, backend in sorted(pairs):
        key = model, backend
        spec = backends.spec(backend)
        card, factor = prices.pair_price(model, backend, spec.cost_factor)
        old = legacy_rates(card, factor)
        identity = {"model_id": model, "backend_id": backend}
        if key in retained:
            selected = None
            effective = old
            mode = "retain_v1"
        else:
            # Overrides have explicit higher precedence only in their own
            # validity window. An active unknown override is NOT ignored.
            row = next((r for r in overrides.get(key, ()) if r.active(at)), None)
            if row is None:
                row = next((r for r in catalog.get(key, ()) if r.active(at)), None)
            if row is None:
                raise CompileError("catalog: no active tariff for a targeted pair (gap/expired/future)")
            if row.source["recorded_at_utc"] > at:
                raise CompileError("catalog: active tariff source recorded after as-of")
            unknown = [k for k, v in row.rates.items() if v is None]
            if unknown:
                raise CompileError(f"catalog.{row.layer}: active tariff has unknown rate(s): {', '.join(unknown)}")
            effective = row.rates
            mode = "operator_override" if row.layer == "overrides" else "catalog_tariff"
            selected = {"valid_from": row.valid_from, "valid_until": row.valid_until,
                        "provenance": row.source, "source_document_verified": False}
            tariffs.append({**identity, **effective})
        review.append({**identity, "mode": mode, "selected": selected,
                       "base_effective_rates": old, "compiled_effective_rates": effective,
                       "delta_usd_per_mtok": {k: effective[k] - old[k] for k in RATE_FIELDS}})
    # Preserve model/backend array order and all configured metadata. Sort
    # emitted tariff rows only, not runtime's incumbent/tie-break ordering.
    fleet = {**base, "schema": FLEET_SCHEMA_V2, "pair_tariffs": tariffs}
    raw = json_bytes(fleet)
    try:
        parse_fleet_json(raw.decode("utf-8"))
    except ValueError:
        raise CompileError("compiled fleet exceeds runtime bounds or validation failed") from None
    return raw, {"schema": REPORT_SCHEMA, "as_of_utc": at,
                 "base_fleet_sha256": sha256(base_raw), "catalog_sha256": sha256(catalog_raw),
                 "compiled_fleet_sha256": sha256(raw), "catalog_next_boundary_utc": min(boundaries, default=None),
                 "evidence": "operator-declared-flat-tariff-snapshot-not-billing",
                 "pairs": review, "fleet": fleet}


def emit_new(path: Path, raw: bytes):
    """Publish one fully written artifact at a new local path, never clobber.

    Stage a sibling temp file, atomically link it only if there is no target.
    A filesystem without hard-link support can use stdout review mode instead.
    """
    try:
        fd, tmp = tempfile.mkstemp(prefix=".fleet-compile-", dir=path.parent)
        try:
            try:
                with os.fdopen(fd, "wb", closefd=False) as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
            finally:
                os.close(fd)
            os.link(tmp, path)
        finally:
            os.unlink(tmp)
    except OSError:
        raise CompileError("cannot emit new fleet file; choose a new path on a supported local filesystem") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--base", required=True, type=Path, help="original local fleet-v1 JSON")
    parser.add_argument("--base-sha256", required=True)
    parser.add_argument("--catalog", required=True, type=Path, help="versioned local flat-tariff catalog")
    parser.add_argument("--catalog-sha256", required=True)
    parser.add_argument("--at", required=True, help="explicit UTC instant, YYYY-MM-DDTHH:MM:SSZ")
    parser.add_argument("--emit-fleet", type=Path, help="optional NEW reviewed fleet-v2 path; never overwrites")
    args = parser.parse_args(argv)
    try:
        base = read_pinned(args.base, args.base_sha256, "base")
        catalog = read_pinned(args.catalog, args.catalog_sha256, "catalog")
        artifact, report = compile_catalog(base, catalog, args.at)
        review = json_bytes(report)
        if args.emit_fleet is not None:
            emit_new(args.emit_fleet, artifact)
    except CompileError as exc:
        print(f"tariff compiler: {exc}", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(review)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
