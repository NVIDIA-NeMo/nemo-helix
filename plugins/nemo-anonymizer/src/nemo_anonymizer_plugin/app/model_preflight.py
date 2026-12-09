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
    warnings: list[ModelIssue] = field(default_factory=list)


@dataclass(frozen=True)
class _ProbeFailure:
    reason: str
    fatal: bool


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
            failure = _no_response(timeout_seconds)
            with anyio.move_on_after(timeout_seconds):
                failure = await _probe(client, model, provider, timeout_seconds)
            if failure is None:
                return
            issue = ModelIssue(model=model, provider=provider_name, reason=failure.reason)
            if failure.fatal:
                result.unreachable.append(issue)
            else:
                result.warnings.append(issue)

        async with anyio.create_task_group() as tg:
            for (provider_name, model), provider in targets.items():
                tg.start_soon(check, provider_name, model, provider)

    result.unreachable.sort(key=_issue_order)
    result.warnings.sort(key=_issue_order)
    return result


def _no_response(timeout_seconds: float) -> _ProbeFailure:
    return _ProbeFailure(reason=f"no response within {timeout_seconds:g} seconds", fatal=False)


def _issue_order(issue: ModelIssue) -> tuple[str, str]:
    return issue.provider, issue.model


async def _probe(
    client: httpx.AsyncClient, model: str, provider: DDModelProvider, timeout_seconds: float
) -> _ProbeFailure | None:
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
        return _no_response(timeout_seconds)
    except httpx.TransportError:
        return _ProbeFailure(reason="the connection failed", fatal=True)
    if response.status_code in _PROVIDER_DOWN_STATUSES:
        return _ProbeFailure(reason=f"it returned HTTP {response.status_code}", fatal=True)
    if response.status_code == httpx.codes.TOO_MANY_REQUESTS:
        return _ProbeFailure(reason="it is rate limiting requests (HTTP 429)", fatal=False)
    return None


def describe_unreachable_models(unreachable: list[ModelIssue]) -> str:
    return (
        f"Can't reach the model provider ({_details(unreachable)}). Check that the provider's host is up and try again."
    )


def describe_model_warnings(warnings: list[ModelIssue]) -> str:
    return (
        f"A test request didn't get a normal answer ({_details(warnings)}). "
        "Continuing, but the preview may be slow or fail."
    )


def _details(issues: list[ModelIssue]) -> str:
    return "; ".join(f"model {issue.model!r} on provider {issue.provider!r}: {issue.reason}" for issue in issues)
