# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import httpx
from nemo_helix_plugin.auth import endpoints
from nemo_helix_plugin.auth.types import WorkloadExchangeSettings, WorkloadTokenResponse
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.method import method
from nemo_helix_plugin.client.oidc import WorkloadTokenExchangeError, workload_token_exchange_form


class WorkloadTokenExchangeRefused(WorkloadTokenExchangeError):
    """The token endpoint rejected the subject rather than failing to serve the request."""


class _AuthenticationMethods:
    authenticate_bearer_token_get = method(endpoints.authenticate_bearer_token_get)
    authenticate_bearer_token_post = method(endpoints.authenticate_bearer_token_post)


class AuthenticationClient(_AuthenticationMethods, NemoClient):
    """Sync client for direct bearer-token authentication checks."""


class AsyncAuthenticationClient(_AuthenticationMethods, AsyncNemoClient):
    """Async client for bearer-token checks and workload token exchange."""

    async def discover_workload_exchange(self) -> WorkloadExchangeSettings | None:
        """Return the workload grant settings, or None when exchange isn't advertised."""
        payload = await self._workload_request("GET", "/apis/auth/discovery")
        oidc = payload.get("oidc")
        if not isinstance(oidc, dict) or oidc.get("workload_token_exchange_enabled") is not True:
            return None
        try:
            return WorkloadExchangeSettings.model_validate(oidc)
        except ValueError:
            raise WorkloadTokenExchangeError("Helix auth discovery is incomplete or invalid.") from None

    async def exchange_token(
        self, settings: WorkloadExchangeSettings, *, subject_token: str, subject_token_type: str
    ) -> WorkloadTokenResponse:
        """Exchange a workload proof without sending the caller's credentials or caching the result."""
        form = workload_token_exchange_form(
            client_id=settings.client_id,
            subject_token=subject_token,
            subject_token_type=subject_token_type,
            audience=settings.audience,
            scope=settings.scope,
        )
        payload = await self._workload_request("POST", settings.token_path, data=form)
        try:
            return WorkloadTokenResponse.model_validate(payload)
        except ValueError:
            raise WorkloadTokenExchangeError("Helix returned an unusable access token.") from None

    async def _workload_request(
        self, method: str, path: str, *, data: dict[str, str] | None = None
    ) -> dict[str, object]:
        # Bootstrap requests must not resolve the caller's token (which may itself need
        # exchange). A fresh Request also skips transport headers, cookies and query defaults.
        raw_url = self.base_url + path
        try:
            url = self.nemo_client_runtime.resolve_url(raw_url)
            request = httpx.Request(method, url, data=data)
            if not self.is_platform_url(str(request.url)):
                raise WorkloadTokenExchangeError("Workload exchange must stay on the configured Helix origin.")
            self.nemo_client_runtime.require_authorization_endpoint(
                raw_url=raw_url, resolved_url=str(request.url), purpose="Workload exchange"
            )
        except (httpx.InvalidURL, ValueError):
            raise WorkloadTokenExchangeError("Invalid or insecure workload endpoint.") from None
        if self._timeout is not None:
            request.extensions["timeout"] = httpx.Timeout(self._timeout).as_dict()
        try:
            response = await self.http_client.send(request, auth=None, follow_redirects=False)
        except (httpx.HTTPError, httpx.InvalidURL):
            raise WorkloadTokenExchangeError("Helix is unreachable.") from None
        # Never echo a request or error body that might contain the proof.
        if method == "POST" and response.status_code in (400, 401, 403):
            raise WorkloadTokenExchangeRefused(f"Helix answered HTTP {response.status_code}.")
        if response.status_code != 200:
            raise WorkloadTokenExchangeError(f"Helix answered HTTP {response.status_code}.")
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise WorkloadTokenExchangeError("Helix returned invalid JSON.")
        return payload
