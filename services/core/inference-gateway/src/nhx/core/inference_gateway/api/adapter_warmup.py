# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Track the startup thread that builds the typed inference adapters.

Building them imports ``openai`` and ``anthropic``. A request that needs an adapter
while that thread is still importing waits for it, so the same modules are never
imported on two threads at once.
"""

import asyncio

_WARMUP: asyncio.Task[None] | None = None


def set_adapter_warmup(task: asyncio.Task[None] | None) -> None:
    global _WARMUP
    _WARMUP = task


async def wait_for_adapter_warmup() -> None:
    warmup = _WARMUP
    if warmup is None or warmup.done():
        return
    await asyncio.wait([warmup])
