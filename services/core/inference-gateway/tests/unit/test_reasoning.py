# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import HTTPException, Request
from multidict import CIMultiDict, CIMultiDictProxy
from nemo_helix_plugin.inference_middleware_models import VirtualModel
from nemo_helix_plugin.models.types import ModelMetadata, ModelReasoning, ReasoningBudget, SystemPromptSwitch
from nhx.core.inference_gateway.api.middleware_registry import MiddlewareRegistry
from nhx.core.inference_gateway.api.model_cache import ModelCache
from nhx.core.inference_gateway.api.proxy import virtual_model_proxy
from nhx.core.inference_gateway.api.reasoning import REASONING_NOTES_HEADER, reasoning_note_headers, translate_reasoning

WORKSPACE = "e2e-test"
ENTITY_NAME = "meta_llama-3.2-1b-instruct"
TOGGLE_METADATA = ModelMetadata(
    reasoning=ModelReasoning(thinking_toggle="enable_thinking"), sources=["reasoning-table"]
)


USER_MESSAGE = {"role": "user", "content": "hi"}
SUPER = ModelReasoning(thinking_toggle="enable_thinking", effort_flags={"low": "low_effort", "high": None})


def _metadata(**reasoning: Any) -> ModelMetadata:
    return ModelMetadata(reasoning=ModelReasoning(**reasoning))


def _answer_with_a_stream(upstream_response: Mock) -> None:
    async def _chunks() -> AsyncIterator[bytes]:
        yield b'data: {"id":"chunk","choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'

    upstream_response.headers = CIMultiDictProxy(CIMultiDict([("content-type", "text/event-stream")]))
    upstream_response.content.iter_any = Mock(return_value=_chunks())


@dataclass(frozen=True)
class ForwardingCase:
    id: str
    metadata: ModelMetadata
    request_fields: dict[str, Any]
    expected_forwarded: dict[str, Any]
    provider: dict[str, Any] = field(default_factory=dict)
    expected_notes: str | None = None


