# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ASR improvement loop's pure steps: scoring by condition, weak-condition choice, overlap gate, decision."""

from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/asr_improvement_loop"


def _load(name: str, path: Path) -> ModuleType:
    # No bytecode: a `__pycache__` beside the example would be uploaded with it.
    writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = writes_bytecode
    return module


steps = _load("asr_loop_steps", EXAMPLE / "loop_steps.py")


def _row(condition: str, errors: float, units: float, text: str = "reference words here") -> dict[str, Any]:
    """A row as it appears in row-scores.jsonl: the dataset item plus the metric's outputs."""
    return {
        "item": {"condition": condition, "text": text},
        "metrics": {
            "asr": [{"name": "errors", "value": errors}, {"name": "units", "value": units}],
        },
    }


def test_score_rows_is_micro_averaged_per_condition_and_overall():
    rows = [_row("noisy", 5, 10), _row("noisy", 1, 90), _row("clean", 0, 100)]

    scores = steps.score_rows(rows)

    assert scores.by_condition["noisy"].rate == pytest.approx(6.0)  # 100 * 6 / 100, not mean(50, 1.1)
    assert scores.by_condition["clean"].rate == 0.0
    assert scores.total.rate == pytest.approx(3.0)
    assert scores.total.rows == 3


def test_score_rows_reads_pydantic_style_rows():
    class Output:
        def __init__(self, name: str, value: float) -> None:
            self.name, self.value = name, value

    class Row:
        item = {"condition": "noisy"}
        metrics = {"asr": [Output("errors", 2.0), Output("units", 8.0)]}

    scores = steps.score_rows([Row()])

    assert scores.by_condition["noisy"].rate == pytest.approx(25.0)


def test_score_rows_without_the_metric_outputs_fails_loudly():
    row = {"item": {"condition": "noisy"}, "metrics": {"other": [{"name": "score", "value": 1.0}]}}

    with pytest.raises(ValueError, match="errors.*units"):
        steps.score_rows([row])


def test_score_rows_puts_rows_without_a_condition_under_unknown():
    row = _row("x", 1, 10)
    del row["item"]["condition"]

    assert "unknown" in steps.score_rows([row]).by_condition


def test_rate_is_nan_without_units():
    assert math.isnan(steps.score_rows([_row("empty", 0, 0)]).total.rate)


def test_weakest_conditions_orders_by_rate_and_skips_thin_conditions():
    scores = steps.score_rows(
        [_row("a", 30, 100), _row("b", 10, 100), _row("c", 50, 100), _row("tiny", 9, 10), _row("ok", 1, 100)]
    )

    assert steps.weakest_conditions(scores, 2, min_units=50) == ["c", "a"]


def test_weakest_conditions_breaks_ties_by_name():
    scores = steps.score_rows([_row("b", 10, 100), _row("a", 10, 100)])

    assert steps.weakest_conditions(scores, 2, min_units=1) == ["a", "b"]


@pytest.mark.parametrize(
    ("candidate", "dropped"),
    [
        ("the quick brown fox jumps over the lazy dog", True),  # the whole test sentence
        ("said the quick brown fox jumps over", True),  # a 5-word window of it
        ("A quick brown fox! Leaps over the fence.", False),  # no 5-word window in common
        ("THE QUICK BROWN FOX JUMPS", True),  # case and punctuation do not hide overlap
        ("something entirely different about rivers", False),
    ],
)
def test_overlap_gate_drops_candidates_that_share_a_word_window_with_the_test_set(candidate: str, dropped: bool):
    result = steps.overlap_gate([candidate], ["The quick brown fox jumps over the lazy dog."], n=5)

    assert (result.kept == []) is dropped
    assert (len(result.dropped) == 1) is dropped


def test_overlap_gate_keeps_order_and_reports_why():
    protected = ["one two three four five six"]
    result = steps.overlap_gate(["alpha beta", "two three four five six seven", "gamma delta epsilon"], protected, n=5)

    assert result.kept == [0, 2]
    assert [index for index, _ in result.dropped] == [1]
    assert "5-word" in result.dropped[0][1]


def test_overlap_gate_drops_short_candidates_found_inside_a_test_sentence():
    result = steps.overlap_gate(["fox jumps", "fox sleeps"], ["the quick brown fox jumps over"], n=5)

    assert result.kept == [1]


def test_overlap_gate_with_no_protected_texts_keeps_everything():
    assert steps.overlap_gate(["a b c d e f"], [], n=5).kept == [0]


def test_overlap_gate_rejects_an_invalid_window():
    with pytest.raises(ValueError, match="n"):
        steps.overlap_gate(["a"], ["a"], n=0)


def _scores(**conditions: tuple[float, float]):
    return steps.score_rows([_row(name, e, u) for name, (e, u) in conditions.items()])


def test_decide_keeps_a_clear_improvement():
    decision = steps.decide(_scores(a=(10, 100), b=(20, 100)), _scores(a=(8, 100), b=(18, 100)), min_units=50)

    assert decision.keep
    assert decision.overall_delta == pytest.approx(-2.0)
    assert decision.regressions == []


