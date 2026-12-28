"""A source-neutral synthetic cache-evidence diagnostic, not a routing policy.

Inputs are invented declarations, including optional local synthetic fixtures.
Matching frame/pair labels do NOT authenticate a host or establish actual
KV cache residency.
This module deliberately does not import the router or any provider.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys


MAX_FIXTURE_BYTES = 64 * 1024
MAX_PAIRS = 16
MAX_TOKENS = 10_000_000
MAX_AGE_MS = 60_000
MAX_CLOCK_MS = (1 << 53) - 1
ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}", re.ASCII)
KINDS = {"host_declared_residency", "estimate"}


def _fields(value, names):
    if type(value) is not dict or len(value) != len(names) or value.keys() != names:
        raise ValueError("invalid diagnostic object fields")


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("diagnostic integer out of bounds")
    return value


def _label(value):
    if type(value) is not str or len(value) > 64 or ID.fullmatch(value) is None:
        raise ValueError("invalid diagnostic label")
    return value


def _pair(value):
    if type(value) is not list or len(value) != 2:
        raise ValueError("expected an exact model/backend pair")
    return (_label(value[0]), _label(value[1]))


def diagnose(fixture):
    """Validate one bounded synthetic frame; never modify selection or usage.

    One sample per exact authorized fixture pair. Absent/expired evidence
    yields null counts, not a claim of zero cache reuse. A fresh declaration
    can contain zero matching tokens. No host authenticity is implied.
    """
    _fields(fixture, {
        "version", "mode", "frame", "clockMs", "maxAgeMs",
        "authorizedPairs", "samples",
    })
    if type(fixture["version"]) is not int or fixture["version"] != 1:
        raise ValueError("unsupported diagnostic version")
    if type(fixture["mode"]) is not str or fixture["mode"] != "synthetic":
        raise ValueError("only synthetic fixtures are supported")

    frame = _label(fixture["frame"])
    clock = _integer(fixture["clockMs"], 0, MAX_CLOCK_MS)
    max_age = _integer(fixture["maxAgeMs"], 1, MAX_AGE_MS)
    authorized = fixture["authorizedPairs"]
    samples = fixture["samples"]
    if type(authorized) is not list or len(authorized) > MAX_PAIRS:
        raise ValueError("authorized pair limit exceeded")
    if type(samples) is not list or len(samples) > len(authorized):
        raise ValueError("sample limit exceeded")

    pairs = set(_pair(value) for value in authorized)
    if len(pairs) != len(authorized):
        raise ValueError("duplicate authorized pair")
    by_pair = {}
    for sample in samples:
        _fields(sample, {
            "frame", "pair", "kind", "sampledAtMs",
            "eligiblePrefixTokens", "matchingPrefixTokens",
        })
        if _label(sample["frame"]) != frame:
            raise ValueError("sample belongs to another diagnostic frame")
        pair = _pair(sample["pair"])
        if pair not in pairs or pair in by_pair:
            raise ValueError("unauthorized or duplicate sample pair")
        kind = sample["kind"]
        if type(kind) is not str or kind not in KINDS:
            raise ValueError("unknown diagnostic evidence kind")
        at = _integer(sample["sampledAtMs"], 0, clock)
        eligible = _integer(sample["eligiblePrefixTokens"], 1, MAX_TOKENS)
        matched = _integer(sample["matchingPrefixTokens"], 0, eligible)
        age = clock - at
        by_pair[pair] = {
            "kind": kind,
            "status": "expired" if age >= max_age else "fresh",
            "ageMs": age,
            "eligiblePrefixTokens": eligible if age < max_age else None,
            "matchingPrefixTokens": matched if age < max_age else None,
        }

    return {
        "version": 1, "mode": "synthetic", "diagnosticOnly": True,
        "frame": frame, "clockMs": clock, "maxAgeMs": max_age,
        "pairs": [
            {"pair": list(pair), **by_pair.get(pair, {
                "kind": None, "status": "missing", "ageMs": None,
                "eligiblePrefixTokens": None, "matchingPrefixTokens": None,
            })}
            for pair in sorted(pairs)
        ],
    }


def demonstration():
    """No prompts, keys, credentials, provider calls, or cache-index access."""
    frame = "fixture-request"
    model = "fixture-model"

    def sample(backend, kind, at, matched):
        return {
            "frame": frame, "pair": [model, backend], "kind": kind,
            "sampledAtMs": at, "eligiblePrefixTokens": 4096,
            "matchingPrefixTokens": matched,
        }

    return {
        "version": 1, "mode": "synthetic", "frame": frame,
        "clockMs": 10_000, "maxAgeMs": 500,
        "authorizedPairs": [
            [model, backend]
            for backend in ("declared", "estimated", "zero", "expired", "missing")
        ],
        "samples": [
            sample("declared", "host_declared_residency", 9_900, 3072),
            sample("estimated", "estimate", 9_800, 2048),
            sample("zero", "host_declared_residency", 10_000, 0),
            sample("expired", "host_declared_residency", 9_500, 4096),
        ],
    }


def _unique_object(items):
    value = {}
    for key, item in items:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _reject_constant(_):
    raise ValueError("nonfinite JSON number")


def _load_fixture(path):
    if not path.is_file():
        raise ValueError("expected a regular fixture file")
    with path.open("rb") as stream:
        content = stream.read(MAX_FIXTURE_BYTES + 1)
    if len(content) > MAX_FIXTURE_BYTES:
        raise ValueError("fixture exceeds byte limit")
    return json.loads(
        content.decode("utf-8"), object_pairs_hook=_unique_object,
        parse_constant=_reject_constant,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline synthetic cache-evidence diagnostic.")
    parser.add_argument("--fixture", type=Path, help="Local synthetic JSON fixture (max 64 KiB).")
    args = parser.parse_args(argv)
    try:
        fixture = demonstration() if args.fixture is None else _load_fixture(args.fixture)
        report = diagnose(fixture)
    except (OSError, ValueError, RecursionError):
        # Do not echo arbitrary fixture contents into logs, even on rejection.
        print("cache evidence: invalid synthetic fixture", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
