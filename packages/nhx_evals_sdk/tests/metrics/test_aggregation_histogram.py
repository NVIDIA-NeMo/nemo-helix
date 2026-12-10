# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nhx_evals_sdk.metrics.aggregation import aggregate_metrics
from nhx_evals_sdk.metrics.protocol import MetricOutput, MetricOutputSpec, MetricResult
from nhx_evals_sdk.values.results import AggregateRangeScore


@pytest.mark.parametrize(
    ("values", "num_bins", "top_count"),
    [
        ([0.1, 0.3], 10, 1),
        ([0.2, 0.5, 0.9], 10, 1),
        ([0.1, 0.2, 0.3, 0.3], 10, 2),
        ([0, 1, 9, 10], 10, 2),  # 9 is exactly the lower edge of the last bin.
        ([0.5], 1, 1),
        ([0.5, 0.5], 1, 2),
        ([0.5, float("inf")], 1, 2),
        ([float("-inf"), 0.5], 1, 2),
        ([float("-inf"), 0.5, float("inf")], 1, 3),
    ],
)
def test_range_histogram_counts_every_score(values: list[float], num_bins: int, top_count: int) -> None:
    aggregate = aggregate_metrics(
        [MetricResult(outputs=[MetricOutput(name="score", value=value)]) for value in values],
        [MetricOutputSpec.continuous_score("score")],
    )
    (score,) = aggregate.scores
    assert isinstance(score, AggregateRangeScore)
    assert score.histogram is not None
    bins = score.histogram.bins
    assert len(bins) == num_bins
    assert sum(bin_.count for bin_ in bins) == score.count == len(values)
    assert bins[0].lower_bound == min(values)
    assert bins[-1].upper_bound == max(values)
    assert bins[-1].count == top_count
