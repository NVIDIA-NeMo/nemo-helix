# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import HTTPException, Request
from nemo_helix_plugin.inference_middleware_models import VirtualModel
from nemo_helix_plugin.models.types import ModelMetadata, ModelReasoning, ReasoningBudget, SystemPromptSwitch
from nhx.core.inference_gateway.api.middleware_registry import MiddlewareRegistry
from nhx.core.inference_gateway.api.model_cache import ModelCache
from nhx.core.inference_gateway.api.proxy import virtual_model_proxy
from nhx.core.inference_gateway.api.reasoning import REASONING_NOTES_HEADER, translate_reasoning

WORKSPACE = "e2e-test"
ENTITY_NAME = "meta_llama-3.2-1b-instruct"
TOGGLE_METADATA = ModelMetadata(
    reasoning=ModelReasoning(thinking_toggle="enable_thinking"), sources=["reasoning-table"]
)


USER_MESSAGE = {"role": "user", "content": "hi"}
SUPER = ModelReasoning(thinking_toggle="enable_thinking", effort_flags={"low": "low_effort", "high": None})


def _metadata(**reasoning: Any) -> ModelMetadata:
    return ModelMetadata(reasoning=ModelReasoning(**reasoning))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metadata", "request_fields", "provider", "expected_forwarded", "expected_notes"),
    [
        pytest.param(
            TOGGLE_METADATA,
            {"reasoning": {"enabled": False}},
            {},
            {"chat_template_kwargs": {"enable_thinking": False}},
            None,
            id="toggle",
        ),
        pytest.param(
            _metadata(effort_levels=["none", "low", "high"]),
            {"reasoning": {"effort": "low"}},
            {},
            {"reasoning_effort": "low"},
            None,
            id="effort-level",
        ),
        pytest.param(
            ModelMetadata(reasoning=SUPER),
            {"reasoning": {"effort": "high"}},
            {"default_extra_body": {"chat_template_kwargs": {"low_effort": True, "add_generation_prompt": True}}},
            {"chat_template_kwargs": {"add_generation_prompt": True, "enable_thinking": True, "low_effort": False}},
            None,
            id="effort-flag-overrides-provider-default",
        ),
        pytest.param(
            TOGGLE_METADATA,
            {"reasoning": {"enabled": True}, "chat_template_kwargs": {"custom": 1}},
            {"default_extra_body": {"chat_template_kwargs": {"add_generation_prompt": True}}},
            {"chat_template_kwargs": {"custom": 1, "enable_thinking": True}},
            None,
            id="caller-kwargs-replace-provider-defaults",
        ),
        pytest.param(
            _metadata(system_prompt_switch=SystemPromptSwitch(on="/think", off="/no_think")),
            {"reasoning": {"enabled": False}},
            {},
            {"messages": [{"role": "system", "content": "/no_think"}, USER_MESSAGE]},
            None,
            id="system-prompt-switch",
        ),
        pytest.param(
            _metadata(
                thinking_toggle="enable_thinking",
                budget=ReasoningBudget(field="reasoning_budget", in_chat_template=True),
            ),
            {"reasoning": {"max_tokens": 2048}},
            {},
            {"chat_template_kwargs": {"enable_thinking": True, "reasoning_budget": 2048}},
            None,
            id="budget-in-chat-template",
        ),
        pytest.param(
            TOGGLE_METADATA,
            {"reasoning": {"effort": "medium"}, "stream": True},
            {},
            {"chat_template_kwargs": {"enable_thinking": True}, "stream": True},
            "the model does not accept reasoning effort 'medium' (supported: none)",
            id="unsupported-effort-is-reported",
        ),
        pytest.param(
            TOGGLE_METADATA,
            {"reasoning": {"enabled": False}},
            {"host_url": "https://openrouter.ai/api/v1"},
            {"reasoning": {"enabled": False}},
            None,
            id="openrouter-keeps-the-field",
        ),
    ],
)
async def test_proxy_forwards_the_models_own_reasoning_controls(
    model_cache: ModelCache,
    mock_proxy_client: Mock,
    metadata: ModelMetadata,
    request_fields: dict[str, Any],
    provider: dict[str, Any],
    expected_forwarded: dict[str, Any],
    expected_notes: str | None,
) -> None:
    entity = model_cache.get_from_model_entity(WORKSPACE, ENTITY_NAME)
    assert entity is not None
    entity.metadata = metadata
    routed_provider = entity.model_providers[0][1].model_provider
    for field, value in provider.items():
        setattr(routed_provider, field, value)
    virtual_model = VirtualModel(
        name=ENTITY_NAME, workspace=WORKSPACE, default_model_entity=f"{WORKSPACE}/{ENTITY_NAME}"
    )

    response = await virtual_model_proxy(
        request=Mock(spec=Request, method="POST", headers={"content-type": "application/json"}, query_params={}),
        workspace=WORKSPACE,
        vm_name=ENTITY_NAME,
        virtual_model=virtual_model,
        trailing_uri="v1/chat/completions",
        json_body={"model": ENTITY_NAME, "messages": [USER_MESSAGE], **request_fields},
        http_client=mock_proxy_client,
        model_cache=model_cache,
        registry=MiddlewareRegistry(plugins={}),
    )

    forwarded = json.loads(mock_proxy_client.request.call_args.kwargs["data"])
    del forwarded["model"]
    assert forwarded == {"messages": [USER_MESSAGE], **expected_forwarded}
    assert response.headers.get(REASONING_NOTES_HEADER) == expected_notes


def test_reasoning_is_left_alone_outside_chat_completions() -> None:
    body = {"model": "gpt-5", "input": "hi", "reasoning": {"effort": "low"}}

    translate_reasoning(body, "v1/responses", None, "default/gpt-5")

    assert body["reasoning"] == {"effort": "low"}


def test_malformed_reasoning_is_a_422() -> None:
    with pytest.raises(HTTPException) as exc_info:
        translate_reasoning({"reasoning": "high"}, "v1/chat/completions", TOGGLE_METADATA, "default/qwen3")

    assert exc_info.value.status_code == 422


@pytest.mark.parametrize(
    ("provider_host_url", "expected_body"),
    [
        ("https://eu.openrouter.ai/api/v1", {"reasoning": {"enabled": False}}),
        ("https://notopenrouter.ai/v1", {"chat_template_kwargs": {"enable_thinking": False}}),
        ("http://llm.local/v1", {"chat_template_kwargs": {"enable_thinking": False}}),
    ],
    ids=["openrouter-subdomain", "lookalike-host", "self-hosted"],
)
def test_reasoning_is_left_for_the_routed_provider_that_takes_it_natively(
    provider_host_url: str, expected_body: dict[str, Any]
) -> None:
    body: dict[str, Any] = {"reasoning": {"enabled": False}}

    translate_reasoning(
        body, "v1/chat/completions", TOGGLE_METADATA, "default/qwen3", provider_host_url=provider_host_url
    )

    assert body == expected_body
