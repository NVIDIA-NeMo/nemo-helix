# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import math
import sys

import pytest
from metrics.helpers import compute_corpus_scores, compute_scores, output_names
from nhx_evals_sdk.execution.evaluator import Evaluator
from nhx_evals_sdk.metrics import asr_error_rate
from nhx_evals_sdk.metrics.asr_error_rate import ASRErrorRateMetric, _edit_distance
from nhx_evals_sdk.metrics.types import MetricsUnion
from pydantic import TypeAdapter


def _row(result):
    return {output.name: output.value for output in result.outputs}


class TestEditDistance:
    @pytest.mark.parametrize(
        ("reference", "hypothesis", "expected"),
        [
            ("", "", 0),
            ("abc", "", 3),
            ("", "abc", 3),
            ("abc", "abc", 0),
            ("abc", "abd", 1),
            ("abc", "abcd", 1),
            ("kitten", "sitting", 3),
            ("a b c d".split(), "a x c".split(), 2),
        ],
    )
    def test_levenshtein(self, reference, hypothesis, expected):
        assert _edit_distance(reference, hypothesis) == expected
        assert _edit_distance(hypothesis, reference) == expected


class TestASRErrorRateMetricWithoutNormalizer:
    @pytest.mark.asyncio
    async def test_wer_row_counts_substitutions_deletions_insertions(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", normalizer="none")
        result = await compute_scores(metric, {"text": "a b c d"}, {"output_text": "a x c"})
        assert _row(result) == {"errors": 2.0, "units": 4.0}

    @pytest.mark.asyncio
    async def test_cer_counts_characters_including_spaces(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", unit="char", normalizer="none")
        result = await compute_scores(metric, {"text": "a b c d"}, {"output_text": "a x c"})
        assert _row(result) == {"errors": 3.0, "units": 7.0}

    @pytest.mark.asyncio
    async def test_no_normalization_is_case_and_punctuation_sensitive(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", normalizer="none")
        result = await compute_scores(metric, {"text": "Hello, World"}, {"output_text": "hello world"})
        assert _row(result) == {"errors": 2.0, "units": 2.0}

    @pytest.mark.asyncio
    async def test_corpus_score_is_micro_averaged_not_a_mean_of_rows(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", candidate="{{item.hyp}}", normalizer="none")
        items = [
            {"text": "a b", "hyp": "a c"},  # 1 error in 2 words: 50% on its own
            {"text": "a b c d e f g h", "hyp": "a b c d e f g h"},  # 0 errors in 8 words
        ]
        result = await compute_corpus_scores(metric, items)
        assert result is not None
        assert _row(result) == {"wer": pytest.approx(10.0)}  # 100 * 1 / 10, not the 25.0 mean of 50 and 0

    @pytest.mark.asyncio
    async def test_corpus_score_name_follows_unit(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", unit="char", normalizer="none")
        result = await compute_corpus_scores(metric, [{"text": "abcd"}], [{"output_text": "abce"}])
        assert result is not None
        assert _row(result) == {"cer": pytest.approx(25.0)}

    @pytest.mark.asyncio
    async def test_rows_with_an_empty_reference_are_left_out(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", candidate="{{item.hyp}}", normalizer="none")
        row = await compute_scores(metric, {"text": "", "hyp": "noise"})
        assert _row(row) == {"errors": 0.0, "units": 0.0}
        corpus = await compute_corpus_scores(metric, [{"text": "", "hyp": "noise"}, {"text": "a b", "hyp": "a b"}])
        assert corpus is not None
        assert _row(corpus) == {"wer": 0.0}

    @pytest.mark.asyncio
    async def test_corpus_score_is_nan_without_any_reference_units(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", candidate="{{item.hyp}}", normalizer="none")
        corpus = await compute_corpus_scores(metric, [{"text": "", "hyp": "x"}])
        assert corpus is not None
        assert math.isnan(corpus.outputs[0].value)

    @pytest.mark.asyncio
    async def test_missing_hypothesis_counts_every_reference_word_as_deleted(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", normalizer="none")
        result = await compute_scores(metric, {"text": "a b c"}, {"output_text": ""})
        assert _row(result) == {"errors": 3.0, "units": 3.0}

    @pytest.mark.asyncio
    async def test_raises_clear_error_for_missing_output_text(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", normalizer="none")
        with pytest.raises(ValueError, match="ASRErrorRateMetric has missing `candidate` field"):
            await compute_scores(metric, {"text": "a"}, {})

    def test_score_names(self):
        assert output_names(ASRErrorRateMetric(reference="{{item.text}}")) == ["errors", "units"]
        assert ASRErrorRateMetric(reference="{{item.text}}").corpus_output_spec()[0].name == "wer"
        assert ASRErrorRateMetric(reference="{{item.text}}", unit="char").corpus_output_spec()[0].name == "cer"

    def test_round_trips_through_metrics_union(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", candidate="{{item.hyp}}", unit="char", normalizer="none")
        restored = TypeAdapter(MetricsUnion).validate_python(metric.model_dump(mode="json"))
        assert isinstance(restored, ASRErrorRateMetric)
        assert restored == metric

    def test_input_schema_lists_template_fields(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", candidate="{{item.hyp}}")
        assert set(metric.input_schema().schema_["required"]) == {"text", "hyp"}

    def test_run_sync_reports_row_counts_and_corpus_wer(self):
        metric = ASRErrorRateMetric(reference="{{item.text}}", candidate="{{item.hyp}}", normalizer="none")
        result = Evaluator().run_sync(
            metrics=[metric],
            dataset=[{"text": "a b", "hyp": "a c"}, {"text": "a b c d e f g h", "hyp": "a b c d e f g h"}],
        )
        corpus = next(score for score in result.aggregate_scores.scores if score.name == "asr-error-rate.wer")
        assert corpus.mean == pytest.approx(10.0)


class TestWhisperEnglishNormalizer:
    """The default normalizer needs ``whisper-normalizer``; it never falls back to a different one."""

    @pytest.mark.asyncio
    async def test_missing_package_fails_loudly_instead_of_falling_back(self, monkeypatch):
        asr_error_rate._whisper_english_normalizer.cache_clear()
        monkeypatch.setitem(sys.modules, "whisper_normalizer", None)
        monkeypatch.setitem(sys.modules, "whisper_normalizer.english", None)
        metric = ASRErrorRateMetric(reference="{{item.text}}")
        assert metric.normalizer == "whisper-english"
        with pytest.raises(ImportError, match="uv pip install whisper-normalizer"):
            await compute_scores(metric, {"text": "a b"}, {"output_text": "a b"})
        asr_error_rate._whisper_english_normalizer.cache_clear()

    @pytest.mark.asyncio
    async def test_normalizes_case_punctuation_accents_numbers_and_spelling(self):
        pytest.importorskip("whisper_normalizer")
        metric = ASRErrorRateMetric(reference="{{item.text}}", candidate="{{item.hyp}}")
        for text, hyp in [
            ("Hello, World!", "hello world"),
            ("café au lait", "cafe au lait"),
            ("I have twenty three apples", "I have 23 apples"),
            ("Mr. Smith paid five dollars", "mister smith paid $5"),
            ("colour of the favourite", "color of the favorite"),
        ]:
            result = await compute_scores(metric, {"text": text, "hyp": hyp})
            assert _row(result)["errors"] == 0.0, (text, hyp)

    @pytest.mark.asyncio
    async def test_word_and_char_counts_after_normalization(self):
        pytest.importorskip("whisper_normalizer")
        item = {"text": "The cat sat on the mat", "hyp": "the cat sat on mat"}
        wer = ASRErrorRateMetric(reference="{{item.text}}", candidate="{{item.hyp}}", unit="word")
        cer = ASRErrorRateMetric(reference="{{item.text}}", candidate="{{item.hyp}}", unit="char")
        assert _row(await compute_scores(wer, item)) == {"errors": 1.0, "units": 6.0}
        assert _row(await compute_scores(cer, item)) == {"errors": 4.0, "units": 22.0}
