# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Trusted origins for Helix browser session cookies."""

import httpx
from nhx.common.config import AuthConfig


def web_session_origins(config: AuthConfig, advertised_base_url: str) -> frozenset[str]:
    sessions = config.oidc.server_sessions
    configured = sessions.web_session_allowed_origins if sessions is not None else []
    urls = (httpx.URL(value) for value in (advertised_base_url, *configured))
    return frozenset(
        f"{url.scheme}://{url.netloc.decode('ascii')}" for url in urls if url.scheme in ("http", "https") and url.host
    )
