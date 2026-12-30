# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Five-field cron expressions, evaluated in UTC."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
}
_MONTHS = {name.lower(): number for number, name in enumerate(calendar.month_abbr) if name}
_WEEKDAYS = {name: number for number, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}
_SEARCH_DAYS = 366 * 9


@dataclass(frozen=True)
class CronSchedule:
    """A parsed cron expression."""

    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    match_either_day: bool

    @classmethod
    def parse(cls, expression: str) -> CronSchedule:
        fields = _ALIASES.get(expression.strip().lower(), expression).split()
        if len(fields) != 5:
            raise ValueError(
                f"Cron expression {expression!r} must have five fields (minute hour day month weekday) "
                f"or be one of {', '.join(_ALIASES)}."
            )
        minute, hour, day, month, weekday = fields
        return cls(
            minutes=_parse_field(minute, "minute", 0, 59),
            hours=_parse_field(hour, "hour", 0, 23),
            days=_parse_field(day, "day", 1, 31),
            months=_parse_field(month, "month", 1, 12, _MONTHS),
            weekdays=frozenset(value % 7 for value in _parse_field(weekday, "weekday", 0, 7, _WEEKDAYS)),
            match_either_day=not day.startswith("*") and not weekday.startswith("*"),
        )

    def next_after(self, after: datetime) -> datetime:
        """Return the first matching minute strictly after *after*."""
        start = after.astimezone(UTC).replace(second=0, microsecond=0) + timedelta(minutes=1)
        times = [time(hour, minute, tzinfo=UTC) for hour in sorted(self.hours) for minute in sorted(self.minutes)]
        for offset in range(_SEARCH_DAYS):
            date = start.date() + timedelta(days=offset)
            if not self._matches_day(date.month, date.day, date.isoweekday() % 7):
                continue
            for candidate in times:
                moment = datetime.combine(date, candidate)
                if moment >= start:
                    return moment
        raise ValueError("Cron expression never matches a real date.")

    def _matches_day(self, month: int, day: int, weekday: int) -> bool:
        if month not in self.months:
            return False
        matches = (day in self.days, weekday in self.weekdays)
        return any(matches) if self.match_either_day else all(matches)


def _parse_field(field: str, label: str, low: int, high: int, names: dict[str, int] | None = None) -> frozenset[int]:
    values: set[int] = set()
    for part in field.split(","):
        span, has_step, step_text = part.partition("/")
        step = _parse_value(step_text, label, 1, high) if has_step else 1
        if span == "*":
            first, last = low, high
        else:
            start_text, is_range, end_text = span.partition("-")
            first = _parse_value(start_text, label, low, high, names)
            last = first
            if is_range:
                last = _parse_value(end_text, label, low, high, names)
            elif has_step:
                last = high
        if last < first:
            raise ValueError(f"Cron {label} range {part!r} ends before it starts.")
        values.update(range(first, last + 1, step))
    return frozenset(values)


def _parse_value(text: str, label: str, low: int, high: int, names: dict[str, int] | None = None) -> int:
    named = (names or {}).get(text.lower())
    if named is not None:
        return named
    if not (text.isascii() and text.isdigit() and low <= int(text) <= high):
        raise ValueError(f"Cron {label} {text!r} must be from {low} to {high}.")
    return int(text)
