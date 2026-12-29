"""Opt-in byte-bound adjudication of a fixed gateway task artifact."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import sys
from typing import BinaryIO

import task_report as legacy

BINDING = "llmrouter-gateway-task-binding-v1"
LABELS = "llmrouter-gateway-task-labels-v2"
REPORT = "llmrouter-gateway-task-report-v2"
MODE = "sha256_exact_bytes_not_authenticated"
HASH_FIELDS = ("manifest_sha256", "observations_sha256")
Record = legacy.Record


def bounded_bytes(stream: BinaryIO, limit: int, name: str) -> bytes:
    raw = stream.read(limit + 1)
    legacy.require(len(raw) <= limit, f"{name} exceeds input size limit")
    return raw


def document(path: Path, name: str) -> tuple[Record, str]:
    with path.open("rb") as stream:
        raw = bounded_bytes(stream, legacy.MAX_DOCUMENT_BYTES, name)
    # Parse and hash the same bounded bytes, never reopen a path for its digest.
    value = legacy.parse_json(raw)
    legacy.require(isinstance(value, dict), f"{name} must be a JSON object")
    return value, hashlib.sha256(raw).hexdigest()


def artifact(manifest_path: Path, observation_stream: BinaryIO):
    manifest, manifest_hash = document(manifest_path, "manifest")
    tasks = legacy.task_manifest(manifest)
    cohort = legacy.group(manifest)
    expected = {case for cases in tasks.values() for case in cases}
    raw = bounded_bytes(observation_stream, legacy.MAX_OBSERVATIONS_BYTES, "observations")
    arms = legacy.read_observations(io.BytesIO(raw), cohort, expected)
    binding = {"schema": BINDING, **dict(zip(legacy.GROUP_FIELDS, cohort)),
               "manifest_sha256": manifest_hash,
               "observations_sha256": hashlib.sha256(raw).hexdigest(),
               "binding": MODE}
    return manifest, tasks, arms, binding


def bound_labels(doc: Record, binding: Record, tasks: dict[str, list[str]]):
    required = {"schema", *legacy.GROUP_FIELDS, "source", "evaluator", "rubric", "labels",
                *HASH_FIELDS}
    legacy.require(legacy.fields(doc, required) and doc["schema"] == LABELS,
                   "invalid bound task label fields or schema")
    for key in HASH_FIELDS:
        digest = doc[key]
        legacy.require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None,
                       f"invalid {key}")
        legacy.require(digest == binding[key], f"task label {key} content hash mismatch")
    # The new artifact binding is additive. Reuse the strict existing task,
    # ordered request-ID, evaluator/source and independent verdict checks.
    unbound = {k: v for k, v in doc.items() if k not in HASH_FIELDS}
    unbound["schema"] = legacy.LABELS
    return legacy.independent_labels(unbound, legacy.group(binding), tasks)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="existing v1 predeclared task manifest")
    parser.add_argument("observations", help="exact normalized v1 JSONL artifact, or - for stdin")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--binding-only", action="store_true",
                      help="validate and print exact artifact digests for an independent evaluator")
    mode.add_argument("--labels", type=Path, help="independent task labels v2 with both artifact digests")
    args = parser.parse_args(argv)
    try:
        if args.observations == "-":
            manifest, tasks, arms, binding = artifact(args.manifest, sys.stdin.buffer)
        else:
            with Path(args.observations).open("rb") as stream:
                manifest, tasks, arms, binding = artifact(args.manifest, stream)
        if args.binding_only:
            output = binding
        else:
            doc, label_hash = document(args.labels, "labels")
            provenance, labels = bound_labels(doc, binding, tasks)
            output = legacy.build_report(manifest, tasks, arms, provenance, labels)
            output.update(schema=REPORT, binding=MODE,
                          **{k: binding[k] for k in HASH_FIELDS}, labels_sha256=label_hash)
        encoded = json.dumps(output, indent=2, sort_keys=True, allow_nan=False)
    except OSError:
        print("task binding: could not read input file", file=sys.stderr)
        return 2
    except (ValueError, UnicodeError, RecursionError, OverflowError) as exc:
        print(f"task binding: {exc}", file=sys.stderr)
        return 2
    print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
