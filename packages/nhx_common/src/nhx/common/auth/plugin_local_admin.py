# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local-only trust boundary for the explicitly opted-in plugin demo."""

import ipaddress
import os
from urllib.parse import urlsplit

from starlette.requests import Request


def local_plugin_demo_enabled() -> bool:
    return os.environ.get("NEMO_PLUGINS_LOCAL_ADMIN") == "true"


def local_plugin_admin(request: Request) -> bool:
    return local_plugin_demo_enabled() and local_plugin_peer(request)


def local_plugin_peer(request: Request) -> bool:
    if request.client is None:
        return False
    if request.url.hostname not in {"localhost", "127.0.0.1", "::1"} or any(
        h.startswith(("forwarded", "x-forwarded-")) for h in request.headers
    ):
        return False
    if origin := request.headers.get("origin"):
        parsed = urlsplit(origin)
        if (parsed.scheme, parsed.netloc) != (request.url.scheme, request.url.netloc):
            return False
    try:
        return ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        return False
