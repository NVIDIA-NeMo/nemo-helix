# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Port binding and node-IP helpers (Ray-free)."""

from __future__ import annotations

import random
import socket

DEFAULT_BROKER_PORT_RANGE_LOW = 5000
DEFAULT_BROKER_PORT_RANGE_HIGH = 5999


def url_host(host: str) -> str:
    """Bracket an IPv6 literal for use in a URL authority, exactly once."""
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def get_node_ip(family: socket.AddressFamily = socket.AF_UNSPEC) -> str:
    """Best-effort routable IP compatible with the listener's address family."""
    for candidate, destination in ((socket.AF_INET, "8.8.8.8"), (socket.AF_INET6, "2001:4860:4860::8888")):
        if family not in (socket.AF_UNSPEC, candidate):
            continue
        try:
            with socket.socket(candidate, socket.SOCK_DGRAM) as sock:
                sock.connect((destination, 80))
                return sock.getsockname()[0]
        except OSError:
            continue
    addresses = socket.getaddrinfo(socket.gethostname(), None, family=family, type=socket.SOCK_DGRAM)
    return str(addresses[0][4][0])


def bind_socket_in_range(
    sock: socket.socket,
    port_range_low: int,
    port_range_high: int,
    max_retries: int = 50,
    *,
    bind_host: str = "",
) -> int:
    """Bind ``sock`` to a random free port in ``[low, high)``."""
    for _ in range(max_retries):
        port = random.randint(port_range_low, port_range_high - 1)
        try:
            sock.bind((bind_host, port))
            return port
        except OSError:
            continue
    raise RuntimeError(
        f"Could not find a free port in range [{port_range_low}, {port_range_high}) after {max_retries} attempts."
    )
