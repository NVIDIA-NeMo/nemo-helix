# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Model wire formats Nooa clients can speak, checkable without importing ``nooa`` (which loads litellm)."""

from nemo_helix_plugin.models.types import ModelEntity

OPENAI_FORMAT = "OPENAI_CHAT"
ANTHROPIC_FORMAT = "ANTHROPIC_MESSAGES"


def supported_backend_format(model_entity: ModelEntity) -> str:
    """Return the wire format a Nooa client would use for ``model_entity``.

    An unset backend format means OPENAI_CHAT, matching Inference Gateway
    routing and the ModelEntity field contract. Raises ``ValueError`` for a
    format Nooa clients cannot speak, so callers can reject such a model before
    starting work that would need one.
    """
    backend_format = model_entity.backend_format or OPENAI_FORMAT
    if backend_format not in (OPENAI_FORMAT, ANTHROPIC_FORMAT):
        raise ValueError(
            f"Model '{model_entity.workspace}/{model_entity.name}' has unsupported backend format "
            f"{backend_format!r}; expected {OPENAI_FORMAT} or {ANTHROPIC_FORMAT}"
        )
    return backend_format
