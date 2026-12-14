# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Policy math for resilience retry waits and endpoint adaptation."""

from __future__ import annotations

import math
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from random import uniform

from nhx_evals_sdk.resilience.config import ResilienceConfig
from nhx_evals_sdk.resilience.types import FailureClass, RetryContext

_backoff: ContextVar[tuple[float | None, float | None]] = ContextVar("retry_backoff_ms", default=(None, None))


@contextmanager
def use_retry_backoff(initial_ms: float | None, cap_ms: float | None) -> Generator[None, None, None]:
    """Override retry delays for this task while sharing the scheduler's endpoint state."""
    token = _backoff.set((initial_ms, cap_ms))
    try:
        yield
    finally:
        _backoff.reset(token)


def pressure(limit: int, max_limit: int) -> float:
    """Compute normalized pressure (0..1) from endpoint capacity state."""
    if max_limit <= 0:
        return 1.0
    return max(0.0, min(1.0, 1.0 - (limit / max_limit)))


def retry_wait_seconds(context: RetryContext, config: ResilienceConfig) -> float:
    """Compute retry delay with jitter, pressure scaling, and overload floors."""
    initial_ms, cap_ms = _backoff.get()
    initial_ms = config.backoff_initial_ms if initial_ms is None else initial_ms
    cap_ms = config.backoff_cap_ms if cap_ms is None else cap_ms
    exp = min(cap_ms, initial_ms * 2 ** max(0, context.attempt_number - 1)) / 1000.0
    jittered = uniform(0.0, exp)
    pressure_mult = 1.0 + (config.pressure_gain_k * context.pressure)
    computed = jittered * pressure_mult
    server_floor = context.retry_after_seconds or 0.0
    return max(server_floor, context.cooldown_remaining_seconds, computed)


def additive_increase(limit: int, max_limit: int) -> int:
    """Increase endpoint limit by one within configured bounds."""
    return min(max_limit, limit + 1)


def multiplicative_decrease(limit: int, min_limit: int, beta: float) -> int:
    """Reduce endpoint limit by multiplicative factor within bounds."""
    return max(min_limit, math.ceil(limit * beta))


def cooldown_for_failure_class(failure_class: FailureClass, config: ResilienceConfig) -> float:
    """Return cooldown period in seconds for a failure class."""
    if failure_class == FailureClass.HARD_OVERLOAD:
        return config.cooldown_seconds_hard
    if failure_class == FailureClass.SOFT_OVERLOAD:
        return config.cooldown_seconds_soft
    return 0.0
