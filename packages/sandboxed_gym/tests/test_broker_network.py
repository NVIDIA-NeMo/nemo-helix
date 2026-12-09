# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Real broker sockets must accept IPv6, not merely advertise an IPv6 URL."""

import socket
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sandboxed_gym import broker, netutil
from sandboxed_gym.config import EpisodeBrokerConfig


@pytest.fixture(autouse=True)
def local_socket_apis(monkeypatch):
    # Patch only the module-local lookup, not the process-wide socket module.
    monkeypatch.setattr(broker, "socket", SimpleNamespace(**vars(socket)))
    monkeypatch.setattr(netutil, "socket", SimpleNamespace(**vars(socket)))


@pytest.mark.parametrize("fixed_port", [False, True])
def test_broker_listener_accepts_both_families(fixed_port):
    if not socket.has_dualstack_ipv6():
        pytest.skip("Dual-stack IPv6 sockets are unavailable on this host")
    options = {}
    if fixed_port:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            options["port"] = probe.getsockname()[1]
    server = broker.EpisodeBrokerServer(
        EpisodeBrokerConfig(job_id="ipv6", backend="memory", allow_insecure_memory_backend=True, **options)
    )
    listener, port = server._reserve_socket()
    with listener:
        assert listener.family == socket.AF_INET6
        assert listener.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 0
        listener.settimeout(2)
        for host in ("127.0.0.1", "::1"):
            with socket.create_connection((host, port), timeout=2) as client:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(2)
                    client.sendall(b"broker")
                    assert connection.recv(6) == b"broker"


def test_broker_falls_back_to_ipv4_when_dual_stack_is_unavailable(monkeypatch):
    monkeypatch.setattr(broker.socket, "has_dualstack_ipv6", lambda: False)
    server = broker.EpisodeBrokerServer(
        EpisodeBrokerConfig(job_id="ipv4", backend="memory", allow_insecure_memory_backend=True)
    )
    listener, port = server._reserve_socket()
    with listener:
        assert listener.family == socket.AF_INET
        listener.settimeout(2)
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            connection, _ = listener.accept()
            connection.close()


def test_broker_closes_socket_when_bind_fails(monkeypatch):
    listener = MagicMock()
    listener.bind.side_effect = OSError("cannot bind")
    monkeypatch.setattr(broker.socket, "socket", MagicMock(return_value=listener))
    monkeypatch.setattr(broker.socket, "has_dualstack_ipv6", lambda: True)
    server = broker.EpisodeBrokerServer(
        EpisodeBrokerConfig(job_id="failed", backend="memory", allow_insecure_memory_backend=True, port=8741)
    )
    with pytest.raises(OSError, match="cannot bind"):
        server._reserve_socket()
    listener.close.assert_called_once_with()


def test_node_address_uses_ipv6_when_ipv4_has_no_route(monkeypatch):
    ipv4 = MagicMock()
    ipv4.__enter__.return_value.connect.side_effect = OSError("no IPv4 route")
    ipv6 = MagicMock()
    ipv6.__enter__.return_value.getsockname.return_value = ("2001:db8::9", 12345, 0, 0)
    create = MagicMock(side_effect=[ipv4, ipv6])
    monkeypatch.setattr(netutil.socket, "socket", create)
    assert netutil.get_node_ip() == "2001:db8::9"
    assert create.call_args_list[1].args == (socket.AF_INET6, socket.SOCK_DGRAM)


def test_node_address_hostname_fallback_accepts_ipv6(monkeypatch):
    monkeypatch.setattr(netutil.socket, "socket", MagicMock(side_effect=OSError("no route")))
    monkeypatch.setattr(netutil.socket, "gethostname", lambda: "ipv6-pod")
    resolve = MagicMock(return_value=[(socket.AF_INET6, socket.SOCK_DGRAM, 17, "", ("2001:db8::9", 0, 0, 0))])
    monkeypatch.setattr(netutil.socket, "getaddrinfo", resolve)
    assert netutil.get_node_ip() == "2001:db8::9"
    resolve.assert_called_once_with("ipv6-pod", None, family=socket.AF_UNSPEC, type=socket.SOCK_DGRAM)


def test_ipv4_listener_discovery_does_not_try_ipv6(monkeypatch):
    create = MagicMock(side_effect=OSError("no route"))
    resolve = MagicMock(side_effect=socket.gaierror("no IPv4 address"))
    monkeypatch.setattr(netutil.socket, "socket", create)
    monkeypatch.setattr(netutil.socket, "getaddrinfo", resolve)
    with pytest.raises(socket.gaierror):
        netutil.get_node_ip(socket.AF_INET)
    create.assert_called_once_with(socket.AF_INET, socket.SOCK_DGRAM)
    assert resolve.call_args.kwargs["family"] == socket.AF_INET
