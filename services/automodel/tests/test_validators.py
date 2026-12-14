# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nhx.automodel.api.v2.jobs.schemas import SFTTraining
from nhx.automodel.entities.validators import validate_fileset_uri
from nhx.automodel.entities.values import FusedAdamOptions
from pydantic import ValidationError


def test_validate_fileset_workspace_name() -> None:
    assert validate_fileset_uri("acme-corp/train-data") == "acme-corp/train-data"


def test_validate_fileset_bare_name() -> None:
    assert validate_fileset_uri("train-data") == "train-data"


def test_validate_strips_legacy_fileset_prefix() -> None:
    assert validate_fileset_uri("fileset://acme-corp/train-data") == "acme-corp/train-data"


def test_validate_rejects_hf_protocol() -> None:
    with pytest.raises(ValueError, match="Unsupported"):
        validate_fileset_uri("hf://org/dataset")


@pytest.mark.parametrize(
    ("precision", "remainders", "accepted"),
    [(None, True, True), ("bf16", True, True), ("fp16", True, False), ("fp32", True, False), ("fp32", False, True)],
)
def test_param_remainders_need_bf16_weights(precision: str | None, remainders: bool, accepted: bool) -> None:
    """FusedAdam ignores store_param_remainders on fp16 and fp32 weights; unset precision is checked later."""
    options = FusedAdamOptions(master_weights=True, store_param_remainders=remainders)
    if accepted:
        SFTTraining(precision=precision, optimizer="FusedAdam", fused_adam=options)
    else:
        with pytest.raises(ValidationError, match="requires bf16 weights"):
            SFTTraining(precision=precision, optimizer="FusedAdam", fused_adam=options)
