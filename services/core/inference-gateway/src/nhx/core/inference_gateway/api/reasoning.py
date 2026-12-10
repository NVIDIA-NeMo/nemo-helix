# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException
from fastapi import status as http_status
from nemo_helix_plugin.models.reasoning import CHAT_TEMPLATE_KWARGS_FIELD, apply_reasoning
from nemo_helix_plugin.models.types import ModelMetadata

logger = logging.getLogger(__name__)

_CHAT_COMPLETIONS_SUFFIX = "chat/completions"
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
    if not proxy_path.rstrip("/").endswith(_CHAT_COMPLETIONS_SUFFIX):
        return []
    if _takes_reasoning_natively(provider_host_url):
        return []
    controls = metadata.reasoning if metadata is not None else None
    sent_template_kwargs = body.get(CHAT_TEMPLATE_KWARGS_FIELD) is not None
    try:
        notes = apply_reasoning(body, controls)
    except ValueError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Invalid reasoning setting: {exc}"
        ) from exc
    if not sent_template_kwargs:
        _keep_default_template_kwargs(body, default_extra_body)
    for note in notes:
        logger.info("Reasoning setting for model %s: %s", model_id, note)
    return notes


def reasoning_note_headers(notes: list[str]) -> dict[str, str]:
    if not notes:
        return {}
    return {REASONING_NOTES_HEADER: "; ".join(notes).encode("ascii", "backslashreplace").decode("ascii")}


# The proxy merges default_extra_body shallowly, so translated kwargs would replace the provider's defaults.
def _keep_default_template_kwargs(body: dict[str, Any], default_extra_body: dict[str, Any] | None) -> None:
    translated = body.get(CHAT_TEMPLATE_KWARGS_FIELD)
    defaults = (default_extra_body or {}).get(CHAT_TEMPLATE_KWARGS_FIELD)
    if isinstance(translated, dict) and isinstance(defaults, dict):
        body[CHAT_TEMPLATE_KWARGS_FIELD] = {**defaults, **translated}


def _takes_reasoning_natively(provider_host_url: str | None) -> bool:
    hostname = urlparse(provider_host_url or "").hostname or ""
    return hostname == _NATIVE_REASONING_HOST or hostname.endswith(f".{_NATIVE_REASONING_HOST}")
