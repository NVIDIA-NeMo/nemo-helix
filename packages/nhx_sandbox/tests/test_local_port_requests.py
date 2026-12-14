# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``PortAccess`` on the local backend: a request to a server in the sandbox, and the server's failures."""

from __future__ import annotations

import http.server
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from nhx_sandbox.backends.local import LocalProcessBackend
from nhx_sandbox.core.backend import PortAccess, PortRequest, SandboxRef, SandboxSpec
from nhx_sandbox.core.errors import PortUnanswered, SandboxNotFound, UnsupportedOperation
from pydantic import ValidationError


class _Echo(http.server.BaseHTTPRequestHandler):
    """Answers with the request it got; ``/slow`` waits first."""

    def do_POST(self) -> None:  # noqa: N802 - http.server's naming.
        if self.path == "/slow":
            time.sleep(2)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        reply = f"{self.command} {self.path} {self.headers.get('X-Trace')} ".encode() + body
        self.send_response(201)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's signature.
        pass


@pytest.fixture
def server() -> Iterator[int]:
    """A server on the loopback, which the local backend's sandboxes share."""
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def _unused_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _sandbox(tmp_path: Path) -> tuple[LocalProcessBackend, SandboxRef]:
    backend = LocalProcessBackend(base_dir=tmp_path)
    ref = await backend.create(SandboxSpec(image="local"))
    return backend, ref


async def test_a_request_reaches_the_server_and_its_answer_comes_back(tmp_path: Path, server: int) -> None:
    backend, ref = await _sandbox(tmp_path)
    try:
        assert isinstance(backend, PortAccess)
        response = await backend.port_request(
            ref, server, PortRequest(method="POST", path="/run?x=1", headers={"X-Trace": "t"}, body=b"{}", timeout_s=5)
        )
    finally:
        await backend.aclose()

    assert response.status == 201
    assert response.body == b"POST /run?x=1 t {}"


async def test_the_servers_failures_are_named_and_too_large_requests_refused(tmp_path: Path, server: int) -> None:
    backend, ref = await _sandbox(tmp_path)
    try:
        with pytest.raises(PortUnanswered) as refused:
            await backend.port_request(ref, _unused_port(), PortRequest(timeout_s=5))
        assert refused.value.reason == "refused"

        with pytest.raises(PortUnanswered) as slow:
            await backend.port_request(ref, server, PortRequest(method="POST", path="/slow", timeout_s=0.2))
        assert slow.value.reason == "timeout"

        with pytest.raises(UnsupportedOperation):
            await backend.port_request(ref, server, PortRequest(timeout_s=backend.port_limits.max_timeout_s + 1))
    finally:
        await backend.aclose()

    with pytest.raises(SandboxNotFound):
        await backend.port_request(ref, server, PortRequest(timeout_s=5))


def test_a_request_names_only_a_path_and_a_known_method() -> None:
    with pytest.raises(ValidationError):
        PortRequest(path="http://elsewhere/", timeout_s=5)
    with pytest.raises(ValidationError):
        PortRequest(method="CONNECT", timeout_s=5)
    with pytest.raises(ValidationError):
        PortRequest(timeout_s=0)
