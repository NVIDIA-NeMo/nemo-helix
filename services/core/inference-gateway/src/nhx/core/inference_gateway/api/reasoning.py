# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException
from fastapi import status as http_status
from nemo_helix_plugin.models.reasoning import (
    CHAT_TEMPLATE_KWARGS_FIELD,
    OUTPUT_CONFIG_FIELD,
    apply_messages_reasoning,
    apply_reasoning,
)
from nemo_helix_plugin.models.types import ModelMetadata

logger = logging.getLogger(__name__)

_CHAT_COMPLETIONS_SUFFIX = "chat/completions"
_MESSAGES_SUFFIX = "v1/messages"
_TRANSLATED_OBJECT_FIELDS = (CHAT_TEMPLATE_KWARGS_FIELD, OUTPUT_CONFIG_FIELD)
_NATIVE_REASONING_HOST = "openrouter.ai"
REASONING_NOTES_HEADER = "x-nhx-reasoning-notes"


def translate_reasoning(
    body: dict[str, Any],
    proxy_path: str,
    metadata: ModelMetadata | None,
    model_id: str,
    default_extra_body: dict[str, Any] | None = None,
    provider_host_url: str | None = None,
) -> list[str]:
    path = proxy_path.rstrip("/")
    if path.endswith(_CHAT_COMPLETIONS_SUFFIX):
        apply = apply_reasoning
    elif path.endswith(_MESSAGES_SUFFIX):
        apply = apply_messages_reasoning
    else:
        return []
    if _takes_reasoning_natively(provider_host_url):
        return []
    controls = metadata.reasoning if metadata is not None else None
    sent_by_caller = {field for field in _TRANSLATED_OBJECT_FIELDS if body.get(field) is not None}
    try:
        notes = apply(body, controls)
    except ValueError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Invalid reasoning setting: {exc}"
        ) from exc
    for field in _TRANSLATED_OBJECT_FIELDS:
        if field not in sent_by_caller:
            _keep_provider_defaults(body, default_extra_body, field)
    for note in notes:
        logger.info("Reasoning setting for model %s: %s", model_id, note)
    return notes


def reasoning_note_headers(notes: list[str]) -> dict[str, str]:
    if not notes:
        return {}
    return {REASONING_NOTES_HEADER: "; ".join(notes).encode("ascii", "backslashreplace").decode("ascii")}


# The proxy merges default_extra_body shallowly, so a translated object would replace the provider's defaults.
def _keep_provider_defaults(body: dict[str, Any], default_extra_body: dict[str, Any] | None, field: str) -> None:
    translated = body.get(field)
    defaults = (default_extra_body or {}).get(field)
    if isinstance(translated, dict) and isinstance(defaults, dict):
        body[field] = {**defaults, **translated}


def _takes_reasoning_natively(provider_host_url: str | None) -> bool:
    hostname = urlparse(provider_host_url or "").hostname or ""
    return hostname == _NATIVE_REASONING_HOST or hostname.endswith(f".{_NATIVE_REASONING_HOST}")
