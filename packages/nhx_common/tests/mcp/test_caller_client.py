# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for building platform clients that act as an MCP caller."""

from __future__ import annotations

import httpx
import pytest
from nemo_helix_plugin.client.client import AsyncNemoClient
from nhx.common.auth.headers import TRUSTED_IDENTITY_HEADERS
from nhx.common.mcp.caller_client import as_caller


def _server_client(**headers: str) -> AsyncNemoClient:
    return AsyncNemoClient(
        base_url="https://platform.test",
        http_client=httpx.AsyncClient(),
        default_headers=headers,
    )


@pytest.mark.parametrize(
    "header",
    [
        "X-NHX-Principal-Id",
        "X-NHX-Principal-On-Behalf-Of",
        "X-NHX-Actor-Aliases",
        "X-NHX-Subject-Account-Id",
        "X-NHX-Scopes",
        "Authorization",
    ],
)
def test_server_identity_headers_are_dropped(header: str) -> None:
    caller_client = as_caller(_server_client(**{header: "value"}), "caller-token")

    assert header.lower() not in {name.lower() for name in caller_client.default_headers}


def test_unrelated_headers_are_kept() -> None:
    caller_client = as_caller(_server_client(traceparent="00-abc-def-01"), "caller-token")

    assert caller_client.default_headers == {"traceparent": "00-abc-def-01"}


def test_transport_and_runtime_are_shared_and_not_owned() -> None:
    server_client = _server_client()
    caller_client = as_caller(server_client, "caller-token")

    assert caller_client.http_client is server_client.http_client
    assert caller_client.nemo_client_runtime is server_client.nemo_client_runtime
    assert caller_client.base_url == server_client.base_url


@pytest.mark.asyncio
async def test_requests_carry_only_the_callers_bearer_token() -> None:
    server_client = _server_client(**{"X-NHX-Principal-Id": "service:nemo-mcp"})

    headers = await as_caller(server_client, "caller-token").request_headers()

    assert headers is not None
    assert headers["Authorization"] == "Bearer caller-token"
    assert "X-NHX-Principal-Id" not in headers


@pytest.mark.parametrize("header", sorted(TRUSTED_IDENTITY_HEADERS))
def test_every_trusted_identity_header_the_platform_reads_is_dropped(header: str) -> None:
    caller_client = as_caller(_server_client(**{header: "value"}), "caller-token")

    assert header.lower() not in {name.lower() for name in caller_client.default_headers}


@pytest.mark.parametrize("header", ["X-NHX-Principal-Id", "Authorization"])
def test_transport_that_carries_identity_headers_is_refused(header: str) -> None:
    server_client = AsyncNemoClient(
        base_url="https://platform.test", http_client=httpx.AsyncClient(headers={header: "service:nemo-mcp"})
    )

    with pytest.raises(ValueError, match="identity headers"):
        as_caller(server_client, "caller-token")
