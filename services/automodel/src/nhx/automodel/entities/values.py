# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Value types for the Customizer service.

``FinetuningType`` and ``OutputNameType`` are shared with unsloth via
:mod:`nhx.customization_common.schemas.values`. ``TrainingType``,
``CheckpointFormat`` and ``Precision`` are automodel-specific.
"""

from enum import Enum
from typing import Self

from nhx.customization_common.schemas.values import FinetuningType, OutputNameType
from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "CheckpointFormat",
    "CheckpointSelection",
    "FinetuningType",
    "FusedAdamOptions",
    "OutputNameType",
    "Precision",
    "TrainingType",
]


class CheckpointFormat(str, Enum):
    """Model checkpoint format (input or output)."""

    HF = "hf"  # Standard HuggingFace format
    HF_PEFT = "hf-peft"  # HuggingFace PEFT adapter (LoRA, etc.)
    NEMO = "nemo"  # NeMo checkpoint format


class CheckpointSelection(str, Enum):
    """Checkpoint(s) to publish after training."""

    BEST = "best"
    LAST = "last"
    BOTH = "both"


class Precision(str, Enum):
    """Model precision for training."""

    FP8 = "fp8"
    BF16 = "bf16"
    FP16 = "fp16"
    FP32 = "fp32"

    def to_torch_dtype(self) -> str:
        """
        Convert to a torch dtype string compatible with HuggingFace/Automodel.

        Returns:
            String like "bfloat16", "float16", "float32" that can be passed to
            from_pretrained(torch_dtype=...) or Automodel's dtype_from_str().

        Raises:
            ValueError: If this precision cannot be represented as a torch dtype.
                FP8 requires separate quantization config, BF16_MIXED is a training mode.
        """
        mapping = {
            Precision.BF16: "bfloat16",
            Precision.FP16: "float16",
            Precision.FP32: "float32",
        }
        if self not in mapping:
            raise ValueError(
                f"Precision '{self.value}' cannot be converted to a torch dtype. "
                f"Supported: {[p.value for p in mapping.keys()]}. "
                f"Note: FP8 requires separate quantization config, BF16_MIXED is a training mode."
            )
        return mapping[self]

    @classmethod
    def from_hf_dtype(cls, hf_dtype: str) -> "Precision":
        """
        Create Precision from a HuggingFace torch_dtype string.

        Args:
            hf_dtype: String like "bfloat16", "float16", "float32", "float".

        Returns:
            Corresponding Precision enum value.

        Raises:
            ValueError: If the dtype string is not recognized.
        """
        mapping = {
            "bfloat16": cls.BF16,
            "float16": cls.FP16,
            "float32": cls.FP32,
            "float": cls.FP32,
        }
        if hf_dtype not in mapping:
            raise ValueError(f"Unknown HuggingFace dtype '{hf_dtype}'. Supported: {list(mapping.keys())}")
        return mapping[hf_dtype]


class TrainingType(str, Enum):
    """Training algorithm type.

    The partial types train only the modules that ``freeze_modules`` and ``unfreeze_modules``
    leave trainable.
    """

    SFT = "sft"
    PARTIAL_SFT = "partial_sft"
    DISTILLATION = "distillation"
    PARTIAL_DISTILLATION = "partial_distillation"
    DPO = "dpo"
    GRPO = "grpo"

    @property
    def is_partial(self) -> bool:
        return self in (TrainingType.PARTIAL_SFT, TrainingType.PARTIAL_DISTILLATION)

    @property
    def is_distillation(self) -> bool:
        """Distillation needs a teacher model and trains with the KD loss, partial or not."""
        return self in (TrainingType.DISTILLATION, TrainingType.PARTIAL_DISTILLATION)


class FusedAdamOptions(BaseModel):
    """Transformer Engine FusedAdam options. Only valid with ``optimizer: FusedAdam``."""

    model_config = ConfigDict(extra="forbid")

    master_weights: bool = Field(
        default=False,
        description=(
            "Keep fp32 master weights. Updates are applied to the fp32 copy and rounded to the "
            "low-precision parameter, so small updates are not lost to bf16 or fp16 rounding."
        ),
    )
    store_param_remainders: bool = Field(
        default=False,
        description=(
            "Store only the 16 bits of each fp32 master weight that a bf16 parameter lacks, instead of "
            "a full fp32 copy. Requires master_weights and bf16 parameters."
        ),
    )
    adam_w_mode: bool = Field(
        default=True,
        description="Decoupled weight decay (AdamW). False applies weight decay as L2 regularization, like torch Adam.",
    )

    @model_validator(mode="after")
    def _remainders_need_master_weights(self) -> Self:
        if self.store_param_remainders and not self.master_weights:
            raise ValueError("store_param_remainders requires master_weights.")
        return self
