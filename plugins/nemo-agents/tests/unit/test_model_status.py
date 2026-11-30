# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for resolving an agent deployment's model readiness."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from nemo_agents_plugin import model_status
from nemo_helix_plugin.agents.types import ModelReadiness
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.virtual_models.types import VirtualModelStatus

GATEWAY = "http://platform/apis/inference-gateway/v2/workspaces/default"


def _config(*models: str, base_url: str = f"{GATEWAY}/openai/-") -> dict[str, Any]:
    return {"models": {f"m{i}": {"model": model, "base_url": base_url} for i, model in enumerate(models)}}


def _error(error: type[NotFoundError | PermissionDeniedError], status: int) -> Exception:
    return error(httpx.Response(status, json={"detail": "x"}, request=httpx.Request("GET", "http://x")))


def _gateway_status(status: ModelReadiness, message: str | None = None) -> VirtualModelStatus:
    return VirtualModelStatus(
        virtual_model="default/llama",
        status=status,
        model_entity="default/llama",
        model_provider="default/nim",
        message=message,
    )


async def _resolve(config: dict[str, Any], gateway: VirtualModelStatus | Exception) -> tuple[Any, AsyncMock]:
    get_status = AsyncMock(
        side_effect=gateway if isinstance(gateway, Exception) else lambda **_: MagicMock(data=lambda: gateway)
    )
    with patch.object(
        model_status.AsyncVirtualModelsClient,
        "from_client",
        return_value=MagicMock(get_virtual_model_status=get_status),
    ):
        return await model_status.resolve_model_status(MagicMock(), config), get_status


@pytest.mark.asyncio
async def test_maps_the_gateway_status() -> None:
    result, get_status = await _resolve(_config("default/llama"), _gateway_status("ready"))

    get_status.assert_awaited_once_with(name="llama", workspace="default")
    assert result.ready is True
    assert result.data[0].model_dump() == {
        "model": "default/llama",
        "model_entity": "default/llama",
        "provider": "default/nim",
        "status": "ready",
        "message": "",
    }


@pytest.mark.asyncio
async def test_unavailable_blocks_readiness() -> None:
    result, _ = await _resolve(_config("default/llama"), _gateway_status("unavailable", "Provider is ERROR: 401"))

    assert result.ready is False
    assert (result.data[0].status, result.data[0].message) == ("unavailable", "Provider is ERROR: 401")


@pytest.mark.asyncio
async def test_unavailable_when_the_model_does_not_exist() -> None:
    result, _ = await _resolve(_config("default/missing"), _error(NotFoundError, 404))

    assert result.ready is False
    assert result.data[0].message == "Model 'default/missing' does not exist."


@pytest.mark.parametrize(
    ("gateway", "message"),
    [
        (_gateway_status("unknown", "Its request middleware decides which model serves it."), None),
        (_error(PermissionDeniedError, 403), "You can't read model 'default/llama'."),
    ],
)
@pytest.mark.asyncio
async def test_unknown_does_not_block_readiness(gateway: Any, message: str | None) -> None:
    result, _ = await _resolve(_config("default/llama"), gateway)

    assert result.ready is True
    assert result.data[0].status == "unknown"
    assert result.data[0].message == (message or gateway.message)


@pytest.mark.asyncio
async def test_skips_models_outside_the_gateway_and_dedupes() -> None:
    config = {
        "models": {
            "a": {"model": "default/llama", "base_url": f"{GATEWAY}/openai/-"},
            "b": {"model": "default/llama", "base_url": f"{GATEWAY}/openai/-"},
            "c": {"model": "gpt", "base_url": "https://api.openai.com/v1"},
        }
    }

    result, get_status = await _resolve(config, _gateway_status("ready"))

    assert [status.model for status in result.data] == ["default/llama"]
    get_status.assert_awaited_once()


@pytest.mark.asyncio
async def test_ready_with_no_gateway_models() -> None:
    result = await model_status.resolve_model_status(MagicMock(), {"llms": {}})

    assert result.ready is True
    assert result.data == []
