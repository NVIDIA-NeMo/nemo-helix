# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Minimal async client for the Run:ai control-plane REST API."""

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
from nemo_deployments_plugin.backends.runai import models as m
from pydantic import BaseModel


class RunaiApiError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Run:ai API returned {status_code}: {message}")
        self.status_code = status_code


def _check(response: httpx.Response) -> httpx.Response:
    if not response.is_success:
        raise RunaiApiError(response.status_code, response.text[:300])
    return response


class RunaiClient:
    """Authenticates as a service account (token cached, refreshed once on 401)."""

    def __init__(
        self,
        base_url: str,
        credentials: Callable[[], Awaitable[tuple[str, str]]],
        verify: bool | str = True,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._credentials = credentials  # Read on every token request, so rotated credentials are picked up.
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), verify=verify, timeout=30, transport=transport)
        self._token = ""
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def token(self, min_ttl: float = 60) -> tuple[str, float]:
        """A service-account token with at least `min_ttl` seconds left, and its expiry (`time.monotonic()`)."""
        token = await self._bearer(min_ttl=min_ttl)
        return token, self._expires_at

    async def _bearer(self, *, force: bool = False, min_ttl: float = 60) -> str:
        async with self._lock:
            if force or time.monotonic() >= self._expires_at - min_ttl:
                client_id, client_secret = await self._credentials()
                body = {"grantType": "client_credentials", "clientID": client_id, "clientSecret": client_secret}
                token = m.Token.model_validate(_check(await self._http.post("/api/v1/token", json=body)).json())
                self._token = token.access_token
                self._expires_at = time.monotonic() + token.expires_in
            return self._token

    async def _request(
        self, method: str, path: str, *, params: dict[str, str | int] | None = None, json: dict[str, Any] | None = None
    ) -> httpx.Response:
        for force in (False, True):
            headers = {"Authorization": f"Bearer {await self._bearer(force=force)}"}
            response = await self._http.request(method, path, headers=headers, params=params, json=json)
            if response.status_code != 401:
                break
        return response

    async def _pages[T: BaseModel](
        self, path: str, page_type: type[m.Page[T]], params: dict[str, str]
    ) -> AsyncIterator[T]:
        """Items of a list endpoint, following the `next` offset."""
        offset: int | None = 0
        while offset is not None:
            response = _check(await self._request("GET", path, params={**params, "offset": offset}))
            page = page_type.model_validate(response.json())
            for item in page.items:
                yield item
            offset = page.next

    async def get_project(self, name: str, cluster_id: str) -> m.Project:
        """The project record, with its `id` and `status.namespace`. Names are unique per cluster only."""
        params = {"filterBy": f"name=={name},clusterId=={cluster_id}"}
        async for project in self._pages("/api/v1/org-unit/projects", m.Page[m.Project], params):
            if project.name == name and project.cluster_id == cluster_id:
                return project
        raise RunaiApiError(404, f"project '{name}' not found in cluster '{cluster_id}'")

    async def find_inference(self, *, name: str, project_id: str) -> m.Workload | None:
        async for workload in self._pages("/api/v1/workloads", m.Page[m.Workload], {"filterBy": f"name=={name}"}):
            if (workload.name, workload.type, workload.project_id) == (name, "Inference", project_id):
                return workload
        return None

    async def get_inference_labels(self, workload_id: str) -> dict[str, str]:
        response = _check(await self._request("GET", f"/api/v1/workloads/inferences/{workload_id}"))
        return {label.name: label.value for label in m.InferenceDetail.model_validate(response.json()).labels}

    async def create_inference(self, request: m.CreateInference) -> None:
        _check(await self._request("POST", "/api/v1/workloads/inferences", json=m.dump(request)))

    async def delete_inference(self, workload_id: str) -> None:
        response = await self._request("DELETE", f"/api/v1/workloads/inferences/{workload_id}")
        if response.status_code != 404:
            _check(response)
