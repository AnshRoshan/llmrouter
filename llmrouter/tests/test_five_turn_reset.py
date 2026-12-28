"""Validate the hand-calculated synthetic ledger, without executing a replay."""

import json
from pathlib import Path


def test_five_turn_reset_expected_ledger():
    path = Path(__file__).parent / "fixtures" / "five-turn-reset-v1.json"
    ledger = json.loads(path.read_text(encoding="utf-8"))
    assert (ledger["id"], ledger["version"], ledger["mode"]) == ("five-turn-reset", 1, "synthetic")
    assert ledger["units"] == "fixture units only"
    costs = ledger["costs"]
    assert costs == {"A": 0, "B": 2, "rejection": 0}
    assert ledger["events"] == [
        {"turn": 3, "when": "on_attempt", "route": "A", "event": "quota_rejection"},
        {"turn": 5, "when": "before_selection", "route": "A", "event": "quota_reset"},
    ]

    expected = {
        "switch_back": ("AAABA", "AABBA", 4),
        "sticky": ("AAABB", "AABBB", 6),
    }
    cases = ledger["cases"]
    assert [case["policy"] for case in cases] == list(expected)
    inputs = [row["input"] for row in cases[0]["turns"]]
    for case in cases:
        selected, served, total = expected[case["policy"]]
        turns = case["turns"]
        assert [row["turn"] for row in turns] == [1, 2, 3, 4, 5]
        assert [row["input"] for row in turns] == inputs
        for row, first, reply in zip(turns, selected, served, strict=True):
            # A is still eligible when first attempted on turn 3, and back before turn 5.
            assert row["eligible"] == (["B"] if row["turn"] == 4 else ["A", "B"])
            assert row["selected"] == first
            assert row["served"] == reply
            assert row["success"] is True
            rejected = [{"route": "A", "reason": "quota", "cost": 0}] if row["turn"] == 3 else []
            assert row["rejected"] == rejected
            assert row["cost"] == costs[reply] + sum(attempt["cost"] for attempt in row["rejected"])
        assert sum(row["cost"] for row in turns) == case["expectedCost"] == total
