import json
from pathlib import Path

import pytest

from llmrouter.canonical_identity import (
    CANONICAL_V2, IdentityConfig, canonical_digest, canonical_encode,
)

ROWS = json.loads((Path(__file__).parent / "fixtures" / "canonical-identity.json").read_text())


@pytest.mark.parametrize("row", ROWS, ids=[row["name"] for row in ROWS])
def test_golden_bytes_and_hash(row):
    assert canonical_encode(row["value"]).hex() == row["bytes_hex"]
    assert canonical_digest("golden", row["value"]) == row["digest"]


def test_key_order_types_and_domain():
    assert canonical_encode({"2": 2, "1": 1}) == canonical_encode({"1": 1, "2": 2})
    assert len({canonical_digest("x", value) for value in [None, False, 0, "0", [], {}]}) == 6
    assert canonical_digest("a", "b") != canonical_digest("ab", "")
    assert canonical_encode("é") != canonical_encode("e\u0301")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 2**53, 1e20, "\ud800", {"\udfff": 0}, {3: "3"}, {1, 2}, object()])
def test_reject_noncanonical(value):
    with pytest.raises(ValueError):
        canonical_encode(value)


def test_bounds_and_config():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValueError, match="nesting"):
        canonical_encode(cycle)
    with pytest.raises(ValueError, match="byte limit"):
        canonical_encode("a" * (16 * 1024 * 1024))
    assert IdentityConfig(CANONICAL_V2, "tenant-a").namespace == "tenant-a"
    for args in [(CANONICAL_V2, None), (CANONICAL_V2, " "), ("wrong", None), ("legacy-v1", "tenant"), (CANONICAL_V2, "\ud800")]:
        with pytest.raises(ValueError):
            IdentityConfig(*args)
