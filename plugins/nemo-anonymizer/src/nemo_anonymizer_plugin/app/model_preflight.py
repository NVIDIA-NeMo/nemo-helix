# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Short-timeout reachability check for the models a preview is about to call."""

from __future__ import annotations

from dataclasses import dataclass, field

import anyio
import data_designer.config as dd
import httpx
from data_designer.config.models import ModelProvider as DDModelProvider

PREFLIGHT_TIMEOUT_SECONDS = 30.0
_PROVIDER_DOWN_STATUSES = frozenset({502, 503, 504})


@dataclass(frozen=True)
class ModelIssue:
    model: str
    provider: str
    reason: str


@dataclass(frozen=True)
class ModelCheckResult:
    unreachable: list[ModelIssue] = field(default_factory=list)
    slow: list[ModelIssue] = field(default_factory=list)


class _SlowResponse(Exception):
    pass


async def check_models(
    model_configs: list[dd.ModelConfig],
    providers: list[DDModelProvider],
    *,
    timeout_seconds: float = PREFLIGHT_TIMEOUT_SECONDS,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ModelCheckResult:
    providers_by_name = {provider.name: provider for provider in providers}
    targets = {
        (config.provider, config.model): providers_by_name[config.provider]
        for config in model_configs
        if config.provider in providers_by_name
    }
    result = ModelCheckResult()

    async with httpx.AsyncClient(timeout=timeout_seconds, transport=transport) as client:

        async def check(provider_name: str, model: str, provider: DDModelProvider) -> None:
            try:
                reason = await _probe(client, model, provider)
            except _SlowResponse:
                result.slow.append(
                    ModelIssue(
                        model=model, provider=provider_name, reason=f"no response within {timeout_seconds:g} seconds"
                    )
                )
                return
            if reason is not None:
                result.unreachable.append(ModelIssue(model=model, provider=provider_name, reason=reason))

        async with anyio.create_task_group() as tg:
            for (provider_name, model), provider in targets.items():
                tg.start_soon(check, provider_name, model, provider)

    result.unreachable.sort(key=_issue_order)
    result.slow.sort(key=_issue_order)
    return result


def _issue_order(issue: ModelIssue) -> tuple[str, str]:
    return issue.provider, issue.model


async def _probe(client: httpx.AsyncClient, model: str, provider: DDModelProvider) -> str | None:
    headers = dict(provider.extra_headers or {})
    if provider.api_key:
        headers["Authorization"] = f"Bearer {provider.api_key}"
    try:
        response = await client.post(
            f"{provider.endpoint.rstrip('/')}/chat/completions",
            headers=headers,
            json={"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1},
        )
    except httpx.TimeoutException as exc:
        raise _SlowResponse from exc
    except httpx.TransportError:
        return "the connection failed"
    if response.status_code in _PROVIDER_DOWN_STATUSES:
        return f"it returned HTTP {response.status_code}"
    return None


def describe_unreachable_models(unreachable: list[ModelIssue]) -> str:
    return (
        f"Can't reach the model provider ({_details(unreachable)}). Check that the provider's host is up and try again."
    )


def describe_slow_models(slow: list[ModelIssue]) -> str:
    return f"A test request got no quick answer ({_details(slow)}). Continuing, but the preview may be slow."


def _details(issues: list[ModelIssue]) -> str:
    return "; ".join(f"model {issue.model!r} on provider {issue.provider!r}: {issue.reason}" for issue in issues)
