# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Typed inbound request parsing for inference middleware."""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import cache
from typing import Any

from nemo_helix_plugin.inference_middleware import SYSTEMONE_PATH, InferenceRequest, TypedRequest
from pydantic import TypeAdapter, ValidationError

logger = logging.getLogger(__name__)


@cache
def _openai_chat_request_adapter() -> TypeAdapter:
    import openai.types.chat.completion_create_params as openai_chat_params

    return TypeAdapter(openai_chat_params.CompletionCreateParamsBase)


@cache
def _anthropic_messages_request_adapter() -> TypeAdapter:
    import anthropic.types.message_create_params as anthropic_params

    return TypeAdapter(anthropic_params.MessageCreateParamsBase)


@cache
def _openai_responses_request_adapter() -> TypeAdapter:
    import openai.types.responses.response_create_params as openai_responses_params

    return TypeAdapter(openai_responses_params.ResponseCreateParamsBase)


@cache
def _systemone_request_adapter() -> TypeAdapter:
    from nemo_helix_plugin.inference_middleware_types import SystemOneRequest

    return TypeAdapter(SystemOneRequest)


_REQUEST_ADAPTER_LOADERS: dict[str, Callable[[], TypeAdapter]] = {
    "v1/chat/completions": _openai_chat_request_adapter,
    "v1/messages": _anthropic_messages_request_adapter,
    "v1/responses": _openai_responses_request_adapter,
    SYSTEMONE_PATH: _systemone_request_adapter,
}


def warm_request_adapters() -> None:
    """Build every request adapter so the first proxied request doesn't pay for it."""
    for load_adapter in _REQUEST_ADAPTER_LOADERS.values():
        load_adapter()


def parse_typed_request(path: str, body: dict[str, Any]) -> TypedRequest | None:
    """Validate a request body against the TypedDict schema for the given path.

    Returns a validated dict (TypedDict == dict at runtime), or ``None`` when
    the path is unknown or the body fails validation.

    Parsing is intentionally non-fatal: IGW falls back to ``typed_body=None``
    when the path is unknown or the body doesn't conform. Plugins should treat
    ``None`` as "format unknown / unvalidated".
    """
    load_adapter = _REQUEST_ADAPTER_LOADERS.get(path.lstrip("/"))
    if load_adapter is None:
        return None
    try:
        return load_adapter().validate_python(body)
    except ValidationError:
        logger.debug(
            "Failed to validate request body for path %r against TypedDict schema",
            path,
            exc_info=True,
        )
        return None


def build_inference_request(
    body: dict[str, Any],
    headers: dict[str, str],
    path: str,
) -> InferenceRequest:
    """Construct an InferenceRequest with typed_body populated when possible."""
    return InferenceRequest(
        body=body,
        headers=headers,
        path=path,
        typed_body=parse_typed_request(path, body),
    )
