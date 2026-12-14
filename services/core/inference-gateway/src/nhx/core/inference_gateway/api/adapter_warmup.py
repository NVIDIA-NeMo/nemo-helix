# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Lets proxied requests wait for the gateway's startup typed-adapter build."""

import asyncio

_WARMUP: asyncio.Task[None] | None = None


def set_adapter_warmup(task: asyncio.Task[None]) -> None:
    global _WARMUP
    _WARMUP = task


def clear_adapter_warmup(task: asyncio.Task[None]) -> None:
    global _WARMUP
    if _WARMUP is task:
        _WARMUP = None


async def wait_for_adapter_warmup() -> None:
    warmup = _WARMUP
    if warmup is None or warmup.done():
        return
    await asyncio.wait([warmup])
