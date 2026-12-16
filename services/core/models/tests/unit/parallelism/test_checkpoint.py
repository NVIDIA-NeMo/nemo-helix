# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from nhx.core.models.parallelism.checkpoint import inspect_checkpoint, processor_config_keys, read_config_json


def test_vision_tower_is_seen_on_the_root_and_on_a_nested_config() -> None:
    assert inspect_checkpoint({"vision_config": {"hidden_size": 4}}).has_vision_tower
    assert inspect_checkpoint({"text_config": {"vision_config": {"hidden_size": 4}}}).has_vision_tower
    assert not inspect_checkpoint({"hidden_size": 8}).has_vision_tower
    assert not inspect_checkpoint({"vision_config": {}}).has_vision_tower


def test_audio_tower_follows_the_same_nesting() -> None:
    traits = inspect_checkpoint({"thinker_config": {"audio_config": {"d_model": 2}}})

    assert traits.has_audio_tower
    assert not traits.has_vision_tower


def test_omni_experts_and_mtp_live_on_the_language_config() -> None:
    """A top-level read of ``n_routed_experts`` misses Nemotron Omni."""
    traits = inspect_checkpoint(
        {
            "model_type": "nemotron_h_omni",
            "vision_config": {"hidden_size": 8},
            "text_config": {"n_routed_experts": 128, "num_nextn_predict_layers": 1},
        }
    )

    assert traits.has_vision_tower
    assert traits.expert_count == 128
    assert traits.num_nextn_predict_layers == 1


def test_mtp_and_experts_come_from_config_json_not_class_defaults(tmp_path: Path) -> None:
    """transformers' NemotronHConfig defaults MTP to 0 and experts to 8; Nano 4B's config.json sets neither."""
    loaded = SimpleNamespace(num_nextn_predict_layers=0, n_routed_experts=8, hidden_size=8)

    assert inspect_checkpoint(loaded).num_nextn_predict_layers == 0
    assert inspect_checkpoint(loaded).expert_count == 8
    dense = inspect_checkpoint(loaded, {"hidden_size": 8})
    assert dense.num_nextn_predict_layers is None
    assert dense.expert_count is None
    declared = inspect_checkpoint(loaded, {"text_config": {"num_nextn_predict_layers": 1, "n_routed_experts": 128}})
    assert declared.num_nextn_predict_layers == 1
    assert declared.expert_count == 128

    pytest.importorskip("transformers")
    # As with AutoConfig, a versioned file named by configuration_files replaces the root one.
    (tmp_path / "config.json").write_text(json.dumps({"hidden_size": 8, "configuration_files": ["config.4.0.0.json"]}))
    (tmp_path / "config.4.0.0.json").write_text(json.dumps({"hidden_size": 8, "num_nextn_predict_layers": 1}))
    assert (read_config_json(str(tmp_path)) or {}).get("num_nextn_predict_layers") == 1
    assert read_config_json(str(tmp_path / "missing")) is None


def test_vision_patch_size_is_the_patch_times_the_spatial_merge() -> None:
    qwen = inspect_checkpoint({"vision_config": {"patch_size": 16, "spatial_merge_size": 2}})
    merge_alias = inspect_checkpoint({"text_config": {"vision_config": {"patch_size": 14, "merge_size": 2}}})
    patch_only = inspect_checkpoint({"vision_config": {"patch_size": 16}})

    assert qwen.vision_patch_size == 32
    assert merge_alias.vision_patch_size == 28
    assert patch_only.vision_patch_size == 16
    nemotron = inspect_checkpoint({"downsample_ratio": 0.5, "vision_config": {"patch_size": 16}})
    assert nemotron.vision_patch_size == 32
    explicit_merge = inspect_checkpoint(
        {"downsample_ratio": 0.5, "vision_config": {"patch_size": 14, "spatial_merge_size": 3}}
    )
    assert explicit_merge.vision_patch_size == 42
    assert inspect_checkpoint({"downsample_ratio": 1.0, "vision_config": {"patch_size": 16}}).vision_patch_size == 16
    assert inspect_checkpoint({"vision_config": {"hidden_size": 4}}).vision_patch_size is None
    assert inspect_checkpoint({"hidden_size": 8}).vision_patch_size is None


def test_a_single_expert_is_not_mixture_of_experts() -> None:
    assert inspect_checkpoint({"num_local_experts": 1}).expert_count is None


def test_top_level_expert_count_still_wins_when_it_is_set() -> None:
    traits = inspect_checkpoint({"num_experts": 8, "text_config": {"n_routed_experts": 32}})

    assert traits.expert_count == 8


def test_moe_detection_reads_a_nested_language_config() -> None:
    pytest.importorskip("torch")
    from nhx.core.models.parallelism.models import detect_moe_config_from_cfg

    language = SimpleNamespace(
        num_local_experts=None,
        num_experts=None,
        n_routed_experts=16,
        num_experts_per_tok=2,
        num_hidden_layers=8,
        moe_layer_freq=None,
        num_expert_layers=None,
        moe_intermediate_size=None,
        n_shared_experts=0,
    )
    root = SimpleNamespace(
        num_local_experts=None,
        num_experts=None,
        n_routed_experts=None,
        text_config=language,
        thinker_config=None,
        language_config=None,
        llm_config=None,
    )

    moe = detect_moe_config_from_cfg(root)

    assert moe is not None
    assert moe.num_experts == 16


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        # Nemotron 3.5 Super VL processor_config.json nests the image processor and has no ``size``.
        (
            {
                "processor_class": "NemotronOmniProcessor",
                "image_processor": {"patch_size": 16, "min_num_patches": 1024, "max_num_patches": 13312},
            },
            ["max_num_patches", "min_num_patches", "patch_size", "processor_class"],
        ),
        # Qwen3-VL preprocessor_config.json is flat.
        (
            {"size": {"longest_edge": 16_777_216, "shortest_edge": 65_536}, "patch_size": 16},
            ["patch_size", "size"],
        ),
        ({}, []),
    ],
)
def test_processor_keys_come_from_the_flat_or_the_nested_image_processor(config: dict, expected: list) -> None:
    assert processor_config_keys(config) == expected
