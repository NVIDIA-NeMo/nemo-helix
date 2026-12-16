# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exchange a workload delegation proof for the creator's delegated Helix access token."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
from nemo_helix_plugin.auth.client import AsyncAuthenticationClient, WorkloadTokenExchangeRefused
from nemo_helix_plugin.auth.types import WorkloadExchangeSettings
from nemo_helix_plugin.client.constants import DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE
from nemo_helix_plugin.client.oidc import WorkloadTokenExchangeError

from .tickets import RegistrationDenied

REQUEST_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class DelegatedAccessToken:
    value: str = field(repr=False)
    expires_at: int


class DelegatedAccessExchange:
    """Mint the access token a workload proof binding injects into Helix requests.

    This is the RFC 8693 exchange a Docker workload performs for itself, run by
    the driver so the proof never enters the sandbox. Requests carry no driver
    credential: the proof is the only authority, and Helix refuses it once the
    delegation is deleted or expired. The token endpoint path comes from auth
    discovery, but every request goes to the driver's configured Helix URL.
    """

    def __init__(
        self, helix_url: str, http_client: httpx.AsyncClient, *, clock: Callable[[], float] = time.time
    ) -> None:
        self._client = AsyncAuthenticationClient(
            base_url=helix_url, http_client=http_client, timeout=REQUEST_TIMEOUT_SECONDS
        )
        self._settings: WorkloadExchangeSettings | None = None
        self._clock = clock

    async def require_available(self) -> WorkloadExchangeSettings:
        """Check availability without presenting a proof. Cache only successful discovery."""
        if self._settings is None:
            try:
                settings = await self._client.discover_workload_exchange()
            except WorkloadTokenExchangeError as exc:
                raise ConnectionError(str(exc)) from None
            if settings is None:
                raise RegistrationDenied("Helix does not run workload token exchange.")
            self._settings = settings
        return self._settings

    async def access_token(self, proof: str) -> DelegatedAccessToken:
        settings = await self.require_available()
        started = self._clock()
        try:
            token = await self._client.exchange_token(
                settings, subject_token=proof, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE
            )
        except WorkloadTokenExchangeRefused:
            raise RegistrationDenied("The workload delegation is not active.") from None
        except WorkloadTokenExchangeError as exc:
            raise ConnectionError(str(exc)) from None
        return DelegatedAccessToken(value=token.access_token, expires_at=int(started) + int(token.expires_in))
