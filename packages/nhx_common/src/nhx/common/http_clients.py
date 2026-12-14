# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared HTTP clients for typed client and internal requests.

Ideally, most consumers get their HTTP client from DependencyProvider, which
manages per-service client lifecycle. However, code often constructs typed
clients in isolation (tasks, controllers, background jobs) without access to a
DependencyProvider. These shared clients prevent each client instantiation from
creating a new HTTP client, avoiding connection pool and SSL context overhead.

Used by:
- JWT / JWKS validation and other platform code outside DependencyProvider context
- Platform shutdown cleanup via close_shared_http_clients()

The wrapper classes make close()/aclose() a no-op so that client code can safely
call client.close() without affecting other users of the shared client. Actual
cleanup happens at shutdown via close_shared_http_clients().
"""

import asyncio
from functools import cache
from typing import cast

import httpx
from nhx.common.immutable_http_client import (
    DefaultAsyncHttpxClient,
    DefaultHttpxClient,
    ImmutableDefaultAsyncHttpxClient,
    ImmutableHttpClientMixin,
)


class _SharedAsyncHttpClient(DefaultAsyncHttpxClient):
    """Shared async HTTP client that ignores aclose() calls."""

    async def aclose(self) -> None:
        pass

    async def _real_close(self) -> None:
        await super().aclose()


class _SharedStatelessAsyncHttpClient(ImmutableHttpClientMixin, _SharedAsyncHttpClient):
    def __init__(self) -> None:
        super().__init__()
        self._freeze_http_client()


class _SharedSyncHttpClient(DefaultHttpxClient):
    """Shared sync HTTP client that ignores close() calls."""

    def close(self) -> None:
        pass

    def _real_close(self) -> None:
        super().close()


_shared_async_http_clients: dict[tuple[asyncio.AbstractEventLoop, bool], _SharedAsyncHttpClient] = {}


def shared_async_http_client(*, stateless: bool = False) -> httpx.AsyncClient:
    """Get the shared async HTTP client for platform requests.

    Returns a cached async HTTP client scoped to the current event loop.
    Use this when creating typed clients that need to share a connection
    pool and SSL context within a single loop. Use `stateless=True` for an
    isolated pool that discards response cookies.

    If called when no event loop is currently running, return a fresh async
    client instead of caching one globally. This keeps sync setup code safe
    without binding a shared client to an arbitrary thread-local loop.

    The returned client ignores aclose() calls - cleanup happens at shutdown
    via close_shared_http_clients(). This allows clients to safely call close()
    without breaking other users of the shared client.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return ImmutableDefaultAsyncHttpxClient() if stateless else DefaultAsyncHttpxClient()
    key = (loop, stateless)
    client = _shared_async_http_clients.get(key)
    if client is None or client.is_closed:
        client = _SharedStatelessAsyncHttpClient() if stateless else _SharedAsyncHttpClient()
        _shared_async_http_clients[key] = client
    return client


@cache
def shared_sync_http_client() -> httpx.Client:
    """Get the shared sync HTTP client for platform requests.

    Returns a cached sync HTTP client with platform defaults.
    Use this when creating typed clients that need to share a global
    connection pool and SSL context.

    The returned client ignores close() calls - cleanup happens at shutdown
    via close_shared_http_clients(). This allows clients to safely call close()
    without breaking other users of the shared client.
    """
    return _SharedSyncHttpClient()


async def close_shared_http_clients() -> None:
    """Close shared HTTP clients during graceful shutdown.

    Called from the platform lifespan shutdown to clean up module-level
    shared clients used by non-service code (tasks, jobs, legacy callers).
    """
    loop = asyncio.get_running_loop()
    for stateless in (False, True):
        async_client = _shared_async_http_clients.pop((loop, stateless), None)
        if async_client is not None and not async_client.is_closed:
            await async_client._real_close()

    sync_client = cast(_SharedSyncHttpClient, shared_sync_http_client())
    sync_client._real_close()
    shared_sync_http_client.cache_clear()
