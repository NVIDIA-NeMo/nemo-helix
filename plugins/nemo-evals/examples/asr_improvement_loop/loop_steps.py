# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The pure steps of the ASR improvement loop.

Nothing here calls the platform. The functions take row scores (as ``job.get_result().row_scores`` returns them, or
as read from ``row-scores.jsonl``) and text, so each step is testable on its own.

Row scores come from ``ASRErrorRateMetric``: every row has an ``errors`` and a ``units`` output, and the dataset
item carries the condition the row belongs to (for example ``"noisy"`` or ``"accented"``). A score for a set of rows
is ``100 * sum(errors) / sum(units)``, so long utterances weigh more than short ones.
"""

from __future__ import annotations

import math
import random
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

UNKNOWN_CONDITION = "unknown"


@dataclass(frozen=True)
class Counts:
    """Errors and reference units summed over some rows."""

    errors: float = 0.0
    units: float = 0.0
    rows: int = 0

    @property
    def rate(self) -> float:
        """The error rate in percent, or NaN when there are no units to divide by."""
        return 100.0 * self.errors / self.units if self.units else math.nan

    def plus(self, errors: float, units: float) -> Counts:
        return Counts(self.errors + errors, self.units + units, self.rows + 1)


@dataclass(frozen=True)
class Scores:
    """Counts for a set of rows, in total and by condition."""

    total: Counts = field(default_factory=Counts)
    by_condition: dict[str, Counts] = field(default_factory=dict)
    # One (row key, errors, units) per scored row, so two models' scores can be compared row by row.
    rows: tuple[tuple[Any, float, float], ...] = ()


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def _row_counts(row: Any) -> tuple[float, float]:
    """The ``errors`` and ``units`` outputs of a row, from the first metric that has both."""
    for outputs in (_get(row, "metrics") or {}).values():
        values = {_get(output, "name"): _get(output, "value") for output in outputs}
        if "errors" in values and "units" in values:
            return float(values["errors"]), float(values["units"])
    raise ValueError("a row has no 'errors' and 'units' outputs; score the rows with ASRErrorRateMetric")


def score_rows(rows: Iterable[Any], *, condition_key: str = "condition") -> Scores:
    """Sum the rows' errors and units in total and by the ``condition_key`` field of each row's dataset item."""
    total = Counts()
    by_condition: dict[str, Counts] = defaultdict(Counts)
    per_row: list[tuple[Any, float, float]] = []
    for position, row in enumerate(rows):
        errors, units = _row_counts(row)
        key = _get(row, "row_index")
        per_row.append((position if key is None else key, errors, units))
        condition = str(_get(_get(row, "item") or {}, condition_key, UNKNOWN_CONDITION))
        total = total.plus(errors, units)
        by_condition[condition] = by_condition[condition].plus(errors, units)
    return Scores(total=total, by_condition=dict(by_condition), rows=tuple(per_row))


def reference_texts(rows: Iterable[Any], *, text_key: str = "text") -> list[str]:
    """The reference transcripts of the evaluated rows, which the overlap gate protects."""
    texts = (_get(_get(row, "item") or {}, text_key) for row in rows)
    return [text for text in texts if isinstance(text, str)]


def weakest_conditions(scores: Scores, k: int, *, min_units: float = 100) -> list[str]:
    """The ``k`` conditions with the highest error rate, ignoring those with fewer than ``min_units`` units."""
    eligible = [
        (name, counts.rate)
        for name, counts in scores.by_condition.items()
        if counts.units >= min_units and not math.isnan(counts.rate)
    ]
    eligible.sort(key=lambda item: (-item[1], item[0]))
    return [name for name, _ in eligible[:k]]


_NOT_WORD = re.compile(r"[^a-z0-9' ]+")


def _words(text: str) -> list[str]:
    return _NOT_WORD.sub(" ", text.lower()).split()


@dataclass(frozen=True)
class GateResult:
    """Indices of the candidates the overlap gate kept, and the dropped ones with the reason."""

    kept: list[int]
    dropped: list[tuple[int, str]]


def overlap_gate(candidates: Sequence[str], protected: Sequence[str], *, n: int = 5) -> GateResult:
    """Drop generated texts that share a run of ``n`` words with a protected (test) text.

    Case and punctuation are ignored. A candidate shorter than ``n`` words is dropped when it appears whole inside
    a protected text. The check is deliberately simple and independent of the scoring normalizer: it exists so the
    loop cannot train on its own test set, not to measure similarity.
    """
    if n < 1:
        raise ValueError("the overlap window n must be at least 1")
    protected_words = [_words(text) for text in protected]
    windows = {tuple(words[i : i + n]) for words in protected_words for i in range(len(words) - n + 1)}
    padded = [f" {' '.join(words)} " for words in protected_words]
    kept: list[int] = []
    dropped: list[tuple[int, str]] = []
    for index, text in enumerate(candidates):
        words = _words(text)
        if not words:
            dropped.append((index, "empty after normalization"))
        elif len(words) < n and any(f" {' '.join(words)} " in sentence for sentence in padded):
            dropped.append((index, "appears inside a test sentence"))
        elif len(words) >= n and any(tuple(words[i : i + n]) in windows for i in range(len(words) - n + 1)):
            dropped.append((index, f"shares a {n}-word window with the test set"))
        else:
            kept.append(index)
    return GateResult(kept=kept, dropped=dropped)


def paired_bootstrap_interval(
    champion: Scores, challenger: Scores, *, confidence: float = 0.95, resamples: int = 2000, seed: int = 0
) -> tuple[float, float]:
    """An interval for the change in the overall error rate (challenger minus champion), in points.

    The evaluation rows are resampled with replacement, the same rows for both models, and the set score
    ``100 * sum(errors) / sum(units)`` is recomputed each time. A set of a few hundred clips gives an interval that is
    often wider than the change a fine-tune makes, which is the point: a fixed threshold on the plain difference can
    keep or reject a model because of the particular clips that were scored.
    """
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    before = {key: (e, u) for key, e, u in champion.rows}
    after = {key: (e, u) for key, e, u in challenger.rows}
    if not before or before.keys() != after.keys():
        raise ValueError("a paired bootstrap needs the same rows scored for both models")
    keys = sorted(before, key=str)
    old_e, old_u = [before[k][0] for k in keys], [before[k][1] for k in keys]
    new_e, new_u = [after[k][0] for k in keys], [after[k][1] for k in keys]
    rng = random.Random(seed)
    n = len(keys)
    changes = []
    for _ in range(resamples):
        picked = [rng.randrange(n) for _ in range(n)]
        old_units, new_units = sum(old_u[i] for i in picked), sum(new_u[i] for i in picked)
        if old_units and new_units:
            changes.append(
                100.0 * sum(new_e[i] for i in picked) / new_units - 100.0 * sum(old_e[i] for i in picked) / old_units
            )
    if not changes:
        raise ValueError("no resample had reference units to score")
    changes.sort()
    tail = (1 - confidence) / 2
    return changes[int(tail * len(changes))], changes[min(len(changes) - 1, int((1 - tail) * len(changes)))]


@dataclass(frozen=True)
class Decision:
    """Whether to replace the champion with the challenger, and why."""

    keep: bool
    reason: str
    overall_delta: float
    regressions: list[str] = field(default_factory=list)
    interval: tuple[float, float] | None = None


def decide(
    champion: Scores,
    challenger: Scores,
    *,
    min_improvement: float = 0.1,
    max_condition_regression: float = 1.0,
    min_units: float = 100,
    confidence: float | None = None,
) -> Decision:
    """Keep the challenger only if it improves the overall rate without hurting any well-supported condition.

    ``min_improvement`` is in error-rate points. A condition with at least ``min_units`` units in both score sets
    that gets worse by more than ``max_condition_regression`` points rejects the challenger, even when the overall
    rate is better: an average can hide a model that got worse where it mattered.

    With ``confidence`` set (for example 0.95) the challenger is also kept only if the paired bootstrap interval of the
    change excludes zero (see ``paired_bootstrap_interval``). It is off by default.
    """
    before, after = champion.total.rate, challenger.total.rate
    if math.isnan(before) or math.isnan(after):
        return Decision(False, "cannot compare: a score set has no reference units", math.nan)
    delta = after - before
    regressions = sorted(
        name
        for name, old in champion.by_condition.items()
        if (new := challenger.by_condition.get(name)) is not None
        and min(old.units, new.units) >= min_units
        and new.rate - old.rate > max_condition_regression
    )
    if regressions:
        return Decision(
            False,
            f"worse than the champion by more than {max_condition_regression} points on: {', '.join(regressions)}",
            delta,
            regressions,
        )
    if -delta < min_improvement:
        return Decision(False, f"overall rate did not improve by at least {min_improvement} points", delta)
    if confidence is None:
        return Decision(True, f"overall rate improved by {-delta:.2f} points", delta)
    low, high = paired_bootstrap_interval(champion, challenger, confidence=confidence)
    if high >= 0:
        return Decision(
            False,
            f"the improvement of {-delta:.2f} points is not significant: the {confidence:.0%} interval of the change "
            f"is [{low:.2f}, {high:.2f}] points and includes zero",
            delta,
            interval=(low, high),
        )
    return Decision(
        True,
        f"overall rate improved by {-delta:.2f} points ({confidence:.0%} interval of the change [{low:.2f}, {high:.2f}])",
        delta,
        interval=(low, high),
    )
