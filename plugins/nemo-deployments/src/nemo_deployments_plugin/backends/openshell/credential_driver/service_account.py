# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authenticate the driver as a Helix service through its Kubernetes service-account token."""

from __future__ import annotations

import asyncio
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import jwt
from nemo_helix_plugin.auth.client import AsyncAuthenticationClient
from nemo_helix_plugin.auth.types import WorkloadExchangeSettings
from nemo_helix_plugin.client.constants import JWT_WORKLOAD_SUBJECT_TOKEN_TYPE
from nemo_helix_plugin.client.oidc import WorkloadTokenExchangeError
from nemo_helix_plugin.client.tls import httpx_tls_config_from_env

# Defensive bound on the projected token file, like the driver's other credential files.
MAX_SUBJECT_TOKEN_BYTES = 64 * 1024
# A token this close to expiry is not served after a failed refresh.
_EXPIRY_MARGIN_SECONDS = 30
# Refresh shares the driver's 15-second deadline with the subsequent Secrets request.
_REFRESH_TIMEOUT_SECONDS = 5
_REFRESH_RETRY_SECONDS = 5


class ServiceAccountExchangeError(ConnectionError):
    """The driver could not obtain its Helix access token; its Helix calls report UNAVAILABLE."""


def _default_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(**httpx_tls_config_from_env())


def read_subject_token(path: Path) -> str:
    """Read the projected token, following the symlinks of a Kubernetes projected volume."""
    try:
        # O_NONBLOCK keeps a FIFO from blocking the open; it is refused below.
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        raise ServiceAccountExchangeError("Cannot open the service-account token file.") from None
    try:
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ServiceAccountExchangeError("The service-account token file must be a regular file.")
            with open(descriptor, "rb", closefd=False) as file:
                value = file.read(MAX_SUBJECT_TOKEN_BYTES + 1)
        finally:
            os.close(descriptor)
    except ServiceAccountExchangeError:
        raise
    except OSError:
        raise ServiceAccountExchangeError("Cannot read the service-account token file.") from None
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
        self.http_client_factory = http_client_factory
        self.clock = clock
        self._helix_url = helix_url
        self._settings: WorkloadExchangeSettings | None = None
        self._token: str | None = None
        self._refresh_at = 0.0
        self._usable_until = 0.0
        self._lock = asyncio.Lock()

    async def get_access_token_async(self) -> str:
        async with self._lock:
            now = self.clock()
            if self._token is None:
                await self._exchange()
            elif now >= self._refresh_at:
                try:
                    async with asyncio.timeout(_REFRESH_TIMEOUT_SECONDS):
                        await self._exchange()
                except (ServiceAccountExchangeError, TimeoutError) as exc:
                    now = self.clock()
                    # Share the retry delay even when the cached token is no longer usable.
                    self._refresh_at = now + _REFRESH_RETRY_SECONDS
                    if now >= self._usable_until:
                        if isinstance(exc, TimeoutError):
                            raise ServiceAccountExchangeError("Helix service token refresh timed out.") from None
                        raise
            elif now >= self._usable_until:
                raise ServiceAccountExchangeError("Helix service token refresh is waiting to retry.")
            assert self._token is not None
            return self._token

    async def _exchange(self) -> None:
        subject_token = await asyncio.to_thread(read_subject_token, self.path)
        async with self.http_client_factory() as http_client:
            client = AsyncAuthenticationClient(base_url=self._helix_url, http_client=http_client, timeout=15)
            try:
                if self._settings is None:
                    self._settings = await client.discover_workload_exchange()
                    if self._settings is None:
                        raise ServiceAccountExchangeError("Helix does not run workload token exchange.")
                started = self.clock()
                token = await client.exchange_token(
                    self._settings, subject_token=subject_token, subject_token_type=JWT_WORKLOAD_SUBJECT_TOKEN_TYPE
                )
            except WorkloadTokenExchangeError as exc:
                raise ServiceAccountExchangeError(str(exc)) from None
        if not _is_direct_service_token(token.access_token):
            raise ServiceAccountExchangeError("Helix did not map this service account to a service name.")
        self._token = token.access_token
        self._refresh_at = started + token.expires_in / 2
        self._usable_until = started + token.expires_in - min(_EXPIRY_MARGIN_SECONDS, token.expires_in / 4)
