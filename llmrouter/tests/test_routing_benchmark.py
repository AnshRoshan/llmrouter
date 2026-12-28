"""The offline routing benchmark reports every case, whatever its speed."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[1]
SCRIPT = BASE / "eval/routing/benchmark.py"
ROWS = BASE / "tests/fixtures/routing-benchmark.json"
REFUSED = json.loads((BASE / "tests/fixtures/routing-benchmark-refused.json").read_text(encoding="utf-8"))


def run(*args):
    return subprocess.run([sys.executable, "-IB", str(SCRIPT), *args],
                          text=True, capture_output=True, check=False, timeout=60)


def test_smoke_reports_every_case_and_the_pairs_node_chooses():
    result = run("--iterations", "3", "--warmup", "1", "--json")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["schema"] == "llmrouter-routing-benchmark-v1"
    assert (report["evidence"], report["iterations"], report["warmup"]) == ("synthetic", 3, 1)
    assert report["runtime"] and report["platform"]
    for row in report["rows"]:
        assert 0 <= row.pop("decision_p50_ms") <= row.pop("decision_p95_ms")
    assert report["rows"] == json.loads(ROWS.read_text(encoding="utf-8"))


@pytest.mark.parametrize("option", ["--iterations", "--warmup"])
@pytest.mark.parametrize("value", REFUSED)
def test_a_count_out_of_range_is_refused_before_any_measurement(option, value):
    result = run(f"{option}={value}")
    assert (result.returncode, result.stdout) == (2, "")
    assert "must be a whole number from 1 to 10000" in result.stderr
