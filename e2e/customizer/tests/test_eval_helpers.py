# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pass/fail logic of the uplift and stop-rate checks; needs no GPU."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from e2e.customizer import customizer_eval as ceval
from e2e.customizer import customizer_jobs as jobs

ROW = {"messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]}


@pytest.mark.parametrize(
    ("check", "response", "answer", "passes"),
    [
        (check, response, answer, passes)
        for check, response in (
            (jobs.assert_chat_completion, lambda text: {"choices": [{"message": {"content": text}}]}),
            (jobs.assert_text_completion, lambda text: {"choices": [{"text": text}]}),
        )
        for answer, passes in (
            ("2 + 2 = 4.", True),
            (" 4", True),
            ("Four", True),
            (" \u2687 \u2687 \u2687", False),  # what an untrained Base model answers through the chat template
            ("14", False),
            ("", False),
        )
    ],
)
def test_smoke_answer_must_contain_4(check, response, answer: str, passes: bool) -> None:
    gateway = MagicMock()
    gateway.provider_post.return_value.data.return_value = response(answer)
    with (
        patch.object(jobs, "provider_chat", return_value=response(answer)),
        patch.object(jobs.InferenceGatewayClient, "from_client", return_value=gateway),
    ):
        if passes:
            check(MagicMock(), "ws", "deployment", "model")
        else:
            with pytest.raises(AssertionError, match="does not contain 4"):
                check(MagicMock(), "ws", "deployment", "model")


@pytest.mark.parametrize(("metric", "expected"), [("number_check", 0.5), ("f1", 1.0)])
def test_number_check_counts_an_answer_with_no_number_as_wrong(metric: str, expected: float) -> None:
    """One right answer and one with no number: NumberCheckMetric scores the second NaN, which the mean skips."""
    score = SimpleNamespace(mean=1.0, sum=1.0, count=1, nan_count=1)
    evaluator = MagicMock()
    evaluator.return_value.run_sync.return_value.aggregate_scores.scores = [score]
    with patch("nhx_evals_sdk.Evaluator", evaluator):
        assert ceval.score_rows([ROW, ROW], "http://platform", "ws", "model", metric=metric) == expected


@pytest.mark.parametrize(
    ("base", "tuned", "passes"),
    [(0.33, 0.73, True), (0.33, 0.63, True), (0.33, 0.60, False), (0.33, 0.33, False), (0.33, 0.20, False)],
)
def test_uplift_must_reach_the_minimum_margin(base: float, tuned: float, passes: bool) -> None:
    result = ceval.UpliftResult(metric="f1", base_score=base, tuned_score=tuned)
    if passes:
        result.assert_ok(0.3)
    else:
        with pytest.raises(AssertionError):
            result.assert_ok(0.3)


def test_zero_margin_still_requires_tuned_above_base() -> None:
    with pytest.raises(AssertionError):
        ceval.UpliftResult(metric="f1", base_score=0.5, tuned_score=0.5).assert_ok(0.0)


def test_stop_rate_counts_completions_that_end_on_a_stop_token(monkeypatch: pytest.MonkeyPatch) -> None:
    reasons = iter(["stop", "length", "stop", "stop"])

    def post(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"finish_reason": next(reasons)}]}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(ceval.httpx, "post", post)
    rate = ceval.stop_rate([ROW] * 4, "http://x", "ws", "ws/model", parallelism=1)
    assert rate == 0.75
    with pytest.raises(AssertionError, match="75.0%"):
        ceval.assert_stops(rate)


class _FakeTokenizer:
    def apply_chat_template(self, messages: list[dict], **kwargs: object) -> list[int]:
        return [0] * len(messages[-1]["content"])  # one token per answer character


@pytest.mark.parametrize(
    ("log_line", "passes"),
    [
        # Rows of 100 and 300 tokens: average 200, longest 300.
        ("Sequence packing enabled: pack_size=1024, avg_seq=200, max_seq=300, packing_factor=5.12", True),
        # Every sample counted as 2 tokens, as when the token count read the BatchEncoding's keys.
        ("Sequence packing enabled: pack_size=300, avg_seq=2, max_seq=2, packing_factor=150.0", False),
        # The pack is shorter than the longest sample, which would be truncated.
        ("Sequence packing enabled: pack_size=256, avg_seq=200, max_seq=300, packing_factor=1.28", False),
        # The data could not be measured.
        ("Sequence packing enabled with fallback pack_size=1024, packing_factor=8.0", False),
    ],
)
def test_pack_size_must_come_from_the_real_token_lengths(
    monkeypatch: pytest.MonkeyPatch, log_line: str, passes: bool
) -> None:
    logs = MagicMock()
    logs.list_job_logs.return_value.items.return_value = [SimpleNamespace(message=log_line)]
    monkeypatch.setattr(jobs.JobsClient, "from_client", lambda client: logs)
    monkeypatch.setattr(jobs, "load_tokenizer", lambda path: _FakeTokenizer())
    rows = [
        {"messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a" * n}]} for n in (100, 300)
    ]

    def check() -> None:
        jobs.assert_pack_size_matches_dataset(MagicMock(), "ws", "job", rows, Path("model"), max_seq_length=1024)

    if passes:
        check()
    else:
        with pytest.raises((AssertionError, pytest.fail.Exception)):
            check()
