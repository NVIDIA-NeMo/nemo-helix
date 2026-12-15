# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exchange a workload delegation proof for the creator's delegated Helix access token."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
from nemo_helix_plugin.client.constants import DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE

from .exchange import ExchangeDisabled, ExchangeRefused, WorkloadExchange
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
        self.http_client = http_client
        self._exchange = WorkloadExchange(helix_url, timeout=REQUEST_TIMEOUT_SECONDS, clock=clock)

    async def require_available(self) -> None:
        """Confirm that Helix advertises workload token exchange, without using a proof."""
        try:
            await self._exchange.discover(self.http_client)
        except ExchangeDisabled as exc:
            raise RegistrationDenied(str(exc)) from None

    async def access_token(self, proof: str) -> DelegatedAccessToken:
        try:
            result = await self._exchange.exchange(
                self.http_client, proof, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE
            )
        except ExchangeDisabled as exc:
            raise RegistrationDenied(str(exc)) from None
        except ExchangeRefused:
            raise RegistrationDenied("The workload delegation is not active.") from None
        return DelegatedAccessToken(value=result.value, expires_at=int(result.started) + int(result.expires_in))
