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
from nemo_helix_plugin.client.constants import JWT_WORKLOAD_SUBJECT_TOKEN_TYPE
from nemo_helix_plugin.client.tls import httpx_tls_config_from_env

from .exchange import ExchangeUnavailable, WorkloadExchange

# Defensive bound on the projected token file, like the driver's other credential files.
MAX_SUBJECT_TOKEN_BYTES = 64 * 1024
# A token this close to expiry is not served after a failed refresh.
_EXPIRY_MARGIN_SECONDS = 30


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
        self.http_client_factory = http_client_factory
        self.clock = clock
        self._workload_exchange = WorkloadExchange(helix_url, timeout=15, clock=clock)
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
            try:
                result = await self._workload_exchange.exchange(
                    client, subject_token, subject_token_type=JWT_WORKLOAD_SUBJECT_TOKEN_TYPE
                )
            except ExchangeUnavailable as exc:
                raise ServiceAccountExchangeError(str(exc)) from None
        if not _is_direct_service_token(result.value):
            raise ServiceAccountExchangeError("Helix did not map this service account to a service name.")
        self._token = result.value
        self._refresh_at = result.started + result.expires_in / 2
        self._usable_until = result.started + result.expires_in - min(_EXPIRY_MARGIN_SECONDS, result.expires_in / 4)
