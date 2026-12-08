# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest
from nhx.core.inference_gateway.api import adapter_warmup
from nhx.core.inference_gateway.api.adapter_warmup import (
    clear_adapter_warmup,
    set_adapter_warmup,
    wait_for_adapter_warmup,
)


@pytest.fixture(autouse=True)
def _no_warmup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_warmup, "_WARMUP", None)


async def _until_set(event: asyncio.Event) -> None:
    await event.wait()


@pytest.mark.asyncio
async def test_wait_returns_without_a_warmup() -> None:
    await asyncio.wait_for(wait_for_adapter_warmup(), timeout=1)


@pytest.mark.asyncio
async def test_wait_blocks_until_the_warmup_finishes() -> None:
    release = asyncio.Event()
    warmup = asyncio.create_task(_until_set(release))
    set_adapter_warmup(warmup)

    waiter = asyncio.create_task(wait_for_adapter_warmup())
    await asyncio.sleep(0)
    assert not waiter.done()

    release.set()
    await asyncio.wait_for(waiter, timeout=1)
    assert warmup.done()


@pytest.mark.asyncio
async def test_wait_does_not_raise_when_the_warmup_failed() -> None:
    async def fail() -> None:
        raise ImportError("No module named 'openai'")

    warmup = asyncio.create_task(fail())
    set_adapter_warmup(warmup)

    await asyncio.wait_for(wait_for_adapter_warmup(), timeout=1)
    assert isinstance(warmup.exception(), ImportError)


@pytest.mark.asyncio
async def test_wait_does_not_raise_when_the_warmup_was_cancelled() -> None:
    warmup = asyncio.create_task(_until_set(asyncio.Event()))
    set_adapter_warmup(warmup)
    waiter = asyncio.create_task(wait_for_adapter_warmup())
    await asyncio.sleep(0)

    warmup.cancel()
    await asyncio.wait_for(waiter, timeout=1)


@pytest.mark.asyncio
async def test_clearing_another_instances_warmup_keeps_the_current_one() -> None:
    release = asyncio.Event()
    stale = asyncio.create_task(_until_set(asyncio.Event()))
    current = asyncio.create_task(_until_set(release))
    set_adapter_warmup(current)

    clear_adapter_warmup(stale)
    waiter = asyncio.create_task(wait_for_adapter_warmup())
    await asyncio.sleep(0)
    assert not waiter.done()

    release.set()
    await asyncio.wait_for(waiter, timeout=1)
    stale.cancel()
