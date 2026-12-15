# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exchange a workload delegation proof for the creator's delegated Helix access token."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from nemo_helix_plugin.client.constants import DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE

from .tickets import RegistrationDenied

TOKEN_EXCHANGE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
REQUEST_TIMEOUT_SECONDS = 10


class DelegatedAccessUnavailable(ConnectionError):
    """Helix was unreachable or answered unexpectedly. The gateway may retry."""


@dataclass(frozen=True)
class DelegatedAccessToken:
    value: str
    expires_at: int


@dataclass(frozen=True)
class _ExchangeSettings:
    token_path: str
    client_id: str
    audience: str | None
    scope: str | None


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
        self.helix_url = helix_url.rstrip("/")
        self.http_client = http_client
        self.clock = clock
        self._settings: _ExchangeSettings | None = None

    async def _discover(self) -> _ExchangeSettings:
        if self._settings is not None:
            return self._settings
        oidc = _json_object(await self._request("GET", "/apis/auth/discovery")).get("oidc")
        if not isinstance(oidc, dict) or oidc.get("workload_token_exchange_enabled") is not True:
            raise RegistrationDenied("Helix does not run workload token exchange.")
        endpoint = oidc.get("workload_token_endpoint")
        client_id = oidc.get("workload_client_id")
        if not isinstance(endpoint, str) or not isinstance(client_id, str) or not client_id:
            raise DelegatedAccessUnavailable("Helix auth discovery is incomplete.")
        token_path = urlsplit(endpoint).path
        if not token_path.startswith("/"):
            # The path is joined to helix_url; anything else could leave that host.
            raise DelegatedAccessUnavailable("Helix advertised an invalid token endpoint.")
        audience = oidc.get("workload_audience")
        scope = oidc.get("workload_scope")
        self._settings = _ExchangeSettings(
            token_path=token_path,
            client_id=client_id,
            audience=audience if isinstance(audience, str) and audience else None,
            scope=scope if isinstance(scope, str) and scope else None,
        )
        return self._settings

    async def require_available(self) -> None:
        """Confirm that Helix advertises workload token exchange, without using a proof."""
        await self._discover()

    async def access_token(self, proof: str) -> DelegatedAccessToken:
        settings = await self._discover()
        form = {
            "grant_type": TOKEN_EXCHANGE_GRANT_TYPE,
            "client_id": settings.client_id,
            "subject_token": proof,
            "subject_token_type": DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE,
            "requested_token_type": ACCESS_TOKEN_TYPE,
        }
        if settings.audience:
            form["audience"] = settings.audience
        if settings.scope:
            form["scope"] = settings.scope
        # Count the lifetime from before the request so latency never extends it.
        started = int(self.clock())
        payload = _json_object(await self._request("POST", settings.token_path, data=form, refused={400, 401, 403}))
        token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if (
            not isinstance(token, str)
            or not token
            or isinstance(expires_in, bool)
            or not isinstance(expires_in, int | float)
            or not math.isfinite(expires_in)
            or expires_in <= 0
        ):
            raise DelegatedAccessUnavailable("Helix returned an unusable access token.")
        return DelegatedAccessToken(value=token, expires_at=started + int(expires_in))

    async def _request(
        self, method: str, path: str, *, data: dict[str, str] | None = None, refused: set[int] | None = None
    ) -> httpx.Response:
        try:
            response = await self.http_client.request(
                method, self.helix_url + path, data=data, timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False
            )
        except httpx.HTTPError:
            # httpx errors can echo the request; keep only a constant reason.
            raise DelegatedAccessUnavailable("Helix is unreachable.") from None
        if response.status_code in (refused or set()):
            raise RegistrationDenied("The workload delegation is not active.")
        if response.status_code != 200:
            raise DelegatedAccessUnavailable(f"Helix answered HTTP {response.status_code}.")
        return response


def _json_object(response: httpx.Response) -> dict[str, object]:
    try:
        payload = response.json()
    except ValueError:
        raise DelegatedAccessUnavailable("Helix returned invalid JSON.") from None
    if not isinstance(payload, dict):
        raise DelegatedAccessUnavailable("Helix returned invalid JSON.")
    return payload
