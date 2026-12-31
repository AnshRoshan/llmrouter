"""Offline compatibility subset over declared host capability and grant snapshots.

This tool neither authenticates a gateway nor parses or transforms a request's
structured response format. It cannot grant authorization or enable routing.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

MANIFEST_SCHEMA = "llmrouter-host-structured-capabilities-v1"
GRANT_SCHEMA = "llmrouter-host-pair-snapshot-v1"
REPORT_SCHEMA = "llmrouter-structured-capability-preflight-v1"
CAPABILITIES = ("json_object", "json_schema_passthrough")
VERDICTS = ("supported", "unsupported", "unknown")
EVIDENCE = ("synthetic", "operator_declared")
IDENTITY = ("model_id", "backend_id", "provider_id", "provider_model")
MAX_BYTES = 1024 * 1024
MAX_ROWS = 4096
DIGEST = re.compile(r"[a-f0-9]{64}", re.ASCII)
TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", re.ASCII)
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", re.ASCII)


class PreflightError(ValueError):
    """Fixed diagnostic codes; never include arbitrary input values."""


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def read_pinned(path, digest, label):
    if type(digest) is not str or DIGEST.fullmatch(digest) is None:
        raise PreflightError(f"{label}: invalid SHA-256 pin")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise PreflightError(f"{label}: expected regular file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(MAX_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        raise PreflightError(f"{label}: cannot read local file") from None
    if len(raw) > MAX_BYTES:
        raise PreflightError(f"{label}: input too large")
    if sha(raw) != digest:
        raise PreflightError(f"{label}: SHA-256 mismatch")
    return raw


def unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise PreflightError("duplicate decoded JSON field")
        result[name] = value
    return result


def reject_number(_):
    # No number-valued data belongs in this contract; in particular, no schema.
    raise PreflightError("unexpected JSON number")


def strict_json(raw):
    if type(raw) is not bytes or len(raw) > MAX_BYTES:
        raise PreflightError("input too large or not bytes")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                          parse_int=reject_number, parse_float=reject_number,
                          parse_constant=reject_number)
    except PreflightError:
        raise
    except (ValueError, RecursionError, UnicodeError):
        raise PreflightError("invalid JSON input") from None


def exact_obj(obj, fields):
    if type(obj) is not dict or set(obj) != set(fields):
        raise PreflightError("missing or unsupported object fields")
    return obj


def utc(value):
    if type(value) is not str or TIME.fullmatch(value) is None:
        raise PreflightError("invalid UTC time")
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise PreflightError("invalid UTC time") from None
    return value


def identifier(value):
    if type(value) is not str or IDENTIFIER.fullmatch(value) is None or "://" in value:
        raise PreflightError("invalid bounded route identifier")
    return value


def snapshot(raw, schema, generation, at, *, manifest):
    doc = exact_obj(strict_json(raw), ("schema", "evidence", "config_generation_sha256",
                                       "valid_from_utc", "valid_until_utc", "routes"))
    if doc["schema"] != schema or type(doc["evidence"]) is not str or doc["evidence"] not in EVIDENCE:
        raise PreflightError("unsupported snapshot schema or evidence")
    if doc["config_generation_sha256"] != generation:
        raise PreflightError("config generation mismatch")
    start, end = utc(doc["valid_from_utc"]), utc(doc["valid_until_utc"])
    if not start <= at < end:
        raise PreflightError("snapshot outside declared review interval")
    if type(doc["routes"]) is not list or len(doc["routes"]) > MAX_ROWS:
        raise PreflightError("expected bounded route array")
    records = {}
    for item in doc["routes"]:
        row = exact_obj(item, (*IDENTITY, *CAPABILITIES) if manifest else IDENTITY)
        identity = tuple(identifier(row[key]) for key in IDENTITY)
        key = identity[:2]
        if key in records:
            raise PreflightError("duplicate exact route pair")
        if manifest:
            for field in CAPABILITIES:
                if type(row[field]) is not str or row[field] not in VERDICTS:
                    raise PreflightError("invalid capability verdict")
        records[key] = (identity, row)
    return doc, records


def preflight(manifest_raw, grant_raw, generation, at, required):
    if type(generation) is not str or DIGEST.fullmatch(generation) is None:
        raise PreflightError("invalid expected config generation")
    at = utc(at)
    if required not in CAPABILITIES:
        raise PreflightError("unsupported required capability")
    declaration, known = snapshot(manifest_raw, MANIFEST_SCHEMA, generation, at, manifest=True)
    grant, allowed = snapshot(grant_raw, GRANT_SCHEMA, generation, at, manifest=False)
    if declaration["evidence"] != grant["evidence"]:
        raise PreflightError("mixed evidence classes")
    subset, excluded = [], []
    for key, (identity, _) in sorted(allowed.items()):
        pair = {"model_id": key[0], "backend_id": key[1]}
        declared = known.get(key)
        if declared is None:
            excluded.append({**pair, "reason": "unlisted"})
            continue
        if declared[0] != identity:
            # Same symbolic pair with differing concrete identities is a
            # contradiction, not a weaker kind of compatible candidate.
            raise PreflightError("concrete route identity mismatch")
        verdict = declared[1][required]
        if verdict == "supported":
            subset.append(pair)
        else:
            excluded.append({**pair, "reason": verdict})
    return {
        "schema": REPORT_SCHEMA,
        "scope": "offline_declared_compatibility_subset_not_authorization_or_dispatch",
        "evidence": declaration["evidence"],
        "configuration_generation_sha256": generation,
        "capability_manifest_sha256": sha(manifest_raw),
        "pair_snapshot_sha256": sha(grant_raw),
        "checked_at_utc": at,
        "review_until_utc": min(declaration["valid_until_utc"], grant["valid_until_utc"]),
        "required_capability": required,
        "declared_input_pairs": len(allowed),
        "candidate_pairs": subset,
        "excluded_input_pairs": excluded,
        "status": "compatible_subset" if subset else "no_known_compatible_pairs",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("manifest", "pair-snapshot"):
        parser.add_argument("--" + name, type=Path, required=True)
        parser.add_argument("--" + name + "-sha256", required=True)
    parser.add_argument("--expected-generation-sha256", required=True)
    parser.add_argument("--at", required=True)
    parser.add_argument("--require", required=True,
                        help="declared json_object or json_schema_passthrough requirement")
    args = parser.parse_args(argv)
    try:
        manifest = read_pinned(args.manifest, args.manifest_sha256, "manifest")
        pairs = read_pinned(args.pair_snapshot, args.pair_snapshot_sha256, "pair snapshot")
        output = preflight(manifest, pairs, args.expected_generation_sha256, args.at, args.require)
    except PreflightError as exc:
        print(f"structured compatibility preflight: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(output, sort_keys=True, indent=2, allow_nan=False))
    return 0 if output["candidate_pairs"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
