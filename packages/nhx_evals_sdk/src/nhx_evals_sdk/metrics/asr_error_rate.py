# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""ASR error-rate (WER/CER) metric runtime implementation."""

from collections.abc import Sequence
from functools import cache
from typing import Any

from nhx_evals_sdk.metrics.protocol import MetricInput, MetricOutput, MetricOutputSpec, MetricResult
from nhx_evals_sdk.metrics.template_rendering import render_reference_and_candidate, template_metric_repr
from nhx_evals_sdk.values.metrics import ASRErrorRate

__all__ = ["ASRErrorRateMetric"]


@cache
def _whisper_english_normalizer() -> Any:
    """Return the Whisper English text normalizer, or fail if its package is missing.

    There is deliberately no fallback to a simpler normalizer: a different normalizer changes the
    score (accents, spelled-out numbers, and contractions all move it), so a silent fallback makes
    scores from two environments incomparable.
    """
    try:
        from whisper_normalizer.english import EnglishTextNormalizer
    except ImportError as exc:
        raise ImportError(
            "ASRErrorRateMetric(normalizer='whisper-english') needs the 'whisper-normalizer' package. "
            "Install it with `uv pip install whisper-normalizer`, or set normalizer='none' to score the "
            "transcripts as given."
        ) from exc
    return EnglishTextNormalizer()


def _edit_distance(reference: Sequence[str], hypothesis: Sequence[str]) -> int:
    """Return the Levenshtein distance (substitutions + deletions + insertions) between two sequences."""
    start = 0
    while start < min(len(reference), len(hypothesis)) and reference[start] == hypothesis[start]:
        start += 1
    end_ref, end_hyp = len(reference), len(hypothesis)
    while end_ref > start and end_hyp > start and reference[end_ref - 1] == hypothesis[end_hyp - 1]:
        end_ref -= 1
        end_hyp -= 1
    ref, hyp = reference[start:end_ref], hypothesis[start:end_hyp]
    if not ref or not hyp:
        return max(len(ref), len(hyp))

    previous = list(range(len(hyp) + 1))
    for i, ref_token in enumerate(ref, start=1):
        current = [i]
        for j, hyp_token in enumerate(hyp, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ref_token != hyp_token)))
        previous = current
    return previous[-1]


class ASRErrorRateMetric(ASRErrorRate):
    """Word or character error rate for speech-recognition transcripts.

    A row reports ``errors`` (substitutions + deletions + insertions) and ``units`` (reference words,
    or reference characters when ``unit="char"``). The corpus score, named ``wer`` or ``cer``, is
    ``100 * sum(errors) / sum(units)``: long utterances weigh more, which a mean of per-row rates
    would not do. A row whose reference is empty after normalization has no units, so it scores zero errors and
    zero units and does not count (a hypothesis for an empty reference is not penalized). The character unit counts spaces, like ``jiwer.cer``.
    """

    def _score_name(self) -> str:
        return "wer" if self.unit == "word" else "cer"

    def output_spec(self) -> list[MetricOutputSpec]:
        """Return row-level outputs emitted by this metric."""
        return [MetricOutputSpec.continuous_score("errors"), MetricOutputSpec.continuous_score("units")]

    def corpus_output_spec(self) -> list[MetricOutputSpec]:
        """Return corpus-level outputs emitted by this metric."""
        return [MetricOutputSpec.continuous_score(self._score_name())]

    def _tokens(self, text: str) -> list[str]:
        """Normalize ``text`` and split it into words, or into characters (single spaces kept) for CER."""
        if self.normalizer == "whisper-english":
            text = _whisper_english_normalizer()(text)
        words = text.split()
        return words if self.unit == "word" else list(" ".join(words))

    def _counts(self, input: MetricInput) -> tuple[int, int]:
        reference, hypothesis = render_reference_and_candidate(
            metric_repr=template_metric_repr(self),
            metric_name=self.__class__.__name__,
            reference_template=self.reference,
            candidate_template=self.candidate,
            item=input.row.data,
            sample=input.candidate,
        )
        reference_tokens = self._tokens(reference)
        if not reference_tokens:
            return 0, 0
        return _edit_distance(reference_tokens, self._tokens(hypothesis)), len(reference_tokens)

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        """Compute the edit errors and reference units for one row."""
        errors, units = self._counts(input)
        return MetricResult(
            outputs=[MetricOutput(name="errors", value=float(errors)), MetricOutput(name="units", value=float(units))]
        )

    async def compute_corpus_scores(self, inputs: list[MetricInput]) -> MetricResult | None:
        """Compute ``100 * sum(errors) / sum(units)`` over all rows."""
        counts = [self._counts(input) for input in inputs]
        total_units = sum(units for _, units in counts)
        value = 100.0 * sum(errors for errors, _ in counts) / total_units if total_units else float("nan")
        return MetricResult(outputs=[MetricOutput(name=self._score_name(), value=value)])
