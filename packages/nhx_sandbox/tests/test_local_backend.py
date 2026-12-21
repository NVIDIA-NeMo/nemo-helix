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
    """A cancel, or two, that lands while the process starts must stop the command's children first.

    asyncio kills only the shell when its startup is cancelled, so a background child would survive
    and change the sandbox after the caller gave up on the command. And the cancel must not reach the
    caller before then, or its next command could see the old one still at work.
    """
    real_start = local.create_subprocess_exec
    started = asyncio.Event()
    finished_starting = asyncio.Event()

    async def slow_start(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await real_start(*args, **kwargs)
        started.set()
        # The shell is running and has forked its child, but the caller hasn't got the process yet.
        await asyncio.sleep(0.5)
        finished_starting.set()
        return process

    monkeypatch.setattr(local, "create_subprocess_exec", slow_start)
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
        # The cancel must not reach the caller while the command could still be running.
        assert finished_starting.is_set(), "the cancel reached the caller before the process had started"
        await asyncio.sleep(1.5)
    finally:
        await backend.aclose()

    assert not marker.exists(), "a child of the cancelled command kept running"


async def test_closing_a_port_connection_does_not_wait_for_a_server_that_stopped_reading() -> None:
    """Teardown closes connections, and a server that never reads must not hold it up."""

    async def never_reads(_reader: asyncio.StreamReader, _writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(3600)

    server = await asyncio.start_server(never_reads, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    connection = local._StreamConnection(reader, writer)

    async def upload() -> None:
        while True:
            await connection.write(b"x" * 65536)

    try:
        task = asyncio.create_task(upload())
        await asyncio.sleep(0.3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert writer.transport.get_write_buffer_size() > 0, "the upload never filled the socket"
        await asyncio.wait_for(connection.aclose(), timeout=2)
    finally:
        server.close()


async def test_closing_a_port_connection_that_sent_everything_closes_it_in_order() -> None:
    received = bytearray()
    finished = asyncio.Event()

    async def read_all(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.extend(await reader.read())  # returns only at EOF, so it proves an orderly close
        finished.set()
        writer.close()

    server = await asyncio.start_server(read_all, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    connection = local._StreamConnection(reader, writer)
    try:
        await connection.write(b"hello")
        await connection.aclose()
        await asyncio.wait_for(finished.wait(), timeout=2)
        assert bytes(received) == b"hello"
    finally:
        server.close()
