# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serves a port inside a sandbox on the job's own loopback, through the backend's port connections.

The orchestrator talks to its Gym host over plain HTTP on a URL. On a backend that can open a byte connection
to a port inside a sandbox (``PortConnector``), :class:`PortForwarder` gives it that URL: a TCP server on
``127.0.0.1`` where each accepted connection opens one port connection into the sandbox, and bytes are copied
both ways until either side closes. It never parses HTTP, so keep-alive, streamed responses and bodies of any
size pass through unchanged.

It runs on the event loop that owns the backend's client, which must keep running while callers use the URL.
Callers make blocking HTTP calls from other threads, as the orchestrator does.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import struct

from nhx_sandbox.core.backend import PortConnection, PortConnector, SandboxRef
from nhx_sandbox.core.errors import PortRefused

LOGGER = logging.getLogger(__name__)

#: Bytes read from the local caller at a time. The backend splits them further if it has to.
_CHUNK_BYTES = 64 * 1024


class PortForwarder:
    """Forwards each local connection to ``port`` inside one sandbox.

    A connection that can't be opened, such as while nothing listens on the port yet (``PortRefused``), is
    closed at once without a byte, so the caller sees a dropped connection and can try again later. The
    reason is kept in ``last_error`` for messages. A failure after the connection opened resets the local
    connection rather than closing it, so a caller reading a body up to the close can't take a cut-off
    response for a whole one.

    Args:
        connector: The backend that created the sandbox.
        ref: The sandbox.
        port: The port inside the sandbox.
    """

    def __init__(self, connector: PortConnector, ref: SandboxRef, port: int) -> None:
        self._connector = connector
        self._ref = ref
        self._port = port
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()
        # Set first thing in aclose. A connection accepted just before it may only start after aclose has
        # cancelled the others, so it checks this and ends itself, or wait_closed would wait for it forever.
        self._closing = False
        #: Why the most recent connection couldn't be opened, or None if it opened. Shared by every connection,
        #: so it's only meaningful while one caller at a time connects, as readiness does before the host is used.
        self.last_error: Exception | None = None

    async def start(self) -> None:
        """Start listening on a free port on ``127.0.0.1``."""
        self._server = await asyncio.start_server(self._forward, "127.0.0.1", 0)

    @property
    def url(self) -> str:
        """The base URL callers use in place of the port inside the sandbox."""
        if self._server is None:
            raise RuntimeError("the forwarder hasn't started")
        host, port = self._server.sockets[0].getsockname()[:2]
        return f"http://{host}:{port}"

    async def aclose(self) -> None:
        """Stop listening and end every open connection, so none keeps a backend connection after the host goes."""
        self._closing = True
        if self._server is not None:
            self._server.close()

        # Each cancelled connection resets its local side, so a caller mid-response sees an error.
        for task in list(self._connections):
            task.cancel()
        await asyncio.gather(*self._connections, return_exceptions=True)

        if self._server is not None:
            await self._server.wait_closed()

    async def _forward(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Carry one local connection: open its port connection, then copy bytes until either side ends."""
        # Accepted as the forwarder closes: end it at once rather than open a backend connection nobody will close.
        if self._closing:
            writer.close()
            return

        # Tracked so aclose can end it.
        task = asyncio.current_task()
        if task is not None:
            self._connections.add(task)

        # Reset unless the bytes ended cleanly, including when aclose cancels this mid-response.
        clean = False
        try:
            try:
                remote = await self._connector.connect_port(self._ref, self._port)
            except Exception as exc:  # noqa: BLE001 - every failure has to end the local connection.
                self.last_error = exc
                # A refusal is the usual answer while the host sets up, and readiness reports it; others are news.
                level = logging.DEBUG if isinstance(exc, PortRefused) else logging.WARNING
                LOGGER.log(level, "could not connect to port %s in sandbox %s: %s", self._port, self._ref.name, exc)
                # Nothing was sent either way, so there's no response to mistake for a whole one.
                clean = True
                return

            self.last_error = None
            try:
                clean = await _pipe(reader, writer, remote)
            finally:
                with contextlib.suppress(Exception):
                    await remote.aclose()
        finally:
            if clean:
                writer.close()
            else:
                _reset(writer)
            if task is not None:
                self._connections.discard(task)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, remote: PortConnection) -> bool:
    """Copy bytes both ways until one side closes or fails. Returns True if it ended by a close, not a failure.

    There is no half-close: when either side closes, the other is closed too. HTTP clients and servers don't
    rely on half-closing, and a connection left open would hold one of the backend's port connections.
    """

    async def outbound() -> None:
        """Local caller to sandbox, until the caller closes."""
        while data := await reader.read(_CHUNK_BYTES):
            await remote.write(data)

    async def inbound() -> None:
        """Sandbox to local caller, until the server in the sandbox closes. Drained so a slow caller slows it."""
        while data := await remote.read(_CHUNK_BYTES):
            writer.write(data)
            await writer.drain()

    # Whichever direction ends first ends both.
    tasks = {asyncio.ensure_future(outbound()), asyncio.ensure_future(inbound())}
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # Only the direction that ended counts: the other was cancelled, which isn't a failure.
    failures = [task.exception() for task in done if not task.cancelled() and task.exception() is not None]
    for failure in failures:
        LOGGER.warning("a forwarded connection to the sandbox ended with an error: %s", failure)
    return not failures


def _reset(writer: asyncio.StreamWriter) -> None:
    """Close the local connection with a reset rather than an orderly close.

    A plain close tells the caller the response is complete, and a response without a length ends where the
    connection does. A reset makes its HTTP client raise instead.
    """
    sock = writer.get_extra_info("socket")
    if sock is not None:
        # Lingering on, for no time: the kernel drops what's unsent and answers with a reset.
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    writer.transport.abort()
