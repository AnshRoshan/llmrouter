"""The opt-in holdout of whole dataset groups in the offline trainer. All rows are synthetic."""
import json
import random

import pytest

from llmrouter.cli import main as cli_main
from llmrouter.learning import (
    SplitCounts, count_split, held_out_groups, load_feedback, parse_feedback_line, train_heads,
)
from llmrouter.pricing import PriceCard
from llmrouter.types import WorkloadClass


def rows(groups=10, repeats=3, model="m"):
    """Each group repeats one judgment, as several raters or a re-run do."""
    return [{"text": f"synthetic {g}", "model": model, "outcome": g % 2, "group": f"g{g}"}
            for g in range(groups) for _ in range(repeats)]


def samples(data):
    return [sample for row in data for sample in parse_feedback_line(row)]


def train(data, **options):
    model, reports = train_heads(samples(data), epochs=2, group_holdout=True, **options)
    return model, {report.model_id: report for report in reports}


def write(tmp_path, data):
    path = tmp_path / "feedback.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in data), encoding="utf-8")
    return str(path)


def test_no_group_is_on_both_sides_of_any_head():
    pairs = [{"text": f"pair {g}", "model_a": "a", "model_b": "b", "winner": "tie", "group": f"g{g}"}
             for g in range(10)]
    data = rows() + pairs
    held_out = held_out_groups(samples(data))
    assert len(held_out) == 2  # 0.2 of the ten groups, not of the 50 samples
    model, reports = train(data)
    # Each head has every group: the same two are held out for all of them.
    assert reports["m"].split == SplitCounts(24, 6, 8, 2)
    assert reports["a"].split == reports["b"].split == SplitCounts(8, 2, 8, 2)
    assert {mid: head.samples for mid, head in model.heads.items()} == {"a": 8, "b": 8, "m": 24}
    assert count_split(samples(data), held_out) == SplitCounts(40, 10, 8, 2)


def test_held_out_labels_never_reach_a_head():
    data = rows()
    held_out = held_out_groups(samples(data))
    flipped = [{**row, "outcome": 1 - row["outcome"]} if row["group"] in held_out else row for row in data]
    assert flipped != data
    assert train(flipped)[0].to_dict() == train(data)[0].to_dict()


def test_a_pairwise_row_gives_its_group_to_both_samples():
    a, b = parse_feedback_line({"text": "t", "model_a": "a", "model_b": "b", "winner": "tie", "group": "g"})
    assert (a.group, b.group, a.outcome, b.outcome) == ("g", "g", .5, .5)


def test_the_seed_decides_the_split_and_the_order_of_the_rows_does_not():
    data = rows(20)
    shuffled = random.Random(1).sample(data, len(data))
    split = held_out_groups(samples(data), seed=3)
    assert held_out_groups(samples(shuffled), seed=3) == split
    assert any(held_out_groups(samples(data), seed=seed) != split for seed in range(4, 9))
    assert train(data, seed=3)[0].to_dict() == train(data, seed=3)[0].to_dict()


def test_many_held_out_rows_give_a_head_no_trust():
    base = rows()
    held_out = sorted(held_out_groups(samples(base)))
    training = next(row["group"] for row in base if row["group"] not in held_out)

    def thin(kept, away):
        return ([{"text": f"kept {i}", "model": "thin", "outcome": 1, "group": training} for i in range(kept)]
                + [{"text": f"away {i}", "model": "thin", "outcome": 1, "group": held_out[0]} for i in range(away)])

    # Seven training rows are under min_samples=8, whatever is held out: the prior stays.
    model, reports = train(base + thin(7, 500))
    assert "thin" not in model.heads
    report = reports["thin"]
    assert (report.samples, report.split) == (507, SplitCounts(7, 500, 1, 1))
    assert report.train_accuracy is None and report.eval_accuracy is None
    # With eight there is a head, which 500 rows held out make no more confident.
    few, many = (train(base + thin(8, away))[0] for away in (0, 500))
    assert few.heads["thin"] == many.heads["thin"]
    assert many.heads["thin"].samples == 8
    card = PriceCard("thin", input_per_mtok=1, output_per_mtok=1, quality_prior={"chat": .5})
    x = samples(thin(1, 0))[0].features
    assert many.quality(card, WorkloadClass.CHAT, x) == few.quality(card, WorkloadClass.CHAT, x)


