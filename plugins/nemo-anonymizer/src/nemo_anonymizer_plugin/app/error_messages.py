# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Readable messages for upstream Anonymizer / Data Designer failures."""

from __future__ import annotations

import re
from collections.abc import Iterator

from data_designer.engine.models.errors import (
    GenerationValidationFailureError,
    ModelGenerationValidationFailureError,
)
from data_designer.engine.models.utils import FormattedLLMErrorMessage, GenerationTruncationReason

_MODEL_NAME = re.compile(r"from '([^']+)'")
_INTERNAL_COLUMN = re.compile(r" while running generation for column '_[^']*'")
_VALIDATION_DETAIL = re.compile(r" Validation detail: .*$", re.DOTALL)


def describe_workflow_error(exc: BaseException) -> str:
    formatted, source = _find_formatted_llm_error(exc)
    if formatted is None:
        return str(exc)

    model = _model_name(formatted.cause)
    if isinstance(source, ModelGenerationValidationFailureError):
        truncation_reason = _truncation_reason(source)
        if truncation_reason == GenerationTruncationReason.MAX_TOKENS:
            return (
                f"{model} stopped before finishing its answer because it hit its max tokens limit, "
                "so its output couldn't be read. Raise max tokens for this model and try again."
            )
        if truncation_reason == GenerationTruncationReason.MODEL_CONTEXT_WINDOW_EXCEEDED:
            return (
                f"{model} ran out of context window before finishing its answer, so its output couldn't be read. "
                "Use fewer or shorter records, or a model with a larger context window."
            )
        return (
            f"{model} returned output that couldn't be read in the expected format. "
            "Try again, or pick a different model for this step."
        )

    parts = [_INTERNAL_COLUMN.sub("", formatted.cause), formatted.solution]
    if formatted.provider_message:
        parts.append(f"Provider message: {formatted.provider_message}")
    return " ".join(part.strip() for part in parts if part.strip())


def _find_formatted_llm_error(
    exc: BaseException,
) -> tuple[FormattedLLMErrorMessage | None, BaseException | None]:
    for current in _exception_chain(exc):
        if current.args and isinstance(current.args[0], FormattedLLMErrorMessage):
            return current.args[0], current
    return None, None


def _truncation_reason(exc: BaseException) -> GenerationTruncationReason | None:
    for current in _exception_chain(exc):
        if isinstance(current, GenerationValidationFailureError):
            return current.truncation_reason
    return None


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _model_name(cause: str) -> str:
    match = _MODEL_NAME.search(_VALIDATION_DETAIL.sub("", cause))
    if match is None:
        return "The model"
    return f"The model {match.group(1)!r}"
