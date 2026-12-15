# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The credential driver's workload exchange. Cache discovery, never the caller's credentials."""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
from nemo_helix_plugin.client.oidc import workload_token_exchange_form


class ExchangeUnavailable(ConnectionError):
    """Helix was unreachable or returned an unusable response."""


class ExchangeDisabled(ExchangeUnavailable):
    """Helix does not advertise workload exchange."""


class ExchangeRefused(ExchangeUnavailable):
    """The token endpoint rejected the subject."""


@dataclass(frozen=True)
class ExchangedToken:
    value: str = field(repr=False)
    started: float
    expires_in: float


@dataclass(frozen=True)
class _ExchangeSettings:
    token_path: str
    client_id: str
    audience: str | None
    scope: str | None


class WorkloadExchange:
    """Use a dedicated unauthenticated client, never the driver's Secrets client."""

    def __init__(self, helix_url: str, *, timeout: float, clock: Callable[[], float]) -> None:
        self.helix_url = helix_url.rstrip("/")
        self.timeout = timeout
        self.clock = clock
        self._settings: _ExchangeSettings | None = None

    async def discover(self, client: httpx.AsyncClient) -> _ExchangeSettings:
        if self._settings is not None:
            return self._settings
        oidc = (await self._request(client, "GET", "/apis/auth/discovery")).get("oidc")
        if not isinstance(oidc, dict) or oidc.get("workload_token_exchange_enabled") is not True:
            raise ExchangeDisabled("Helix does not run workload token exchange.")
        endpoint = oidc.get("workload_token_endpoint")
        client_id = oidc.get("workload_client_id")
        if not isinstance(endpoint, str) or not isinstance(client_id, str) or not client_id:
            raise ExchangeUnavailable("Helix auth discovery is incomplete.")
        # Discovery supplies only the path. Neither subject may be sent to another host.
        try:
            token_path = urlsplit(endpoint).path
        except ValueError:
            raise ExchangeUnavailable("Helix advertised an invalid token endpoint.") from None
        if not token_path.startswith("/"):
            raise ExchangeUnavailable("Helix advertised an invalid token endpoint.")
        audience = oidc.get("workload_audience")
        scope = oidc.get("workload_scope")
        self._settings = _ExchangeSettings(
            token_path=token_path,
            client_id=client_id,
            audience=audience if isinstance(audience, str) and audience else None,
            scope=scope if isinstance(scope, str) and scope else None,
        )
        return self._settings

    async def exchange(self, client: httpx.AsyncClient, subject: str, *, subject_token_type: str) -> ExchangedToken:
        settings = await self.discover(client)
        form = workload_token_exchange_form(
            client_id=settings.client_id,
            subject_token=subject,
            subject_token_type=subject_token_type,
            audience=settings.audience,
            scope=settings.scope,
        )
        # Count the lifetime from before the request so latency never extends it.
        started = self.clock()
        payload = await self._request(client, "POST", settings.token_path, data=form)
        token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if (
            not isinstance(token, str)
            or not token.strip()
            or isinstance(expires_in, bool)
            or not isinstance(expires_in, int | float)
            or not 0 < expires_in <= sys.float_info.max
        ):
            raise ExchangeUnavailable("Helix returned an unusable access token.")
        return ExchangedToken(token, started, expires_in)

    async def _request(
        self, client: httpx.AsyncClient, method: str, path: str, *, data: dict[str, str] | None = None
    ) -> dict[str, object]:
        try:
            response = await client.request(
                method, self.helix_url + path, data=data, timeout=self.timeout, follow_redirects=False
            )
        except (httpx.HTTPError, httpx.InvalidURL):
            # Neither the request nor the error body is safe to echo.
            raise ExchangeUnavailable("Helix is unreachable.") from None
        if method == "POST" and response.status_code in (400, 401, 403):
            raise ExchangeRefused(f"Helix answered HTTP {response.status_code}.")
        if response.status_code != 200:
            raise ExchangeUnavailable(f"Helix answered HTTP {response.status_code}.")
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise ExchangeUnavailable("Helix returned invalid JSON.")
        return payload
