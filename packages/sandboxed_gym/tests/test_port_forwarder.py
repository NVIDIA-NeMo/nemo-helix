# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The loopback forwarder that reaches a Gym host through a backend's port connections.

The backend is a fake ``PortConnector`` whose connections go to a real HTTP server on this machine, and the
caller is a real blocking HTTP client, as the orchestrator is.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import socket
import threading
from collections.abc import AsyncGenerator, Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import pytest
from nhx_sandbox.core.backend import PortConnection, SandboxRef
from nhx_sandbox.core.errors import PortRefused, SandboxBackendError
from sandboxed_gym.host.port_forwarder import PortForwarder

REF = SandboxRef(backend="fake", id="sandbox-1", name="sandbox-1")
#: The most a managed runtime carries in one message, so bodies cross many of them.
BACKEND_CHUNK = 16 * 1024


class Handler(BaseHTTPRequestHandler):
    """``GET /ping``, ``POST /echo``, ``GET /big/<n>`` (n deterministic bytes) and ``GET /close``."""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - http.server's naming.
        """Serve ``/big/<n>``, ``/close`` or ``/ping``."""
        if self.path.startswith("/big/"):
            self._send(_pattern(int(self.path.removeprefix("/big/"))))
        elif self.path == "/close":
            # No length: the body ends where the connection does, so only a clean close means it's whole.
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(_pattern(300_000))
            self.close_connection = True
        else:
            self._send(b"pong")

    def do_POST(self) -> None:  # noqa: N802 - http.server's naming.
        """Echo the body back."""
        self._send(self.rfile.read(int(self.headers["Content-Length"])))

    def _send(self, body: bytes) -> None:
        """A 200 with a length, so a kept-alive client knows where the body ends."""
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's signature.
        """Keep the test output quiet."""


