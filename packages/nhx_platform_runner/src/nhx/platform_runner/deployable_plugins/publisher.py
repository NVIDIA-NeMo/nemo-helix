# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bounded manifest download from an operator-approved publisher origin."""

import asyncio
import ssl
from typing import ClassVar
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from nemo_helix_plugin.client.tls import client_certificate_authority_from_env
from nemo_helix_plugin.config import NemoConfig
from nemo_helix_plugin.deployable_plugins.declarations import validate_remote_url
from nemo_helix_plugin.deployable_plugins.management import ManifestSource
from nemo_helix_plugin.deployable_plugins.manifest import MAX_MANIFEST_BYTES
from pydantic import Field, field_validator


class PluginsConfig(NemoConfig):
    plugin_name: ClassVar[str] = "plugins"
    plugin_description: ClassVar[str] = "Deployable plugin registry"
    docker_executor: str | None = Field(
        default=None,
        description="Named host-local Docker executor for explicit --deploy requests. Unset keeps registration metadata-only.",
    )
    manifest_origins: list[str] = Field(
        default_factory=list,
        max_length=64,
        description="Trusted manifest publisher origins (HTTPS, or explicit loopback HTTP for development). Empty disables manifest downloads.",
    )

    @field_validator("manifest_origins")
    @classmethod
    def origins_only(cls, origins: list[str]) -> list[str]:
        for origin in origins:
            validate_remote_url(origin)
            if urlsplit(origin).path not in ("", "/"):
                raise ValueError("Configure a publisher origin, not a path")
        return origins


async def fetch_manifest(source: ManifestSource) -> bytes:
    try:
        url = httpx.URL(source.url)
    except httpx.InvalidURL:
        raise HTTPException(422, "Invalid publisher URL") from None
    origin = url.copy_with(path="/", query=None, fragment=None)
    if origin not in {httpx.URL(o).copy_with(path="/") for o in PluginsConfig.get().manifest_origins}:
        raise HTTPException(403, "Manifest publisher origin is not configured")
    try:
        async with (
            asyncio.timeout(15),
            httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                verify=ssl.create_default_context(cafile=client_certificate_authority_from_env()),
            ) as client,
        ):
            async with client.stream("GET", url, headers={"accept-encoding": "identity"}) as response:
                if (
                    response.status_code != 200
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                ):
                    raise HTTPException(502, "Manifest publisher must return an uncompressed HTTP 200 response")
                data = bytearray()
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > MAX_MANIFEST_BYTES:
                        raise HTTPException(413, "Manifest exceeds its size limit")
                    data.extend(chunk)
                return bytes(data)
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise HTTPException(504, "Manifest publisher timed out") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Manifest download failed") from exc
