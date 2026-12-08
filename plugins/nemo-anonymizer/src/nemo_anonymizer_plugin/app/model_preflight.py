# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Short-timeout reachability check for the models a preview is about to call."""

from __future__ import annotations

from dataclasses import dataclass

import anyio
import data_designer.config as dd
import httpx
from data_designer.config.models import ModelProvider as DDModelProvider

PREFLIGHT_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class UnreachableModel:
    model: str
    provider: str
    reason: str


async def find_unreachable_models(
    model_configs: list[dd.ModelConfig],
    providers: list[DDModelProvider],
    *,
    timeout_seconds: float = PREFLIGHT_TIMEOUT_SECONDS,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[UnreachableModel]:
    providers_by_name = {provider.name: provider for provider in providers}
    targets = {
        (config.provider, config.model): providers_by_name[config.provider]
        for config in model_configs
        if config.provider in providers_by_name
    }
    unreachable: list[UnreachableModel] = []

    async with httpx.AsyncClient(timeout=timeout_seconds, transport=transport) as client:

        async def check(provider_name: str, model: str, provider: DDModelProvider) -> None:
            reason = await _probe(client, model, provider, timeout_seconds)
            if reason is not None:
                unreachable.append(UnreachableModel(model=model, provider=provider_name, reason=reason))

        async with anyio.create_task_group() as tg:
            for (provider_name, model), provider in targets.items():
                tg.start_soon(check, provider_name, model, provider)

    return sorted(unreachable, key=lambda item: (item.provider, item.model))


async def _probe(
    client: httpx.AsyncClient,
    model: str,
    provider: DDModelProvider,
    timeout_seconds: float,
) -> str | None:
    headers = dict(provider.extra_headers or {})
    if provider.api_key:
        headers["Authorization"] = f"Bearer {provider.api_key}"
    try:
        response = await client.post(
            f"{provider.endpoint.rstrip('/')}/chat/completions",
            headers=headers,
            json={"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1},
        )
    except httpx.TimeoutException:
        return f"no response within {timeout_seconds:g} seconds"
    except httpx.TransportError:
        return "the connection failed"
    if response.status_code >= 500:
        return f"it returned HTTP {response.status_code}"
    return None


def describe_unreachable_models(unreachable: list[UnreachableModel]) -> str:
    details = "; ".join(f"model {item.model!r} on provider {item.provider!r}: {item.reason}" for item in unreachable)
    return f"Can't reach the model provider ({details}). Check that the provider's host is up and try again."