def _pattern(size: int) -> bytes:
    """``size`` bytes that differ from position to position, so a lost or reordered chunk shows."""
    block = hashlib.sha256(b"seed").digest() * 4096
    return (block * (size // len(block) + 1))[:size]


class FakeConnection:
    """A port connection over a local socket, read in the backend's message size. Can fail after some reads."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, fail_after_reads: int | None):
        self._reader = reader
        self._writer = writer
        self._reads_left = fail_after_reads
        self.closed = False

    async def read(self, max_bytes: int = 65536) -> bytes:
        """At most one backend message's worth, or the backend's error once the reads run out."""
        if self._reads_left is not None:
            if self._reads_left == 0:
                raise SandboxBackendError("the runtime's stream dropped")
            self._reads_left -= 1
        return await self._reader.read(min(max_bytes, BACKEND_CHUNK))

    async def write(self, data: bytes) -> None:
        """Send ``data`` to the server."""
        self._writer.write(data)
        await self._writer.drain()

    async def aclose(self) -> None:
        """Close, and record it so tests can check the forwarder let go."""
        self.closed = True
        self._writer.close()
        with contextlib.suppress(OSError):
            await self._writer.wait_closed()


class FakeConnector:
    """A backend whose port connections go to ``127.0.0.1:<port>`` on this machine."""

    def __init__(self, fail_after_reads: int | None = None) -> None:
        self.fail_after_reads = fail_after_reads
        self.connections: list[FakeConnection] = []

    async def connect_port(self, ref: SandboxRef, port: int) -> PortConnection:
        """Connect as a backend would: ``PortRefused`` while nothing listens."""
        assert ref == REF
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except ConnectionRefusedError as exc:
            raise PortRefused(f"nothing listens on {port}") from exc
        connection = FakeConnection(reader, writer, self.fail_after_reads)
        self.connections.append(connection)
        return connection


def _free_port() -> int:
    """A port nothing listens on, for a server started later."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def _http_server(port: int = 0) -> Generator[int]:
    """A real HTTP server on ``port``, yielding the port it listens on."""
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@contextlib.asynccontextmanager
async def _forwarder(connector: FakeConnector, port: int) -> AsyncGenerator[PortForwarder]:
    """A started forwarder to ``port``, closed afterwards."""
    forwarder = PortForwarder(connector, REF, port)
    await forwarder.start()
    try:
        yield forwarder
    finally:
        await forwarder.aclose()


def _client(forwarder: PortForwarder) -> http.client.HTTPConnection:
    """A blocking HTTP connection to the forwarder, as the orchestrator makes."""
    address = urlsplit(forwarder.url)
    return http.client.HTTPConnection(address.hostname or "", address.port, timeout=30)


def _request(forwarder: PortForwarder, method: str, path: str, body: bytes | None = None) -> bytes:
    """One request on a new connection; returns the body."""
    connection = _client(forwarder)
    try:
        connection.request(method, path, body=body)
        response = connection.getresponse()
        assert response.status == 200
        return response.read()
    finally:
        connection.close()


async def test_keeps_one_port_connection_for_a_kept_alive_client() -> None:
    """One local connection is one backend connection, however many requests it carries."""
    connector = FakeConnector()

    def many_on_one_connection(forwarder: PortForwarder) -> list[bytes]:
        """Fifty requests on one kept-alive connection."""
        connection = _client(forwarder)
        bodies = []
        for _ in range(50):
            connection.request("GET", "/ping")
            bodies.append(connection.getresponse().read())
        connection.close()
        return bodies

    with _http_server() as port:
        async with _forwarder(connector, port) as forwarder:
            bodies = await asyncio.to_thread(many_on_one_connection, forwarder)

    assert bodies == [b"pong"] * 50
    assert len(connector.connections) == 1


async def test_carries_many_concurrent_connections() -> None:
    """Concurrent callers each get their own backend connection, and their own response."""
    connector = FakeConnector()

    with _http_server() as port:
        async with _forwarder(connector, port) as forwarder:
            bodies = await asyncio.gather(
                *(asyncio.to_thread(_request, forwarder, "POST", "/echo", f"n{i}".encode()) for i in range(40))
            )

    assert bodies == [f"n{i}".encode() for i in range(40)]
    assert len(connector.connections) == 40


async def test_carries_large_bodies_both_ways_byte_for_byte() -> None:
    """Bodies many backend messages long arrive whole and in order, in both directions."""
    upload = _pattern(5 * 2**20 + 7)

    with _http_server() as port:
        async with _forwarder(FakeConnector(), port) as forwarder:
            echoed = await asyncio.to_thread(_request, forwarder, "POST", "/echo", upload)
            downloaded = await asyncio.to_thread(_request, forwarder, "GET", f"/big/{3 * 2**20 + 1}")

    assert echoed == upload
    assert downloaded == _pattern(3 * 2**20 + 1)


async def test_a_server_that_closes_ends_the_local_connection_after_its_whole_response() -> None:
    """A server's close is passed on as a clean close, after every byte it sent."""
    connector = FakeConnector()

    with _http_server() as port:
        async with _forwarder(connector, port) as forwarder:
            body = await asyncio.to_thread(_request, forwarder, "GET", "/close")
            # The forwarder lets go of the backend's connection once the server has closed it.
            for _ in range(100):
                if connector.connections[0].closed:
                    break
                await asyncio.sleep(0.05)

    assert body == _pattern(300_000)
    assert connector.connections[0].closed


async def test_a_refused_port_drops_the_connection_until_the_server_listens() -> None:
    """The host opens its port only after setup, so callers see a dropped connection and try again."""
    port = _free_port()

    async with _forwarder(FakeConnector(), port) as forwarder:
        with pytest.raises((ConnectionError, http.client.HTTPException)):
            await asyncio.to_thread(_request, forwarder, "GET", "/ping")
        assert isinstance(forwarder.last_error, PortRefused)

        with _http_server(port):
            assert await asyncio.to_thread(_request, forwarder, "GET", "/ping") == b"pong"
        assert forwarder.last_error is None


async def test_a_backend_failure_mid_response_resets_the_connection_instead_of_ending_the_body() -> None:
    """A clean close would make a cut-off, length-less body look whole; a reset can't be mistaken for one."""
    connector = FakeConnector(fail_after_reads=2)

    with _http_server() as port:
        async with _forwarder(connector, port) as forwarder:
            with pytest.raises((ConnectionError, http.client.HTTPException)):
                await asyncio.to_thread(_request, forwarder, "GET", "/close")

    assert connector.connections[0].closed


async def test_closing_the_forwarder_ends_open_connections() -> None:
    """Destroying the host mustn't leave a kept-alive caller holding a backend connection."""
    connector = FakeConnector()

    with _http_server() as port:
        forwarder = PortForwarder(connector, REF, port)
        await forwarder.start()
        client = _client(forwarder)

        def ping() -> bytes:
            """One request on the shared, kept-alive client."""
            client.request("GET", "/ping")
            return client.getresponse().read()

        # The connection stays open after the response, as a kept-alive client's does.
        assert await asyncio.to_thread(ping) == b"pong"

        await forwarder.aclose()

    assert connector.connections[0].closed
    client.close()


async def test_a_connection_accepted_as_the_forwarder_closes_ends_at_once() -> None:
    """A connection accepted just before aclose can start only after it, when nothing is left to cancel it.

    It must end itself without opening a backend connection, or the server's wait_closed would wait on it forever.
    """
    connector = FakeConnector()
    with _http_server() as port:
        forwarder = PortForwarder(connector, REF, port)
        await forwarder.start()
        await forwarder.aclose()

        # The late connection's handler, run as the server would once aclose has finished.
        ours, theirs = socket.socketpair()
        theirs.settimeout(5)
        with theirs:
            reader, writer = await asyncio.open_connection(sock=ours)
            await asyncio.wait_for(forwarder._forward(reader, writer), timeout=5)
            # The caller sees the connection end, and no backend connection was opened. Read on a thread: the
            # close completes on the event loop.
            assert await asyncio.to_thread(theirs.recv, 1) == b""
    assert connector.connections == []
