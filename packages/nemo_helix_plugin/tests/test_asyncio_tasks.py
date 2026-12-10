# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest
from nemo_helix_plugin.asyncio_tasks import cancel_and_wait


@pytest.mark.asyncio
async def test_cancel_and_wait_cancels_task_and_returns() -> None:
    task = asyncio.create_task(asyncio.sleep(60))

    await cancel_and_wait(task)

    assert task.cancelled()


@pytest.mark.asyncio
async def test_cancel_and_wait_raises_when_caller_is_cancelled_while_waiting() -> None:
    child_cancelled = asyncio.Event()
    release_child = asyncio.Event()

    async def slow_to_stop() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            child_cancelled.set()
            await release_child.wait()
            raise

    child = asyncio.create_task(slow_to_stop())
    await asyncio.sleep(0)
    caller = asyncio.create_task(cancel_and_wait(child))
    await child_cancelled.wait()

    caller.cancel()
    release_child.set()

    with pytest.raises(asyncio.CancelledError):
        await caller
    assert caller.cancelled()


@pytest.mark.asyncio
async def test_cancel_and_wait_propagates_task_error() -> None:
    async def fail_on_cancel() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise RuntimeError("cleanup failed") from None

    task = asyncio.create_task(fail_on_cancel())
    await asyncio.sleep(0)

    with pytest.raises(RuntimeError, match="cleanup failed"):
        await cancel_and_wait(task)
