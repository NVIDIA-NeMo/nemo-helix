# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pass/fail logic of the uplift and stop-rate checks; needs no GPU."""

import httpx
import pytest

from e2e.customizer import customizer_eval as ceval

ROW = {"messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]}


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
