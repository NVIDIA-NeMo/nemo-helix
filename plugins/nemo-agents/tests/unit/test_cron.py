# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from nemo_agents_plugin.cron import CronSchedule

_MONDAY = datetime(2026, 12, 28, 10, 30, 15, tzinfo=UTC)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("* * * * *", datetime(2026, 12, 28, 10, 31, tzinfo=UTC)),
        ("30 10 * * *", datetime(2026, 12, 29, 10, 30, tzinfo=UTC)),
        ("*/15 * * * *", datetime(2026, 12, 28, 10, 45, tzinfo=UTC)),
        ("5/20 * * * *", datetime(2026, 12, 28, 10, 45, tzinfo=UTC)),
        ("0 9 * * mon-fri", datetime(2026, 12, 29, 9, 0, tzinfo=UTC)),
        ("0 9 * * 7", datetime(2027, 1, 3, 9, 0, tzinfo=UTC)),
        ("0 0 1 JAN,jul *", datetime(2027, 1, 1, tzinfo=UTC)),
        ("0 0 29 2 *", datetime(2028, 2, 29, tzinfo=UTC)),
        ("0 0 15 * fri", datetime(2027, 1, 1, tzinfo=UTC)),
        ("0 0 */2 * fri", datetime(2027, 1, 1, tzinfo=UTC)),
        ("@daily", datetime(2026, 12, 29, tzinfo=UTC)),
        ("@hourly", datetime(2026, 12, 28, 11, 0, tzinfo=UTC)),
    ],
)
def test_next_run(expression: str, expected: datetime) -> None:
    assert CronSchedule.parse(expression).next_after(_MONDAY) == expected


def test_times_are_utc_whatever_the_input_zone() -> None:
    pacific = _MONDAY.astimezone(timezone(timedelta(hours=-8)))

    assert CronSchedule.parse("0 9 * * *").next_after(pacific) == datetime(2026, 12, 29, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("", "must have five fields"),
        ("* * * *", "must have five fields"),
        ("0 * * * * *", "must have five fields"),
        ("60 * * * *", "minute '60' must be from 0 to 59"),
        ("* 24 * * *", "hour '24'"),
        ("* * 0 * *", "day '0'"),
        ("* * * foo *", "month 'foo'"),
        ("* * * * 8", "weekday '8'"),
        ("*/0 * * * *", "minute '0' must be from 1"),
        ("*/ * * * *", "minute ''"),
        ("10-5 * * * *", "ends before it starts"),
        ("1, * * * *", "minute ''"),
        ("-1 * * * *", "minute ''"),
    ],
)
def test_malformed_expressions_are_refused(expression: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        CronSchedule.parse(expression)


def test_an_expression_that_never_matches_is_refused() -> None:
    with pytest.raises(ValueError, match="never matches"):
        CronSchedule.parse("0 0 30 2 *").next_after(_MONDAY)
