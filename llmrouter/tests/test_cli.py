"""The CLI: explain, calibrate, and the eval CI gate."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from llmrouter import BackendRegistry, BackendSpec, PriceRegistry, Router
from llmrouter.cli import evaluate_cases, load_cases, main


CASES = (
    '{"text": "hello there", "workload": "chat", "session_id": "s1"}\n'
    '{"text": "write a quicksort in python", "workload": "code"}\n'
)

@pytest.mark.parametrize("source", ["file", "stdin"])
@pytest.mark.parametrize(("row", "error"), [
    ('{"text": "fixture-marker"', "invalid JSON"),
    ("null", "expected a JSON object"),
    ("[]", "expected a JSON object"),
])
def test_eval_jsonl_reports_physical_line(source, row, error, tmp_path, monkeypatch, capsys):
    data = CASES.splitlines()[0] + "\n# a comment\n\n" + row + "\n"
    path = tmp_path / "cases.jsonl"
    if source == "stdin":
        monkeypatch.setattr("sys.stdin", io.StringIO(data))
    else:
        path.write_text(data, encoding="utf-8")

    rc = main(["eval", "--data", "-" if source == "stdin" else str(path)])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert captured.err == f"error: line 4: {error}\n"


@pytest.fixture()
def case_file(tmp_path):
    p = tmp_path / "cases.jsonl"
    p.write_text(CASES, encoding="utf-8")
    return str(p)


def test_explain_prints_an_auditable_decision(capsys):
    rc = main(["explain", "--prompt", "hi", "--workload", "chat"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "model=" in out and "workload=chat" in out and "ttl:" in out


def test_eval_reports_mix_and_quality(case_file, capsys):
    rc = main(["eval", "--data", case_file])
    out = capsys.readouterr().out
    assert rc == 0
    assert "routing mix" in out and "avg quality" in out


def test_eval_ci_gate_passes_above_floor(case_file, capsys):
    rc = main(["eval", "--data", case_file, "--ci", "--quality-floor", "0.75"])
    assert rc == 0
    assert "CI gate passed" in capsys.readouterr().out


def test_eval_ci_gate_fails_below_floor(case_file, capsys):
    rc = main(["eval", "--data", case_file, "--ci",
               "--quality-floor", "0.999", "--min-quality", "0.0"])
    assert rc == 1
    assert "CI gate FAILED" in capsys.readouterr().out


def test_eval_ci_gate_fails_on_min_quality_excluding_everything(
        case_file, capsys):
    rc = main(["eval", "--data", case_file, "--ci",
               "--min-quality", "0.999"])
    assert rc == 1
    assert "unroutable" in capsys.readouterr().out


def test_eval_reports_misroutes_vs_expected_model(tmp_path, capsys):
    p = tmp_path / "cases.jsonl"
    p.write_text(
        json.dumps({"text": "hi", "workload": "chat",
                    "expected_model": "claude-haiku-class"}) + "\n",
        encoding="utf-8")
    rc = main(["eval", "--data", str(p), "--fail-on-misroute", "--ci"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "misroute" in out


def test_calibrate_prints_an_operating_point(case_file, capsys):
    rc = main(["calibrate", "--data", case_file,
               "--target-strong-pct", "0.5", "--quiet"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "calibrated min_quality" in out
    assert "Weights(min_quality=" in out


def test_calibrate_full_table_without_quiet(case_file, capsys):
    rc = main(["calibrate", "--data", case_file, "--target-strong-pct", "0.9"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "min_quality" in out and "strong_share" in out


# --------------------------------------------------------------------------- #
# eval v2: metrics, assertions, drift gate
# --------------------------------------------------------------------------- #
def _json_docs(text: str) -> list[dict]:
    """Parse consecutive pretty-printed JSON documents from CLI output
    (the eval report and, with --ci --json, the appended gate verdict)."""
    dec = json.JSONDecoder()
    docs: list[dict] = []
    idx = text.find("{")
    while idx != -1:
        obj, end = dec.raw_decode(text, idx)
        docs.append(obj)
        idx = text.find("{", end)
    return docs


def test_eval_report_carries_the_new_metrics(case_file, capsys):
    rc = main(["eval", "--data", case_file, "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    report = json.loads(out)
    assert report["schema"] == "llmrouter-eval-v1"
    for key in ("best_selection_rate", "est_cost_frontier_baseline_usd",
                "savings_vs_frontier_pct", "per_workload", "stickiness",
                "robustness", "workload_mismatches", "tier_violations",
                "decision_p95_ms"):
        assert key in report
    assert report["best_selection_rate"] == 1.0
    assert report["robustness"]["pairs"] == 0  # no pair_id in this file


def test_eval_expected_tier_passes_on_strong(tmp_path, capsys):
    p = tmp_path / "cases.jsonl"
    p.write_text(
        json.dumps({"text": "hi", "workload": "chat",
                    "expected_tier": "strong"}) + "\n",
        encoding="utf-8")
    rc = main(["eval", "--data", str(p), "--ci"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "CI gate passed" in out


def test_eval_expected_tier_fails_on_wrong_tier(tmp_path, capsys):
    p = tmp_path / "cases.jsonl"
    p.write_text(
        json.dumps({"text": "hi", "workload": "chat",
                    "expected_tier": "weak"}) + "\n",
        encoding="utf-8")
    rc = main(["eval", "--data", str(p), "--ci"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "tier violation" in out
    assert "gpt-frontier-class" in out  # names the tier members


def test_eval_expected_workload_tests_inference(tmp_path, capsys):
    p = tmp_path / "cases.jsonl"
    p.write_text(
        json.dumps({"text": "fix the failing test",
                    "tools": [{"name": "grep", "description": "search"}],
                    "expected_workload": "agent"}) + "\n" +
        json.dumps({"text": "plain question", "expected_workload": "chat"}) + "\n",
        encoding="utf-8")
    rc = main(["eval", "--data", str(p), "--ci"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "CI gate passed" in out


def test_eval_workload_mismatch_fails_gate(tmp_path, capsys):
    p = tmp_path / "cases.jsonl"
    p.write_text(
        json.dumps({"text": "fix the failing test",
                    "tools": [{"name": "grep", "description": "search"}],
                    "expected_workload": "rag"}) + "\n",
        encoding="utf-8")
    rc = main(["eval", "--data", str(p), "--ci"])
    assert rc == 1
    assert "workload mismatch" in capsys.readouterr().out


def test_eval_image_blocks_pass_through_uncoerced(tmp_path, capsys):
    # has_images() must see content-block arrays through the case loader —
    # str()-coercing content would silently disable vision inference.
    p = tmp_path / "cases.jsonl"
    p.write_text(
        json.dumps({"messages": [{"role": "user", "content": [
            {"type": "image"}, {"type": "text", "content": "describe"}]}],
            "expected_workload": "vision"}) + "\n",
        encoding="utf-8")
    rc = main(["eval", "--data", str(p), "--ci"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "CI gate passed" in out


def test_eval_session_stickiness_sequence(tmp_path, capsys):
    p = tmp_path / "cases.jsonl"
    p.write_text(
        json.dumps({"text": "remember 42", "workload": "chat",
                    "session_id": "seq"}) + "\n" +
        json.dumps({"text": "what was it?", "workload": "chat",
                    "session_id": "seq",
                    "expect_reused_session": True}) + "\n",
        encoding="utf-8")
    rc = main(["eval", "--data", str(p), "--json", "--ci"])
    out = capsys.readouterr().out
    assert rc == 0
    report = _json_docs(out)[0]
    assert report["stickiness"]["asserted_turns"] == 1
    assert report["stickiness"]["reused"] == 1
    assert report["stickiness"]["violations"] == []


def test_eval_stickiness_violation_fails_gate(tmp_path, capsys):
    p = tmp_path / "cases.jsonl"
    p.write_text(
        json.dumps({"text": "first turn", "workload": "chat",
                    "session_id": "seq",
                    "expect_reused_session": True}) + "\n",
        encoding="utf-8")
    rc = main(["eval", "--data", str(p), "--ci"])
    assert rc == 1
    assert "stickiness violation" in capsys.readouterr().out


def test_eval_write_baseline_and_drift_gate(tmp_path, capsys):
    p = tmp_path / "cases.jsonl"
    p.write_text(
        json.dumps({"text": "hi", "workload": "chat"}) + "\n",
        encoding="utf-8")
    baseline = tmp_path / "baseline.json"

    rc = main(["eval", "--data", str(p), "--json",
               "--write-baseline", str(baseline)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "baseline written" in out
    committed = json.loads(baseline.read_text(encoding="utf-8"))
    assert committed["schema"] == "llmrouter-eval-v1"

    # Same cases vs the committed baseline: pass.
    rc = main(["eval", "--data", str(p), "--json", "--ci",
               "--baseline", str(baseline)])
    assert rc == 0

    # Perturbed case set vs the baseline: named regressions, exit 1.
    bad = tmp_path / "bad.jsonl"
    bad.write_text(
        json.dumps({"text": "hi", "workload": "chat",
                    "expected_model": "claude-haiku-class"}) + "\n",
        encoding="utf-8")
    rc = main(["eval", "--data", str(bad), "--json", "--ci",
               "--fail-on-misroute", "--baseline", str(baseline)])
    out = capsys.readouterr().out
    assert rc == 1
    gate = _json_docs(out)[-1]
    assert gate["gate"] == "failed"
    assert any("misroutes grew" in f or "avg_quality regressed" in f
               for f in gate["failures"])


def test_eval_missing_baseline_file_errors(tmp_path, capsys):
    p = tmp_path / "cases.jsonl"
    p.write_text(json.dumps({"text": "hi"}) + "\n", encoding="utf-8")
    rc = main(["eval", "--data", str(p), "--ci",
               "--baseline", str(tmp_path / "nope.json")])
    assert rc == 2
    assert "cannot read baseline" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# model/backend pair assertions
# --------------------------------------------------------------------------- #
PAIRS = json.loads((Path(__file__).parent / "fixtures" / "eval-pairs.json").read_text(encoding="utf-8"))


def _evaluate_pairs(tmp_path, cases):
    path = tmp_path / "cases.jsonl"
    path.write_text("".join(json.dumps(case) + "\n" for case in cases), encoding="utf-8")
    router = Router(PriceRegistry(), BackendRegistry([
        BackendSpec(b["id"], models=tuple(b["models"]), cost_factor=b["cost_factor"])
        for b in PAIRS["backends"]]))
    return evaluate_cases(router, load_cases(str(path)), measure_latency=False)


def test_eval_pair_assertions_match_the_shared_fixture(tmp_path):
    report = _evaluate_pairs(tmp_path, PAIRS["cases"])
    assert {key: report.get(key) for key in PAIRS["report"]} == PAIRS["report"]


@pytest.mark.parametrize("fields, error", PAIRS["invalid"])
def test_eval_names_the_line_of_an_invalid_pair_field(tmp_path, fields, error):
    with pytest.raises(ValueError) as caught:
        _evaluate_pairs(tmp_path, [{"text": "valid"}, {"text": "invalid", **fields}])
    assert str(caught.value) == error


def test_eval_pair_violation_fails_gate_and_drift(tmp_path, capsys):
    path, baseline = tmp_path / "cases.jsonl", tmp_path / "baseline.json"
    case = {"text": "hi", "workload": "chat", "constraints": {"allowed_models": ["gpt-mini-class"]}}

    def run(expected, *flags):
        path.write_text(json.dumps({**case, **expected}) + "\n", encoding="utf-8")
        rc = main(["eval", "--data", str(path), "--quality-floor", "0", *flags])
        return rc, capsys.readouterr().out

    rc, out = run({}, "--json", "--write-baseline", str(baseline))
    assert rc == 0 and "pair_violations" not in out
    rc, out = run({"expected_backend": "openai"}, "--ci", "--baseline", str(baseline))
    assert rc == 0 and "pair violations" not in out
    rc, out = run({"expected_backend": "anthropic"}, "--ci", "--baseline", str(baseline))
    assert rc == 1
    assert 'line 1: expected backend "anthropic", got "openai"' in out
    assert "1 pair violation(s)" in out
    assert "pair_violations grew: 1 vs baseline 0" in out
