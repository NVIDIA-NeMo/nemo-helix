# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Platform clients that act as an MCP caller instead of the MCP server."""

from __future__ import annotations

from nemo_helix_plugin.client.auth import StaticToken
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.types import RetryPolicy
from nhx.common.client_factory import DEFAULT_RETRY_POLICY

# The platform trusts these header families before it looks at a bearer token, so a client that
# carries one would keep acting as the server.
_TRUSTED_IDENTITY_HEADER_PREFIXES = ("x-nhx-principal", "x-nhx-actor", "x-nhx-subject", "x-nhx-scopes")
_AUTHORIZATION_HEADER = "authorization"


def _is_identity_header(name: str) -> bool:
    lowered = name.lower()
    return lowered == _AUTHORIZATION_HEADER or lowered.startswith(_TRUSTED_IDENTITY_HEADER_PREFIXES)


def as_caller(
    client: AsyncNemoClient,
    token: str,
    *,
    retry: RetryPolicy | None = DEFAULT_RETRY_POLICY,
) -> AsyncNemoClient:
    """Return a client that shares ``client``'s transport and authenticates only with ``token``.

    Identity headers and credentials on ``client`` are dropped, so the platform sees the caller.
    The shared transport must not add credentials itself (headers or request hooks), so one that
    carries identity headers is refused.
    """
    transport_headers = [name for name in client.http_client.headers if _is_identity_header(name)]
    if transport_headers:
        raise ValueError(f"The shared HTTP client carries identity headers {transport_headers}; build it without them")
    headers = {name: value for name, value in client.default_headers.items() if not _is_identity_header(name)}
    return AsyncNemoClient(
        base_url=client.base_url,
        auth=StaticToken(token),
        default_headers=headers or None,
        retry=retry,
        http_client=client.http_client,
        owns_http_client=False,
        client_runtime=client.nemo_client_runtime,
    )
