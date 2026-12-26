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
