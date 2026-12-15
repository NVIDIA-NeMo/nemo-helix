# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The credential driver's workload exchange. Cache discovery, never the caller's credentials."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
from nemo_helix_plugin.auth.client import AsyncAuthenticationClient, WorkloadTokenExchangeRefused
from nemo_helix_plugin.auth.types import WorkloadExchangeSettings
from nemo_helix_plugin.client.oidc import WorkloadTokenExchangeError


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


class WorkloadExchange:
    """Cache discovery across transport lifetimes, not across Helix installations."""

    def __init__(self, helix_url: str, *, timeout: float, clock: Callable[[], float]) -> None:
        self.helix_url = helix_url
        self.timeout = timeout
        self.clock = clock
        self._settings: WorkloadExchangeSettings | None = None

    def _client(self, http_client: httpx.AsyncClient) -> AsyncAuthenticationClient:
        return AsyncAuthenticationClient(base_url=self.helix_url, http_client=http_client, timeout=self.timeout)

    async def discover(self, client: httpx.AsyncClient) -> WorkloadExchangeSettings:
        if self._settings is None:
            try:
                settings = await self._client(client).discover_workload_exchange()
            except WorkloadTokenExchangeError as exc:
                raise ExchangeUnavailable(str(exc)) from None
            if settings is None:
                raise ExchangeDisabled("Helix does not run workload token exchange.")
            self._settings = settings
        return self._settings

    async def exchange(self, client: httpx.AsyncClient, subject: str, *, subject_token_type: str) -> ExchangedToken:
        settings = await self.discover(client)
        # Count the lifetime from before the request so latency never extends it.
        started = self.clock()
        try:
            token = await self._client(client).exchange_token(
                settings, subject_token=subject, subject_token_type=subject_token_type
            )
        except WorkloadTokenExchangeRefused as exc:
            raise ExchangeRefused(str(exc)) from None
        except WorkloadTokenExchangeError as exc:
            raise ExchangeUnavailable(str(exc)) from None
        return ExchangedToken(token.access_token, started, token.expires_in)