FORWARDING_CASES = [
    ForwardingCase(
        id="toggle",
        metadata=TOGGLE_METADATA,
        request_fields={"reasoning": {"enabled": False}},
        expected_forwarded={"chat_template_kwargs": {"enable_thinking": False}},
    ),
    ForwardingCase(
        id="effort-level",
        metadata=_metadata(effort_levels=["none", "low", "high"]),
        request_fields={"reasoning": {"effort": "low"}},
        expected_forwarded={"reasoning_effort": "low"},
    ),
    ForwardingCase(
        id="effort-flag-overrides-provider-default",
        metadata=ModelMetadata(reasoning=SUPER),
        request_fields={"reasoning": {"effort": "high"}},
        provider={"default_extra_body": {"chat_template_kwargs": {"low_effort": True, "add_generation_prompt": True}}},
        expected_forwarded={
            "chat_template_kwargs": {"add_generation_prompt": True, "enable_thinking": True, "low_effort": False}
        },
    ),
    ForwardingCase(
        id="caller-kwargs-replace-provider-defaults",
        metadata=TOGGLE_METADATA,
        request_fields={"reasoning": {"enabled": True}, "chat_template_kwargs": {"custom": 1}},
        provider={"default_extra_body": {"chat_template_kwargs": {"add_generation_prompt": True}}},
        expected_forwarded={"chat_template_kwargs": {"custom": 1, "enable_thinking": True}},
    ),
    ForwardingCase(
        id="system-prompt-switch",
        metadata=_metadata(system_prompt_switch=SystemPromptSwitch(on="/think", off="/no_think")),
        request_fields={"reasoning": {"enabled": False}},
        expected_forwarded={"messages": [{"role": "system", "content": "/no_think"}, USER_MESSAGE]},
    ),
    ForwardingCase(
        id="budget-in-chat-template",
        metadata=_metadata(
            thinking_toggle="enable_thinking",
            budget=ReasoningBudget(field="reasoning_budget", in_chat_template=True),
        ),
        request_fields={"reasoning": {"max_tokens": 2048}},
        expected_forwarded={"chat_template_kwargs": {"enable_thinking": True, "reasoning_budget": 2048}},
    ),
    ForwardingCase(
        id="unsupported-effort-is-reported",
        metadata=TOGGLE_METADATA,
        request_fields={"reasoning": {"effort": "medium"}, "stream": True},
        expected_forwarded={"chat_template_kwargs": {"enable_thinking": True}, "stream": True},
        expected_notes="the model does not accept reasoning effort 'medium' (supported: none)",
    ),
    ForwardingCase(
        id="openrouter-keeps-the-field",
        metadata=TOGGLE_METADATA,
        request_fields={"reasoning": {"enabled": False}},
        provider={"host_url": "https://openrouter.ai/api/v1"},
        expected_forwarded={"reasoning": {"enabled": False}},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", FORWARDING_CASES, ids=lambda case: case.id)
async def test_proxy_forwards_the_models_own_reasoning_controls(
    model_cache: ModelCache,
    mock_proxy_client: Mock,
    mock_proxy_response: Mock,
    case: ForwardingCase,
) -> None:
    entity = model_cache.get_from_model_entity(WORKSPACE, ENTITY_NAME)
    assert entity is not None
    entity.metadata = case.metadata
    routed_provider = entity.model_providers[0][1].model_provider
    for name, value in case.provider.items():
        setattr(routed_provider, name, value)
    virtual_model = VirtualModel(
        name=ENTITY_NAME, workspace=WORKSPACE, default_model_entity=f"{WORKSPACE}/{ENTITY_NAME}"
    )
    streams = case.request_fields.get("stream") is True
    if streams:
        _answer_with_a_stream(mock_proxy_response)

    response = await virtual_model_proxy(
        request=Mock(
            spec=Request,
            method="POST",
            headers={"content-type": "application/json"},
            query_params={},
            scope={"query_string": b""},
        ),
        workspace=WORKSPACE,
        vm_name=ENTITY_NAME,
        virtual_model=virtual_model,
        trailing_uri="v1/chat/completions",
        json_body={"model": ENTITY_NAME, "messages": [USER_MESSAGE], **case.request_fields},
        http_client=mock_proxy_client,
        model_cache=model_cache,
        registry=MiddlewareRegistry(plugins={}),
    )

    forwarded = json.loads(mock_proxy_client.request.call_args.kwargs["data"])
    del forwarded["model"]
    assert forwarded == {"messages": [USER_MESSAGE], **case.expected_forwarded}
    assert response.headers.get(REASONING_NOTES_HEADER) == case.expected_notes
    assert response.headers["content-type"].startswith("text/event-stream") is streams


def test_reasoning_is_left_alone_outside_chat_completions() -> None:
    body = {"model": "gpt-5", "input": "hi", "reasoning": {"effort": "low"}}

    translate_reasoning(body, "v1/responses", None, "default/gpt-5")

    assert body["reasoning"] == {"effort": "low"}


def test_anthropic_messages_get_thinking_fields() -> None:
    metadata = ModelMetadata(
        reasoning=ModelReasoning(thinking_types=["adaptive", "disabled"], upstream_validates=True),
        sources=["provider"],
    )
    body = {"model": "claude-opus-5-5", "messages": [], "reasoning": {"effort": "low"}}

    translate_reasoning(body, "v1/messages", metadata, "default/claude")

    assert body == {
        "model": "claude-opus-5-5",
        "messages": [],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "low"},
    }


def test_malformed_reasoning_is_a_422() -> None:
    with pytest.raises(HTTPException) as exc_info:
        translate_reasoning({"reasoning": "high"}, "v1/chat/completions", TOGGLE_METADATA, "default/qwen3")

    assert exc_info.value.status_code == 422


def test_translated_output_config_keeps_the_provider_defaults() -> None:
    metadata = ModelMetadata(
        reasoning=ModelReasoning(thinking_types=["adaptive"], upstream_validates=True), sources=["provider"]
    )
    body: dict[str, Any] = {"reasoning": {"effort": "low"}}
    defaults = {"output_config": {"format": {"type": "json_schema"}}}

    translate_reasoning(body, "v1/messages", metadata, "default/claude", defaults)

    assert body == {
        "thinking": {"type": "adaptive"},
        "output_config": {"format": {"type": "json_schema"}, "effort": "low"},
    }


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


def test_reasoning_notes_header_escapes_non_ascii() -> None:
    headers = reasoning_note_headers(["the model does not accept reasoning effort '🧠'"])

    assert headers == {REASONING_NOTES_HEADER: "the model does not accept reasoning effort '\\U0001f9e0'"}
