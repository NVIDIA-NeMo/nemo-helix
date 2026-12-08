# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest
from anonymizer.interface.errors import AnonymizerWorkflowError
from data_designer.engine.models.errors import GenerationValidationFailureError, handle_llm_exceptions
from data_designer.engine.models.utils import GenerationTruncationReason
from nemo_anonymizer_plugin.app.error_messages import describe_workflow_error

MODEL = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"


def _workflow_error(source: Exception) -> AnonymizerWorkflowError:
    try:
        try:
            raise source
        except Exception as caught:
            handle_llm_exceptions(
                caught, MODEL, "nvidia-build", purpose="running generation for column '_augmented_entities'"
            )
    except Exception as llm_error:
        try:
            raise AnonymizerWorkflowError(f"Workflow failed: {llm_error}") from llm_error
        except AnonymizerWorkflowError as workflow_error:
            return workflow_error
    pytest.fail("handle_llm_exceptions did not raise")


def _validation_failure(truncation_reason: GenerationTruncationReason | None) -> GenerationValidationFailureError:
    return GenerationValidationFailureError(
        "No parsable JSON found",
        detail="expected a ```json markdown fence or a complete bare JSON response",
        truncation_reason=truncation_reason,
    )


def test_max_tokens_truncation_names_model_and_fix() -> None:
    message = describe_workflow_error(_workflow_error(_validation_failure(GenerationTruncationReason.MAX_TOKENS)))

    assert message == (
        f"The model {MODEL!r} stopped before finishing its answer because it hit its max tokens limit, "
        "so its output couldn't be read. Raise max tokens for this model and try again."
    )


def test_context_window_truncation_suggests_smaller_input() -> None:
    message = describe_workflow_error(
        _workflow_error(_validation_failure(GenerationTruncationReason.MODEL_CONTEXT_WINDOW_EXCEEDED))
    )

    assert message.startswith(f"The model {MODEL!r} ran out of context window")


def test_other_parse_failure_drops_internal_details() -> None:
    message = describe_workflow_error(_workflow_error(_validation_failure(None)))

    assert message.startswith(f"The model {MODEL!r} returned output that couldn't be read")
    assert "|----" not in message
    assert "_augmented_entities" not in message


def test_unrelated_error_keeps_its_message() -> None:
    assert describe_workflow_error(ValueError("bad input column")) == "bad input column"
