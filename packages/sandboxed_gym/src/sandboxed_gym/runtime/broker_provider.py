# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeMo Gym provider for the evaluator's per-job episode broker.

Only the job host and its component processes load this module. Borrowers receive
an opaque episode ID and use their own process's broker connection.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from nemo_gym.sandbox.providers.base import (
    SandboxExecResult,
    SandboxHandle,
    SandboxResources,
    SandboxSpec,
    SandboxStatus,
)

from sandboxed_gym.wire import (
    BROKER_AUTH_HEADER,
    BROKER_PROTOCOL_VERSION,
    BROKER_TOKEN_ENV,
    BROKER_URL_ENV,
    BrokerHealthResponse,
    EpisodeCreateRequest,
    EpisodeCreateResponse,
    EpisodeExecRequest,
    EpisodeExecResponse,
    EpisodeFileDownloadResponse,
    EpisodeFileUploadRequest,
    EpisodeResources,
    EpisodeStatusResponse,
    validate_absolute_path,
)


def _transport() -> httpx.AsyncHTTPTransport:
    return httpx.AsyncHTTPTransport(retries=0, trust_env=False)


def _episode_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"ep_[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid broker episode ID")
    return value


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class HelixBrokerProvider:
    """Create and reconnect to episodes without giving Gym an OpenSandbox credential."""

    name = "helix_broker"

    def __init__(self) -> None:
        url, token = os.environ.get(BROKER_URL_ENV), os.environ.get(BROKER_TOKEN_ENV)
        if not url or not token:
            raise RuntimeError("Gym requires a configured Helix episode broker")
        self._client = httpx.AsyncClient(
            base_url=url,
            headers={BROKER_AUTH_HEADER: token},
            timeout=60,
            trust_env=False,
            follow_redirects=False,
            transport=_transport(),
        )
        self._job_id: str | None = None

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        response = await self._client.request(method, path, **kwargs)
        return response.raise_for_status()

    async def _job(self) -> str:
        if self._job_id is None:
            response = await self._request("GET", "/health")
            health = BrokerHealthResponse.model_validate(response.json())
            if (
                "protocol_version" not in health.model_fields_set
                or health.protocol_version != BROKER_PROTOCOL_VERSION
                or health.status != "ok"
            ):
                raise RuntimeError("Incompatible or unavailable Helix episode broker")
            self._job_id = health.job_id
        return self._job_id

    async def create(self, spec: SandboxSpec) -> SandboxHandle:
        if spec.provider_options or spec.sidecars or spec.ports:
            raise ValueError("Helix broker rejects provider options, sidecars and exposed ports")
        if not spec.image or not isinstance(spec.resources, SandboxResources):
            raise ValueError("Expected an approved image and typed sandbox resources")
        # Gym uploads spec.files itself once create returns, so sending them here would write each twice.
        # Only their paths are checked, before a sandbox exists.
        for path in spec.files:
            validate_absolute_path(path)
        request = EpisodeCreateRequest(
            image=spec.image,
            ttl_s=spec.ttl_s,
            ready_timeout_s=spec.ready_timeout_s,
            workdir=spec.workdir,
            env=spec.env,
            metadata=spec.metadata,
            entrypoint=spec.entrypoint,
            resources=EpisodeResources.model_validate(spec.resources, from_attributes=True),
        )
        job = await self._job()
        response = await self._request(
            "POST", "/episodes", json=request.model_dump(mode="json"), timeout=(spec.ready_timeout_s or 300) + 60
        )
        episode_id = _episode_id(EpisodeCreateResponse.model_validate(response.json()).episode_id)
        return SandboxHandle(sandbox_id=episode_id, provider_name=self.name, raw=job)

    async def serialize_handle(self, handle: SandboxHandle, *, scope: str | None = None) -> dict[str, Any]:
        """Share identity only. The broker authenticates every operation."""
        # DeepSWE reads sandbox_id from the serialized descriptor before lending it to Codex.
        return {"sandbox_id": _episode_id(handle.sandbox_id), "job_id": handle.raw}

    async def connect(self, descriptor: Mapping[str, Any]) -> SandboxHandle:
        job = await self._job()
        if descriptor.get("job_id") != job:
            raise ValueError("Episode descriptor belongs to another job")
        handle = SandboxHandle(sandbox_id=_episode_id(descriptor.get("sandbox_id")), provider_name=self.name, raw=job)
        if await self.status(handle) != SandboxStatus.RUNNING:
            raise RuntimeError("Broker episode is no longer running")
        return handle

    async def exec(
        self,
        handle: SandboxHandle,
        command: str,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_s: int | float | None = None,
        user: str | int | None = None,
    ) -> SandboxExecResult:
        request = EpisodeExecRequest(command=command, cwd=cwd, env=env, user=user, timeout_s=timeout_s)
        response = await self._request(
            "POST",
            f"/episodes/{_episode_id(handle.sandbox_id)}/exec",
            json=request.model_dump(mode="json"),
            timeout=(timeout_s or 180) + 60,
        )
        return SandboxExecResult(**EpisodeExecResponse.model_validate(response.json()).model_dump())

    async def upload_file(self, handle: SandboxHandle, source_path: Path, target_path: str) -> None:
        if (
            "DEEPSWE_CODEX_RUNTIME" in os.environ
            and source_path.name == "runtime.tar.gz"
            and target_path.startswith("/tmp/nemo-gym-deepswe/.runtime-")
        ):
            from sandboxed_gym.runtime.codex_runtime import transfer

            await transfer(source_path, target_path, put=partial(self._put, handle), execute=partial(self.exec, handle))
            return
        await self._put(handle, target_path, await asyncio.to_thread(source_path.read_bytes))

    async def _put(self, handle: SandboxHandle, target_path: str, data: bytes) -> None:
        request = EpisodeFileUploadRequest(path=target_path, content_b64=_encode(data))
        # A buffered httpx request can keep the encoded part alive with the
        # response until cyclic GC runs. Release it as soon as the stream drains.
        body = request.model_dump_json().encode()

        async def content():
            yield body

        await self._request(
            "PUT",
            f"/episodes/{_episode_id(handle.sandbox_id)}/files",
            headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
            content=content(),
        )

    async def download_file(self, handle: SandboxHandle, source_path: str, target_path: Path) -> None:
        response = await self._request(
            "GET", f"/episodes/{_episode_id(handle.sandbox_id)}/files", params={"path": source_path}
        )
        data = EpisodeFileDownloadResponse.model_validate(response.json())
        await asyncio.to_thread(target_path.write_bytes, base64.b64decode(data.content_b64, validate=True))

    async def status(self, handle: SandboxHandle) -> SandboxStatus:
        response = await self._request("GET", f"/episodes/{_episode_id(handle.sandbox_id)}")
        return SandboxStatus(EpisodeStatusResponse.model_validate(response.json()).status.value)

    async def close(self, handle: SandboxHandle) -> None:
        await self._request("DELETE", f"/episodes/{_episode_id(handle.sandbox_id)}")

    async def aclose(self) -> None:
        await self._client.aclose()
