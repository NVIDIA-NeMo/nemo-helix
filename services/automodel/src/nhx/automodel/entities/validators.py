# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared validation logic for entity fields."""

import re
from typing import Optional

from nhx.automodel.entities.values import FusedAdamOptions
from nhx.common.entities.constants import REGEX_WORD_CHARACTER_DOT_DASH
from nhx.customization_common.schemas.file_io import FILESET_PROTOCOL, FileSetRef

_NAME_REGEX = re.compile(REGEX_WORD_CHARACTER_DOT_DASH)
_UNSUPPORTED_PROTOCOLS = ("hf://", "ngc://", "s3://", "gs://")


def _normalize_fileset_ref(uri: str) -> str:
    """Parse and return canonical fileset reference (no ``fileset://`` prefix)."""
    normalized = uri.strip()
    for prefix in _UNSUPPORTED_PROTOCOLS:
        if normalized.startswith(prefix):
            raise ValueError(
                f"Unsupported dataset URI protocol. Use 'workspace/name' or 'name' (resolved in the job workspace). Got: {uri}",
            )
    if normalized.startswith(FILESET_PROTOCOL):
        normalized = normalized[len(FILESET_PROTOCOL) :]
    ref = FileSetRef.model_validate(normalized)
    if not _NAME_REGEX.match(ref.name):
        raise ValueError(
            f"Invalid dataset name: '{ref.name}'. Entity names must contain only word characters, dots, and hyphens.",
        )
    return str(ref)


def validate_fileset_uri(uri: str) -> str:
    """Validate a fileset reference as ``workspace/name`` or ``name``.

    The job path ``workspace`` is used when the reference is a bare name.
    A legacy ``fileset://`` prefix is accepted and stripped.
    """
    return _normalize_fileset_ref(uri)


def validate_optional_fileset_uri(uri: Optional[str]) -> Optional[str]:
    """Validate fileset reference, allowing None."""
    if uri is None:
        return None
    return validate_fileset_uri(uri)


def require_fused_adam(optimizer: str, fused_adam: Optional[FusedAdamOptions]) -> None:
    """Reject FusedAdam options on any other optimizer."""
    if fused_adam is not None and optimizer != "FusedAdam":
        raise ValueError(f"fused_adam options require optimizer 'FusedAdam', got {optimizer!r}.")


def require_bf16_for_param_remainders(precision: Optional[str], fused_adam: Optional[FusedAdamOptions]) -> None:
    """Reject store_param_remainders on fp16 or fp32 weights, where FusedAdam silently keeps a full fp32 copy.

    An unset precision follows the checkpoint, which is only known later, so it is not checked here.
    """
    if fused_adam is not None and fused_adam.store_param_remainders and precision in ("fp16", "fp32"):
        raise ValueError(f"fused_adam.store_param_remainders requires bf16 weights, but precision is {precision!r}.")


def require_fused_linear_cross_entropy_compatible(
    *,
    is_distillation: bool,
    recipe: Optional[str],
    precision: Optional[str],
    tensor_parallel_size: Optional[int] = None,
) -> None:
    """Reject settings that cannot run with ``fused_linear_cross_entropy``.

    The fused loss reads the final hidden states and the gathered LM-head weight instead of
    logits. Each rejected case below either has no such path in Automodel or no benefit from it.
    ``recipe`` may be ``auto``: an encoder recipe resolved from the checkpoint is rejected later,
    once it is known. An unset ``precision`` follows the checkpoint, which is checked at compile time.
    ``tensor_parallel_size`` of ``None`` skips the tensor-parallel check, for callers that hold the
    parallelism elsewhere.
    """
    if is_distillation:
        raise ValueError(
            "fused_linear_cross_entropy is not supported for distillation: the KD loss needs the full student logits."
        )
    if recipe in ("bi_encoder", "cross_encoder"):
        raise ValueError(
            f"fused_linear_cross_entropy is not supported for the {recipe} recipe, which has its own loss."
        )
    precision_value = getattr(precision, "value", precision)
    if precision_value is not None and precision_value not in ("bf16", "fp16"):
        raise ValueError(
            f"fused_linear_cross_entropy requires bf16 or fp16 weights, but precision is {precision_value!r}."
        )
    if tensor_parallel_size is not None and tensor_parallel_size > 1:
        raise ValueError(
            f"fused_linear_cross_entropy is not supported with tensor parallelism "
            f"(tensor_parallel_size={tensor_parallel_size}); set tensor_parallel_size to 1."
        )
