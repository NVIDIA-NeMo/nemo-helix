# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authenticate the driver as a Helix service through its Kubernetes service-account token."""

from __future__ import annotations

import asyncio
import math
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import jwt
from nemo_helix_plugin.client.tls import httpx_tls_config_from_env

TOKEN_EXCHANGE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
# Defensive bound on the projected token file, like the driver's other credential files.
MAX_SUBJECT_TOKEN_BYTES = 64 * 1024
# A token this close to expiry is not served after a failed refresh.
_EXPIRY_MARGIN_SECONDS = 30


class ServiceAccountExchangeError(ConnectionError):
    """The driver could not obtain its Helix access token; its Helix calls report UNAVAILABLE."""


@dataclass(frozen=True)
class _ExchangeSettings:
    token_path: str
    client_id: str
    audience: str | None
    scope: str | None


def _default_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=False, timeout=15, **httpx_tls_config_from_env())


def read_subject_token(path: Path) -> str:
    """Read the projected token, following the symlinks of a Kubernetes projected volume."""
    try:
        # O_NONBLOCK keeps a FIFO from blocking the open; it is refused below.
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        raise ServiceAccountExchangeError("Cannot open the service-account token file.") from None
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ServiceAccountExchangeError("The service-account token file must be a regular file.")
    with os.fdopen(descriptor, "rb") as file:
        value = file.read(MAX_SUBJECT_TOKEN_BYTES + 1)
    try:
        token = value.decode().strip() if len(value) <= MAX_SUBJECT_TOKEN_BYTES else ""
    except UnicodeDecodeError:
        token = ""
    if not token:
        raise ServiceAccountExchangeError("The service-account token file must hold a token of at most 64 KiB.")
    return token


def _is_direct_service_token(token: str) -> bool:
    """Whether Helix issued a service:<name> token of its own, with no delegated principal.

    The driver reads the token Helix just returned to it; Helix verifies the signature on use.
    """
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return False
    subject = claims.get("sub")
    return isinstance(subject, str) and subject.startswith("service:") and "act" not in claims


class ServiceAccountTokenProvider:
    """Exchange the gateway pod's service-account token at Helix for the driver's access token.

    Helix maps the service account to a service name (auth.oidc.workload.kubernetes_service_accounts)
    and returns a service:<name> access token. The token is reused until half its lifetime has passed,
    then exchanged again. Each exchange rereads the token file, because the kubelet rotates it. Requests
    go only to the driver's configured Helix URL; auth discovery supplies just the token path and client.
    """

    def __init__(
        self,
        path: Path,
        helix_url: str,
        *,
        http_client_factory: Callable[[], httpx.AsyncClient] = _default_http_client,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.helix_url = helix_url.rstrip("/")
        self.http_client_factory = http_client_factory
        self.clock = clock
        self._settings: _ExchangeSettings | None = None
        self._token: str | None = None
        self._refresh_at = 0.0
        self._usable_until = 0.0
        self._lock = asyncio.Lock()

    def set_http_client(self, http_client: httpx.AsyncClient) -> None:
        pass

    async def get_access_token_async(self) -> str:
        async with self._lock:
            if self._token is None or self.clock() >= self._refresh_at:
                try:
                    await self._exchange()
                except ServiceAccountExchangeError:
                    # Keep serving the current token through a Helix blip while it is still valid.
                    if self._token is None or self.clock() >= self._usable_until:
                        raise
            assert self._token is not None
            return self._token

    async def get_access_token_or_none_async(self) -> str:
        return await self.get_access_token_async()

    async def _exchange(self) -> None:
        subject_token = await asyncio.to_thread(read_subject_token, self.path)
        async with self.http_client_factory() as client:
            settings = await self._discover(client)
            form = {
                "grant_type": TOKEN_EXCHANGE_GRANT_TYPE,
                "client_id": settings.client_id,
                "subject_token": subject_token,
                "subject_token_type": JWT_TOKEN_TYPE,
                "requested_token_type": ACCESS_TOKEN_TYPE,
            }
            if settings.audience:
                form["audience"] = settings.audience
            if settings.scope:
                form["scope"] = settings.scope
            started = self.clock()
            payload = await self._request(client, "POST", settings.token_path, data=form)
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
            raise ServiceAccountExchangeError("Helix returned an unusable access token.")
        if not _is_direct_service_token(token):
            # An unmapped service account exchanges for a workload identity, which cannot run the driver.
            raise ServiceAccountExchangeError("Helix did not map this service account to a service name.")
        self._token = token
        self._refresh_at = started + expires_in / 2
        self._usable_until = started + expires_in - min(_EXPIRY_MARGIN_SECONDS, expires_in / 4)

    async def _discover(self, client: httpx.AsyncClient) -> _ExchangeSettings:
        if self._settings is None:
            oidc = (await self._request(client, "GET", "/apis/auth/discovery")).get("oidc")
            if not isinstance(oidc, dict) or oidc.get("workload_token_exchange_enabled") is not True:
                raise ServiceAccountExchangeError("Helix does not run workload token exchange.")
            endpoint = oidc.get("workload_token_endpoint")
            client_id = oidc.get("workload_client_id")
            if not isinstance(endpoint, str) or not isinstance(client_id, str) or not endpoint or not client_id:
                raise ServiceAccountExchangeError("Helix auth discovery is incomplete.")
            token_path = urlsplit(endpoint).path
            if not token_path.startswith("/"):
                # Requests join this path to helix_url; anything else could leave that host.
                raise ServiceAccountExchangeError("Helix advertised an invalid token endpoint.")
            audience = oidc.get("workload_audience")
            scope = oidc.get("workload_scope")
            self._settings = _ExchangeSettings(
                token_path=token_path,
                client_id=client_id,
                audience=audience if isinstance(audience, str) and audience else None,
                scope=scope if isinstance(scope, str) and scope else None,
            )
        return self._settings

    async def _request(
        self, client: httpx.AsyncClient, method: str, path: str, *, data: dict[str, str] | None = None
    ) -> dict[str, object]:
        try:
            response = await client.request(method, self.helix_url + path, data=data)
        except httpx.HTTPError:
            raise ServiceAccountExchangeError("Helix is unreachable.") from None
        if response.status_code != 200:
            raise ServiceAccountExchangeError(f"Helix answered HTTP {response.status_code}.")
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise ServiceAccountExchangeError("Helix returned invalid JSON.")
        return payload
