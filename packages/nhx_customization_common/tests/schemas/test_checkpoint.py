# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from fnmatch import fnmatch
from types import SimpleNamespace

import pytest
from nhx.customization_common.schemas.checkpoint import (
    VLM_LORA_EXCLUDE_MODULES,
    CheckpointTraits,
    excludes_mamba_out_proj,
    lora_uses_default_targets,
    reject_incompatible_checkpoint,
    traits_from_model_spec,
    traits_from_step_model,
    vlm_lora_exclude_modules,
)


def test_the_api_proj_backfill_is_not_a_caller_filter() -> None:
    assert lora_uses_default_targets(None, None)
    assert lora_uses_default_targets(["*proj"], None)
    assert not lora_uses_default_targets(["*.q_proj"], None)
    assert not lora_uses_default_targets(None, ["*lm_head*"])


def test_a_caller_exclude_is_unioned_with_the_vision_patterns() -> None:
    merged = vlm_lora_exclude_modules(["*.out_proj"])

    assert merged[: len(VLM_LORA_EXCLUDE_MODULES)] == list(VLM_LORA_EXCLUDE_MODULES)
    assert merged[-1] == "*.out_proj"


@pytest.mark.parametrize(
    ("module", "excluded"),
    [
        ("model.embed_vision.embedding_projection", True),  # Gemma 4 / Bolt: the adapter once targeted this
        ("model.vision_tower.encoder.layers.0.self_attn.q_proj", True),
        ("model.audio_tower.layers.0.feed_forward1.ffw_layer_1.linear", True),
        ("model.language_model.layers.0.self_attn.q_proj", False),
    ],
)
def test_vision_and_audio_modules_are_excluded_from_vlm_lora_but_language_modules_are_not(
    module: str, excluded: bool
) -> None:
    assert any(fnmatch(module, pattern) for pattern in VLM_LORA_EXCLUDE_MODULES) is excluded


def test_nemotron_h_adds_mamba_out_proj_when_the_caller_sets_nothing() -> None:
    assert excludes_mamba_out_proj("NemotronH_Omni_Reasoning_V3")
    assert not excludes_mamba_out_proj("Qwen3VLForConditionalGeneration")
    assert not excludes_mamba_out_proj("nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16")

    merged = vlm_lora_exclude_modules(None, checkpoint_model_name="NemotronH_Omni_Reasoning_V3")

    assert merged[-1] == "*.out_proj"
    assert (
        vlm_lora_exclude_modules(["*.out_proj"], checkpoint_model_name="NemotronH_Omni_Reasoning_V3").count(
            "*.out_proj"
        )
        == 1
    )


def test_a_spec_without_the_vision_field_stays_text_and_keeps_moe() -> None:
    spec = SimpleNamespace(
        model_fields_set={"moe_config", "checkpoint_model_name"},
        moe_config=SimpleNamespace(num_experts=8),
        checkpoint_model_name="NemotronHForCausalLM",
        has_vision_tower=False,
    )

    traits = traits_from_model_spec(spec)

    assert not traits.has_vision_tower
    assert traits.expert_count == 8
    assert traits.checkpoint_model_name == "NemotronHForCausalLM"


def test_a_recorded_spec_is_trusted() -> None:
    spec = SimpleNamespace(
        model_fields_set={"has_vision_tower", "has_audio_tower", "num_experts", "num_nextn_predict_layers"},
        has_vision_tower=True,
        has_audio_tower=True,
        num_experts=16,
        num_nextn_predict_layers=1,
        checkpoint_model_name="NemotronH_Omni",
        vision_patch_size=32,
        vision_processor_keys=["max_num_patches", "min_num_patches", "patch_size"],
        moe_config=None,
    )

    traits = traits_from_model_spec(spec)

    assert traits.has_vision_tower
    assert traits.has_audio_tower
    assert traits.expert_count == 16
    assert traits.has_mtp_layers
    assert traits.num_nextn_predict_layers == 1
    # A recorded depth of 0 has no MTP layer to turn off.
    assert not CheckpointTraits(num_nextn_predict_layers=0).has_mtp_layers
    assert not CheckpointTraits().has_mtp_layers
    assert traits.vision_patch_size == 32
    assert traits.vision_processor_keys == ("max_num_patches", "min_num_patches", "patch_size")


def test_step_model_fields_round_trip() -> None:
    traits = traits_from_step_model(
        SimpleNamespace(
            has_vision_tower=True,
            has_audio_tower=False,
            num_experts=4,
            num_nextn_predict_layers=None,
            checkpoint_model_name="Qwen2_5_VLForConditionalGeneration",
        )
    )

    assert traits == CheckpointTraits(
        has_vision_tower=True,
        expert_count=4,
        checkpoint_model_name="Qwen2_5_VLForConditionalGeneration",
    )


@pytest.mark.parametrize("training_type", ["distillation", "partial_distillation"])
def test_distillation_and_packing_are_rejected_for_a_vision_checkpoint(training_type: str) -> None:
    traits = CheckpointTraits(has_vision_tower=True)

    with pytest.raises(ValueError, match="distillation"):
        reject_incompatible_checkpoint(
            traits,
            training_type=training_type,
            recipe="sft",
            sequence_packing=False,
            expert_parallel_size=1,
            num_gpus_per_node=1,
            num_nodes=1,
        )
    with pytest.raises(ValueError, match="Sequence packing"):
        reject_incompatible_checkpoint(
            traits,
            training_type="sft",
            recipe="sft",
            sequence_packing=True,
            expert_parallel_size=1,
            num_gpus_per_node=1,
            num_nodes=1,
        )


def test_text_moe_without_expert_parallel_is_rejected_on_multiple_gpus() -> None:
    traits = CheckpointTraits(expert_count=8)

    with pytest.raises(ValueError, match="expert_parallel_size"):
        reject_incompatible_checkpoint(
            traits,
            training_type="sft",
            recipe="sft",
            sequence_packing=False,
            expert_parallel_size=None,
            num_gpus_per_node=4,
            num_nodes=1,
        )


def test_text_moe_expert_parallel_rejection_is_optional() -> None:
    traits = CheckpointTraits(expert_count=8)

    with pytest.raises(ValueError, match="expert_parallel_size"):
        reject_incompatible_checkpoint(
            traits,
            training_type="grpo",
            recipe=None,
            sequence_packing=False,
            expert_parallel_size=1,
            num_gpus_per_node=4,
            num_nodes=1,
        )
    reject_incompatible_checkpoint(
        traits,
        training_type="grpo",
        recipe=None,
        sequence_packing=False,
        expert_parallel_size=1,
        num_gpus_per_node=4,
        num_nodes=1,
        enforce_text_moe_expert_parallel=False,
    )


def test_a_text_spec_does_not_reject_sequence_packing() -> None:
    reject_incompatible_checkpoint(
        CheckpointTraits(),
        training_type="sft",
        recipe="sft",
        sequence_packing=True,
        expert_parallel_size=None,
        num_gpus_per_node=4,
        num_nodes=1,
    )