def test_a_head_without_a_held_out_row_has_no_eval_accuracy():
    base = rows()
    held_out = held_out_groups(samples(base))
    training = next(row["group"] for row in base if row["group"] not in held_out)
    sparse = [{"text": f"s{i}", "model": "sparse", "outcome": 1, "group": training} for i in range(9)]
    report = train(base + sparse)[1]["sparse"]
    assert report.eval_accuracy is None and report.train_accuracy is not None
    # And one with nothing but held-out rows has no head.
    away = [{**row, "model": "away", "group": min(held_out)} for row in sparse]
    model, reports = train(base + away, min_samples=0)
    assert "away" not in model.heads and reports["away"].split == SplitCounts(0, 9, 0, 1)


@pytest.mark.parametrize("groups, holdout", [
    (1, .2), (4, .2), (10, 0), (10, 1), (10, -.5), (10, 1.5), (10, float("nan")),
])
def test_a_split_with_an_empty_side_is_refused(groups, holdout):
    with pytest.raises(ValueError, match="leaves none"):
        train(rows(groups), holdout=holdout)


def test_a_row_without_a_group_is_refused_with_its_line(tmp_path):
    for missing in ({}, {"group": ""}, {"group": 7}, {"group": None}):
        data = rows()
        data[4] = {"text": "synthetic", "model": "m", "outcome": 1, **missing}
        path = write(tmp_path, data)
        with pytest.raises(ValueError, match="line 5: .*'group'"):
            load_feedback(path, require_group=True)
        assert len(load_feedback(path)) == len(data)  # as ever without the holdout
        with pytest.raises(ValueError, match="group"):
            train(data)


def test_without_the_option_a_group_changes_nothing():
    data = [{"text": "abc" * (i % 5 + 1), "workload": ("chat", "code")[i % 2], "model": "m",
             "outcome": i % 3 == 0, "group": f"g{i // 2}"} for i in range(10)]
    model, (report,) = train_heads(samples(data), epochs=3)
    head = model.heads["m"]
    # The head that the trainer fitted before groups existed.
    assert (head.samples, report.train_accuracy, report.eval_accuracy, report.split) == (10, .75, 0, None)
    assert head.bias == pytest.approx(-0.2860065387512917)
    assert [w for w in head.weights if w] == pytest.approx(
        [-0.176917255, -0.108878787, -0.011431842, -0.285796042, -0.056328218], rel=1e-6)
    assert set(model.to_dict()) == {"format", "shrinkage_k", "feature_names", "heads"}


@pytest.mark.parametrize("portable", [[], ["--portable"]])
def test_command_line(tmp_path, capsys, portable):
    held_out = min(held_out_groups(samples(rows())))
    data = rows() + [{**row, "model": "away", "group": held_out} for row in rows(3)]
    out = tmp_path / "quality.json"
    command = ["train", "--data", write(tmp_path, data), "--out", str(out), "--epochs", "2", *portable]
    assert cli_main([*command, "--group-holdout"]) == 0
    printed = capsys.readouterr().out
    assert "training: 24 rows in 8 groups  held out: 15 rows in 2 groups" in printed
    lines = {line.split()[0]: line for line in printed.splitlines() if line.strip()}
    assert "24/8" in lines["m"] and "6/2" in lines["m"]
    assert "0/0" in lines["away"] and "9/1" in lines["away"] and "keeps its prior" in lines["away"]
    checkpoint = json.loads(out.read_text(encoding="utf-8"))
    assert {mid: head["samples"] for mid, head in checkpoint["heads"].items()} == {"m": 24}
    assert "group" not in out.read_text(encoding="utf-8")
    # The errors, with nothing written.
    out.unlink()
    assert cli_main([*command, "--group-holdout", "--holdout", "0"]) == 2
    assert "leaves none" in capsys.readouterr().err
    assert not out.exists()
    assert cli_main(command) == 0
    assert "groups" not in capsys.readouterr().out