def test_decide_rejects_when_the_improvement_is_too_small():
    decision = steps.decide(_scores(a=(10, 100)), _scores(a=(9.95, 100)), min_improvement=0.1, min_units=50)

    assert not decision.keep
    assert "improve" in decision.reason


def test_decide_rejects_a_better_overall_score_that_hurts_one_condition():
    champion = _scores(a=(10, 100), b=(100, 1000))
    challenger = _scores(a=(20, 100), b=(50, 1000))  # overall 10.0 -> 6.4, but condition a lost 10 points

    decision = steps.decide(champion, challenger, max_condition_regression=1.0, min_units=50)

    assert not decision.keep
    assert decision.regressions == ["a"]
    assert decision.overall_delta < 0


def test_decide_ignores_regressions_in_thin_conditions():
    champion = _scores(a=(1, 10), b=(100, 1000))
    challenger = _scores(a=(9, 10), b=(50, 1000))

    assert steps.decide(champion, challenger, min_units=100).keep


def test_decide_rejects_when_a_score_cannot_be_compared():
    decision = steps.decide(_scores(a=(0, 0)), _scores(a=(0, 0)))

    assert not decision.keep
    assert "units" in decision.reason


def _scored(errors: list[float], units: float = 12.0, *, keys: list[int] | None = None):
    rows = [
        {**_row("c", e, units), **({"row_index": keys[i]} if keys else {})} for i, e in enumerate(errors)
    ]  # fmt: skip
    return steps.score_rows(rows)


def test_the_bootstrap_interval_of_an_unchanged_model_is_exactly_zero():
    scores = _scored([1.0, 2.0, 0.0, 3.0] * 25)

    assert steps.paired_bootstrap_interval(scores, scores) == (0.0, 0.0)


def test_a_large_consistent_improvement_has_an_interval_below_zero():
    champion = _scored([4.0] * 100)
    challenger = _scored([2.0] * 100)

    low, high = steps.paired_bootstrap_interval(champion, challenger)

    assert high < 0 and low <= high  # about -16.7 points: identical rows give a degenerate interval


def test_a_small_change_among_noisy_rows_has_an_interval_that_includes_zero():
    base = [0.0, 4.0, 1.0, 6.0, 2.0, 0.0, 5.0, 1.0] * 12
    better = [e - (1.0 if i == 3 else 0.0) for i, e in enumerate(base)]  # one row, one word, out of 96 rows

    low, high = steps.paired_bootstrap_interval(_scored(base), _scored(better))

    assert low < 0 <= high


def test_the_interval_is_repeatable_and_does_not_depend_on_the_order_rows_come_back_in():
    old = _scored([3.0, 1.0, 4.0, 1.0, 5.0, 9.0], keys=[0, 1, 2, 3, 4, 5])
    new = _scored([2.0, 1.0, 3.0, 1.0, 4.0, 9.0], keys=[0, 1, 2, 3, 4, 5])
    shuffled = steps.score_rows(
        [{**_row("c", e, 12.0), "row_index": k} for k, e in reversed(list(enumerate([2.0, 1.0, 3.0, 1.0, 4.0, 9.0])))]
    )

    first = steps.paired_bootstrap_interval(old, new, seed=7)

    assert first == steps.paired_bootstrap_interval(old, new, seed=7)
    assert first == steps.paired_bootstrap_interval(old, shuffled, seed=7)


def test_the_bootstrap_refuses_scores_of_different_rows_or_a_bad_confidence():
    with pytest.raises(ValueError, match="same rows"):
        steps.paired_bootstrap_interval(_scored([1.0, 2.0]), _scored([1.0]))
    with pytest.raises(ValueError, match="same rows"):
        steps.paired_bootstrap_interval(steps.Scores(), steps.Scores())
    with pytest.raises(ValueError, match="confidence"):
        steps.paired_bootstrap_interval(_scored([1.0]), _scored([1.0]), confidence=1.5)


def _noise_case():
    """A 0.2-point gain from a couple of rows out of many noisy ones: kept by the plain threshold, not significant."""
    base = [0.0, 6.0, 1.0, 9.0, 2.0, 0.0, 7.0, 1.0] * 15
    better = list(base)
    better[1] -= 2.0
    better[9] -= 2.0
    return _scored(base, units=30.0), _scored(better, units=30.0)


def test_the_plain_threshold_keeps_a_noise_sized_gain_and_the_bootstrap_guard_rejects_it():
    champion, challenger = _noise_case()

    plain = steps.decide(champion, challenger, min_improvement=0.1, min_units=50)
    guarded = steps.decide(champion, challenger, min_improvement=0.1, min_units=50, confidence=0.95)

    assert plain.keep and plain.interval is None  # the default behaviour is unchanged
    assert not guarded.keep
    assert "not significant" in guarded.reason and "includes zero" in guarded.reason
    assert guarded.interval is not None and guarded.interval[1] >= 0


def test_the_bootstrap_guard_keeps_a_large_improvement_and_reports_the_interval():
    champion, challenger = _scored([6.0] * 120, units=30.0), _scored([3.0] * 120, units=30.0)

    decision = steps.decide(champion, challenger, min_units=50, confidence=0.95)

    assert decision.keep and decision.interval is not None and decision.interval[1] < 0
    assert "95% interval" in decision.reason
