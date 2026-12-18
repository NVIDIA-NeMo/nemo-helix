# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The orchestrator URL that `serve` publishes is the cross-job handoff, so it has to be routable."""

from __future__ import annotations

import socket
import threading
import time
from http.client import HTTPConnection
from queue import Queue
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from sandboxed_gym import serve as serve_module


@pytest.fixture
def started_session(monkeypatch):
    session = MagicMock()
    session.descriptor.return_value.model_dump_json.return_value = "{}"
    monkeypatch.setattr(serve_module.SandboxedGymOrchestrator, "start", lambda self, cfg: session)
    monkeypatch.setattr(serve_module, "build_proxy_app", lambda _session: MagicMock())
    monkeypatch.setattr(serve_module, "_run_proxy", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        serve_module, "get_node_ip", {socket.AF_INET: "10.0.0.9", socket.AF_UNSPEC: "2001:db8::9"}.__getitem__
    )
    return session


@pytest.mark.parametrize("bind", ["0.0.0.0:8090", ":8090"])
def test_a_wildcard_bind_advertises_the_node_address(started_session, bind: str) -> None:
    # Loopback here would hand Job B a URL that resolves inside its own pod.
    serve_module.serve(MagicMock(), mode="orchestrator", bind=bind)

    assert started_session.orchestrator_url == "http://10.0.0.9:8090"


def test_an_explicit_bind_host_is_advertised_verbatim(started_session) -> None:
    serve_module.serve(MagicMock(), mode="orchestrator", bind="127.0.0.1:8090")

    assert started_session.orchestrator_url == "http://127.0.0.1:8090"


@pytest.mark.parametrize("bind", ["[2001:db8::1]:8090", "2001:db8::1:8090"])
def test_ipv6_bind_is_parsed_and_advertised_with_brackets(started_session, monkeypatch, bind) -> None:
    run = MagicMock()
    monkeypatch.setattr(serve_module, "_run_proxy", run)
    serve_module.serve(MagicMock(), mode="orchestrator", bind=bind)
    assert started_session.orchestrator_url == "http://[2001:db8::1]:8090"
    assert run.call_args.kwargs["host"] == "2001:db8::1"
    assert run.call_args.kwargs["port"] == 8090


@pytest.mark.parametrize("bind", ["[::]:8090", "[0:0:0:0:0:0:0:0]:8090"])
def test_ipv6_wildcard_advertises_ipv6_node(started_session, bind) -> None:
    serve_module.serve(MagicMock(), mode="orchestrator", bind=bind)
    assert started_session.orchestrator_url == "http://[2001:db8::9]:8090"


def test_ipv6_proxy_actually_serves_http_over_both_families(monkeypatch):
    if not socket.has_dualstack_ipv6():
        pytest.skip("Dual-stack IPv6 sockets are unavailable on this host")
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    started = Queue()
    failures = []
    real_server = serve_module.Server

    class RecordingServer(real_server):
        def run(self, sockets=None):
            assert sockets is not None
            listener = sockets[0]
            started.put((self, listener.getsockname()[1], listener.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY)))
            return super().run(sockets=sockets)

    monkeypatch.setattr(serve_module, "Server", RecordingServer)

    def run():
        try:
            serve_module._run_proxy(app, host="::", port=0)
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    http_server, port, v6_only = started.get(timeout=5)
    try:
        assert v6_only == 0
        deadline = time.monotonic() + 5
        while not http_server.started:
            assert thread.is_alive(), failures
            assert time.monotonic() < deadline, "proxy failed to start"
            time.sleep(0.01)
        for host in ("127.0.0.1", "::1"):
            connection = HTTPConnection(host, port, timeout=2)
            try:
                connection.request("GET", "/health")
                response = connection.getresponse()
                assert response.status == 200
                assert response.read() == b'{"status":"ok"}'
            finally:
                connection.close()
    finally:
        http_server.should_exit = True
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert not failures


def test_advertise_url_overrides_whatever_the_bind_implies(started_session) -> None:
    # A published container port or an ingress is not derivable from the bind address.
    serve_module.serve(MagicMock(), mode="orchestrator", bind="0.0.0.0:8090", advertise_url="http://localhost:9000/")

    assert started_session.orchestrator_url == "http://localhost:9000"


def test_a_node_without_a_routable_address_falls_back_to_loopback(started_session, monkeypatch) -> None:
    """Resolution runs after the broker and Gym host are already up, so it must not be the thing
    that takes the run down."""

    def _no_route(family) -> str:
        raise OSError("no route to host")

    monkeypatch.setattr(serve_module, "get_node_ip", _no_route)

    serve_module.serve(MagicMock(), mode="orchestrator", bind="0.0.0.0:8090")

    assert started_session.orchestrator_url == "http://127.0.0.1:8090"


def test_advertise_url_is_refused_in_host_urls_mode(started_session) -> None:
    with pytest.raises(ValueError, match="orchestrator"):
        serve_module.serve(MagicMock(), mode="host-urls", advertise_url="https://ingress.example/gym")

    started_session.shutdown.assert_not_called()


def test_host_urls_mode_is_refused_for_a_host_on_the_jobs_loopback(started_session) -> None:
    cfg = MagicMock(host_provider="sandbox-backend")

    with pytest.raises(ValueError, match="mode='orchestrator'"):
        serve_module.serve(cfg, mode="host-urls")

    started_session.shutdown.assert_not_called()
