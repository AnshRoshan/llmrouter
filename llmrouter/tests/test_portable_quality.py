"""Shared quality feature goldens; v1 behavior is intentionally retained."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from llmrouter import (BackendRegistry, BackendSpec, CHECKPOINT_FORMAT, FEATURE_NAMES,
                       Message, PolicyEngine, PORTABLE_CHECKPOINT_FORMAT,
                       PriceCard, PriceRegistry, QualityModel, RoutingRequest,
                       WorkloadClass, WorkloadResolver)
from llmrouter.cli import main
from llmrouter.learning import FeedbackSample, ModelHead, extract_features, load_feedback, parse_feedback_line, train_heads

FIXTURE = json.loads((Path(__file__).parent / "fixtures/quality-features.json").read_text(encoding="utf-8"))


def request(case: dict) -> RoutingRequest:
    raw = case["request"]
    return RoutingRequest(tuple(Message(m["role"], m["content"]) for m in raw["messages"]),
                          workload=WorkloadClass(raw["workload"]),
                          tools=tuple(raw["tools"]), retrieved=tuple(raw["retrieved"]))


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda c: c["label"])
def test_shared_legacy_and_portable_features(case):
    assert list(FEATURE_NAMES) == FIXTURE["feature_names"]
    req = request(case)
    assert extract_features(req, req.workload) == pytest.approx(case["python_v1"], abs=1e-12)
    assert extract_features(req, req.workload, checkpoint_format=PORTABLE_CHECKPOINT_FORMAT) == pytest.approx(
        case["portable_v2"], abs=1e-12)


def _checkpoint(fmt):
    # Two equally priced routes, only the synthetic head on a varies. The
    # previous UTF-16 feature difference pushed this head over b in Node.
    return QualityModel({"a": ModelHead(-.36, (0.0,) * 16 + (1.0,), 100)},
                        checkpoint_format=fmt)


@pytest.mark.parametrize("fmt", [CHECKPOINT_FORMAT, PORTABLE_CHECKPOINT_FORMAT])
def test_checkpoint_selects_its_own_encoder_at_model_boundary(fmt):
    qm = QualityModel.loads(_checkpoint(fmt).to_json())
    assert qm.checkpoint_format == fmt
    assert qm.to_json() == _checkpoint(fmt).to_json()
    prices = PriceRegistry({m: PriceCard(m, 1, 1) for m in ("a", "b")})
    backends = BackendRegistry([BackendSpec("provider", models=("a", "b"))])
    req = request(FIXTURE["cases"][1])
    d = PolicyEngine(prices, backends, WorkloadResolver(), quality_model=qm).decide(req)
    assert d.model_id == "b"
    by_model = {c.model_id: c.quality for c in d.candidates}
    assert by_model["a"] == pytest.approx(.4754623530695665, abs=1e-12)
    assert by_model["b"] == .5


def test_portable_training_preserves_supplied_features_and_rejects_mixed_samples():
    case = next(c for c in FIXTURE["cases"] if c["label"] == "literal-structured-blocks")
    row = {**case["request"], "model_a": "a", "model_b": "b", "winner": "a"}
    samples = parse_feedback_line(row, checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)
    assert [s.outcome for s in samples] == [1, 0]
    assert all(s.checkpoint_format == PORTABLE_CHECKPOINT_FORMAT for s in samples)
    assert samples[0].features == pytest.approx(case["portable_v2"], abs=1e-12)
    v1 = FeedbackSample(samples[0].features, "a", 1.0)
    with pytest.raises(ValueError, match="feedback feature format"):
        train_heads([*samples, v1], checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)
    with pytest.raises(ValueError, match="feedback feature format"):
        train_heads(samples)
    bad = FeedbackSample((0.0,), "a", 1.0, PORTABLE_CHECKPOINT_FORMAT)
    with pytest.raises(ValueError, match="17 bounded features"):
        train_heads([bad], checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)
    model, reports = train_heads(samples, checkpoint_format=PORTABLE_CHECKPOINT_FORMAT,
                                min_samples=1, epochs=1, holdout=0)
    assert model.checkpoint_format == PORTABLE_CHECKPOINT_FORMAT
    assert {r.model_id for r in reports} == {"a", "b"}


def test_train_cli_portable_opt_in(tmp_path):
    dataset = tmp_path / "feedback.jsonl"
    output = tmp_path / "trained.json"
    row = {"messages": [{"role": "user", "content": "🙂\u2028café\u2029数据"}],
           "workload": "chat", "model": "gpt-mini-class", "outcome": 1}
    # Literal Unicode line separators are valid JSON string contents, not
    # physical JSONL record separators. Use the real loader/CLI.
    dataset.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    assert len(load_feedback(str(dataset), checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)) == 1
    assert main(["train", "--data", str(dataset), "--out", str(output), "--portable",
                 "--min-samples", "1", "--epochs", "2", "--holdout", "0"]) == 0
    loaded = QualityModel.load(str(output))
    assert loaded.checkpoint_format == PORTABLE_CHECKPOINT_FORMAT
    assert "gpt-mini-class" in loaded.heads


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), 2**53])
def test_portable_tool_numeric_rejection(bad):
    req = RoutingRequest((Message("user", "hello"),), tools=({"name": "calc", "value": bad},))
    with pytest.raises(ValueError, match="finite numbers and safe integers"):
        extract_features(req, WorkloadClass.CHAT, checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)


def test_portable_rejects_unpaired_surrogate():
    req = RoutingRequest((Message("user", "invalid \ud800"),))
    with pytest.raises(ValueError, match="Unicode scalar strings"):
        extract_features(req, WorkloadClass.CHAT, checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)


@pytest.mark.parametrize("field, value", [("samples", 1.5), ("samples", "2"),
                                            ("samples", -1), ("bias", "0"),
                                            ("weights", [0] * 16)])
def test_portable_checkpoint_rejects_coercions(field, value):
    bad = _checkpoint(PORTABLE_CHECKPOINT_FORMAT).to_dict()
    bad["heads"]["a"][field] = value
    with pytest.raises(ValueError, match="portable checkpoint"):
        QualityModel.from_dict(bad)


def test_portable_checkpoint_rejects_bad_shrinkage():
    bad = _checkpoint(PORTABLE_CHECKPOINT_FORMAT).to_dict()
    bad["shrinkage_k"] = 0
    with pytest.raises(ValueError, match="shrinkage_k"):
        QualityModel.from_dict(bad)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e309", "-1e309",
                                     str(10**400), str(-(10**400))],
                         ids=["nan", "positive-inf", "negative-inf", "positive-exp-overflow",
                              "negative-exp-overflow", "positive-int-overflow", "negative-int-overflow"])
def test_portable_cli_rejects_nonfinite_raw_labels(tmp_path, capsys, literal):
    dataset = tmp_path / "feedback.jsonl"
    output = tmp_path / "trained.json"
    dataset.write_text('{"text":"valid","model":"a","outcome":1}\n'
                       + '{"text":"invalid","model":"a","outcome":' + literal + '}\n',
                       encoding="utf-8")
    assert main(["train", "--data", str(dataset), "--out", str(output), "--portable"]) == 2
    captured = capsys.readouterr()
    assert captured.err == "error: line 2: portable feedback outcome must be finite\n"
    assert captured.out == ""
    assert not output.exists()


@pytest.mark.parametrize("row", ["null", "[]", "17", "true", '\"string\"'])
def test_portable_cli_requires_object_rows(tmp_path, capsys, row):
    dataset = tmp_path / "feedback.jsonl"
    output = tmp_path / "trained.json"
    dataset.write_text('{"text":"valid","model":"a","outcome":1}\n' + row + '\n',
                       encoding="utf-8")
    assert main(["train", "--data", str(dataset), "--out", str(output), "--portable"]) == 2
    captured = capsys.readouterr()
    assert captured.err == "error: line 2: portable feedback row must be a JSON object\n"
    assert captured.out == ""
    assert not output.exists()


@pytest.mark.parametrize("value, expected", [(-.5, 0), (0, 0), (.25, .25), (2, 1),
                                              (True, 1), (False, 0), ("good", 1),
                                              ("tie", .5), ("wrong", 0), ("1", 1)])
def test_portable_retains_finite_and_alias_label_semantics(value, expected):
    row = {"text": "ok", "model": "a", "outcome": value}
    assert parse_feedback_line(row)[0].outcome == expected
    assert parse_feedback_line(row, checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)[0].outcome == expected


@pytest.mark.parametrize("value, legacy", [(float("nan"), 0), (float("inf"), 1), (float("-inf"), 0)])
def test_legacy_nonfinite_label_semantics_remain_unchanged(value, legacy):
    row = {"text": "ok", "model": "a", "outcome": value}
    assert parse_feedback_line(row)[0].outcome == legacy
    with pytest.raises(ValueError, match="portable feedback outcome must be finite"):
        parse_feedback_line(row, checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)


@pytest.mark.parametrize("value", [10**400, -(10**400)], ids=["positive", "negative"])
def test_portable_integer_overflow_does_not_change_legacy(value):
    row = {"text": "ok", "model": "a", "outcome": value}
    with pytest.raises(OverflowError):
        parse_feedback_line(row)
    with pytest.raises(ValueError, match="portable feedback outcome must be finite"):
        parse_feedback_line(row, checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)
