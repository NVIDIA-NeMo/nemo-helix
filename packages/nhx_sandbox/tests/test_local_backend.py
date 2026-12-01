# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local backend behaviour the conformance suite can't time precisely enough to check."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from nhx_sandbox.backends import local
from nhx_sandbox.backends.local import LocalProcessBackend
from nhx_sandbox.core.backend import ExecRequest, SandboxSpec


async def test_cancelling_exec_while_the_process_starts_kills_what_it_forked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel, or two, that lands while the process starts must still stop the command's children.

    asyncio kills only the shell when its startup is cancelled, so a background child would survive
    and change the sandbox after the caller gave up on the command.
    """
    real_start = asyncio.create_subprocess_exec
    started = asyncio.Event()

    async def slow_start(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await real_start(*args, **kwargs)
        started.set()
        # The shell is running and has forked its child, but the caller hasn't got the process yet.
        await asyncio.sleep(0.5)
        return process

    monkeypatch.setattr(local.asyncio, "create_subprocess_exec", slow_start)
    backend = LocalProcessBackend(base_dir=tmp_path / "sandboxes")
    (tmp_path / "sandboxes").mkdir()
    ref = await backend.create(SandboxSpec(image="local"))
    marker = tmp_path / "marker"
    try:
        call = asyncio.create_task(backend.exec(ref, ExecRequest(command=f"(sleep 1; touch {marker}) & wait")))
        await started.wait()
        await asyncio.sleep(0.1)
        call.cancel()
        await asyncio.sleep(0)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await asyncio.sleep(1.5)
    finally:
        await backend.aclose()

    assert not marker.exists(), "a child of the cancelled command kept running"
