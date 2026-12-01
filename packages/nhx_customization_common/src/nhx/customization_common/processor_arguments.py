# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Checks for the keyword arguments a job passes to a vision-language processor.

Hugging Face processors drop a keyword they do not read, so a wrong name changes nothing and
raises nothing. The model spec records the keys the processor's config file sets, and a job's
arguments are checked against them.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

LOADER_ARGUMENTS = frozenset({"use_fast"})
"""Arguments of ``AutoProcessor.from_pretrained`` itself, which never appear in a processor config file."""


def _has_target(value: Any) -> bool:
    if isinstance(value, Mapping):
        return "_target_" in value or any(_has_target(item) for item in value.values())
    return isinstance(value, list | tuple) and any(_has_target(item) for item in value)


def _has_interpolation(value: Any) -> bool:
    if isinstance(value, str):
        return "${" in value
    if isinstance(value, Mapping):
        return any(_has_interpolation(item) for item in value.values())
    return isinstance(value, list | tuple) and any(_has_interpolation(item) for item in value)


def check_processor_arguments(arguments: Mapping[str, Any], accepted_keys: Collection[str] | None) -> None:
    """Reject an argument the model's processor does not read. ``None`` means the keys are unknown, so all pass.

    A ``_target_`` key at any depth is always rejected: Automodel instantiates it, which runs the named callable.
    So is a string value holding ``${``, at any depth: the GRPO driver resolves its config with OmegaConf, which
    would replace it with a value from the worker's own configuration or environment, not the one submitted.
    """
    if _has_target(arguments):
        raise ValueError("processor_arguments cannot contain a '_target_' key.")
    if _has_interpolation(arguments):
        raise ValueError("processor_arguments values cannot contain '${': it would be resolved as a config reference.")
    if accepted_keys is None:
        return
    unknown = sorted(set(arguments) - set(accepted_keys) - LOADER_ARGUMENTS)
    if unknown:
        raise ValueError(
            f"processor_arguments {unknown} are not read by this model's processor and would be ignored. "
            f"The processor config sets: {sorted(accepted_keys)}."
        )
