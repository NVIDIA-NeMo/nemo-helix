# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Parent protocols for garak SDK sub-resources.

Sub-resources (``configs``, ``targets``) only need their parent's HTTP client
and URL builder. Typing against these protocols instead of importing the
concrete ``GarakPluginResource`` classes keeps the import graph acyclic.
"""

from __future__ import annotations

from typing import Any, Protocol

import httpx
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient


class GarakResourceParent(Protocol):
    """Sync parent surface used by sub-resources."""

    _http_client: AuthorizedHttpClient

    def _url(self, path: str) -> str:
        """Build the absolute request URL for ``path``."""
        raise NotImplementedError


class AsyncGarakResourceParent(Protocol):
    """Async parent surface used by sub-resources."""

    _http_client: AsyncAuthorizedHttpClient

    def _url(self, path: str) -> str:
        """Build the absolute request URL for ``path``."""
        raise NotImplementedError


class AuthorizedHttpClient:
    """Sync httpx facade that sends each request as the owning :class:`NemoClient`.

    The raw ``NemoClient._client`` knows nothing of the client's ``default_headers`` or its token
    provider, so a request made through it is anonymous on an auth-enabled platform. Every call
    here first asks the client for its merged default and authorization headers.
    """

    def __init__(self, platform: NemoClient) -> None:
        self._platform = platform
        self._http = platform._client

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        resolved = self._platform._resolve_url(url)
        headers = self._platform._merge_request_headers(kwargs.pop("headers", None))
        self._platform._require_authorization_endpoint(raw_url=url, resolved_url=resolved, headers=headers)
        headers = self._platform._authorized_headers(headers)
        if headers is not None:
            kwargs["headers"] = headers
        return getattr(self._http, method.lower())(resolved, **kwargs)

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("DELETE", url, **kwargs)


class AsyncAuthorizedHttpClient:
    """Async counterpart of :class:`AuthorizedHttpClient`."""

    def __init__(self, platform: AsyncNemoClient) -> None:
        self._platform = platform
        self._http = platform._client

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        resolved = self._platform._resolve_url(url)
        headers = self._platform._merge_request_headers(kwargs.pop("headers", None))
        self._platform._require_authorization_endpoint(raw_url=url, resolved_url=resolved, headers=headers)
        headers = await self._platform._authorized_headers(headers)
        if headers is not None:
            kwargs["headers"] = headers
        return await getattr(self._http, method.lower())(resolved, **kwargs)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    async def put(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("PUT", url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("DELETE", url, **kwargs)
