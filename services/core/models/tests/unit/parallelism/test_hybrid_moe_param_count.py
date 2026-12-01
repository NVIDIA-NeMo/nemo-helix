# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Parameter counts for hybrid Mamba + MoE stacks such as Nemotron 3.5 Super (spec reported ~1B for 120B)."""

from types import SimpleNamespace

import pytest

pytest.importorskip("torch", reason="torch required for parallelism API tests")

from nhx.core.models.parallelism.memory import expert_params_count, param_count
from nhx.core.models.parallelism.models import (
    detect_gated_mlp_from_cfg,
    detect_mamba_config_from_cfg,
    detect_moe_config_from_cfg,
)

HIDDEN = 4096
VOCAB = 262_144
# 39 mamba, 39 moe and 10 attention blocks, the shape of a 120B-A12B Super.
_BLOCKS = (["linear_attention", "moe"] * 39) + ["full_attention"] * 10
_LEGACY_NAMES = {"linear_attention": "mamba", "full_attention": "attention"}
_PATTERN_NAMES = {"linear_attention": "M", "full_attention": "*", "moe": "E"}


def _super_cfg(layer_types: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        layers_block_type=layer_types,
        num_hidden_layers=len(layer_types),
        hidden_size=HIDDEN,
        vocab_size=VOCAB,
        num_attention_heads=32,
        num_key_value_heads=2,
        intermediate_size=21_504,
        mlp_hidden_act="relu2",
        ssm_state_size=128,
        conv_kernel=4,
        n_routed_experts=512,
        num_experts_per_tok=22,
        moe_intermediate_size=2688,
        n_shared_experts=1,
        moe_shared_expert_intermediate_size=5376,
        moe_latent_size=1024,
    )


def _param_count(cfg: SimpleNamespace) -> int:
    moe = detect_moe_config_from_cfg(cfg)
    mamba = detect_mamba_config_from_cfg(cfg, "nemotron_h", cfg.num_hidden_layers)
    assert moe is not None and mamba is not None
    return param_count(
        n_layers=cfg.num_hidden_layers,
        d_model=HIDDEN,
        d_ff=cfg.intermediate_size,
        vocab_size=VOCAB,
        tied_embeddings=True,
        moe_config=moe.model_dump(),
        mamba_config=mamba.model_dump(),
        n_kv_heads=cfg.num_key_value_heads,
        n_heads=cfg.num_attention_heads,
        gated_mlp=bool(detect_gated_mlp_from_cfg(cfg)),
    )


@pytest.mark.parametrize(
    "rename",
    [
        pytest.param(lambda name: name, id="current-transformers-names"),
        pytest.param(lambda name: _LEGACY_NAMES.get(name, name), id="legacy-names"),
        pytest.param(lambda name: _PATTERN_NAMES[name], id="pattern-letters"),
    ],
)
def test_layer_blocks_are_counted_whatever_the_config_calls_them(rename) -> None:
    cfg = _super_cfg([rename(name) for name in _BLOCKS])

    mamba = detect_mamba_config_from_cfg(cfg, "nemotron_h", cfg.num_hidden_layers)
    moe = detect_moe_config_from_cfg(cfg)

    assert mamba is not None and moe is not None
    assert (mamba.num_mamba_layers, mamba.num_attention_layers, mamba.num_mlp_layers) == (39, 10, 0)
    assert moe.num_expert_layers == 39
    assert moe.expert_latent_size == 1024


def test_a_super_stack_is_not_counted_as_an_embedding_table() -> None:
    total = _param_count(_super_cfg(_BLOCKS))

    assert total > 100e9, "the 1B regression: only the embedding table was counted"
    assert total == pytest.approx(120e9, rel=0.1)


def test_latent_experts_are_sized_in_the_latent_width() -> None:
    moe = detect_moe_config_from_cfg(_super_cfg(_BLOCKS))
    assert moe is not None
    wide = moe.model_copy(update={"expert_latent_size": None})

    narrow_experts = expert_params_count(88, HIDDEN, 21_504, moe.model_dump(), gated_mlp=False)
    wide_experts = expert_params_count(88, HIDDEN, 21_504, wide.model_dump(), gated_mlp=False)

    assert narrow_experts * HIDDEN == wide_experts * 1024


def test_experts_that_do_not_fill_the_stack_leave_the_hybrid_count_unchanged() -> None:
    cfg = SimpleNamespace(num_attention_layers=4, num_hidden_layers=16, state_size=16, conv_kernel=4)
    mamba = detect_mamba_config_from_cfg(cfg, "zamba", 16)
    assert mamba is not None
    moe = {"num_experts": 8, "num_experts_per_tok": 2, "num_expert_layers": 16}

    with_experts = param_count(16, 1024, 4096, 32_000, True, moe, mamba.model_dump(), 8, 8, True)
    without_experts = param_count(16, 1024, 4096, 32_000, True, None, mamba.model_dump(), 8, 8, True)

    assert with_experts == without_experts


def test_a_dense_interleaved_stack_with_mlp_blocks_needs_no_moe_config() -> None:
    mamba = {"is_hybrid": True, "num_mamba_layers": 8, "num_attention_layers": 2, "num_mlp_layers": 6}

    total = param_count(16, 1024, 4096, 32_000, True, None, mamba, 8, 8, True)

    assert total > 32_000 * 1024


def test_shared_experts_use_their_own_width() -> None:
    moe = detect_moe_config_from_cfg(_super_cfg(_BLOCKS))
    assert moe is not None and moe.shared_expert_ffn_size == 5376
    cfg = {**moe.model_dump(), "num_experts": 1, "num_experts_per_tok": 1, "expert_latent_size": None}
    mamba = {"is_hybrid": True, "num_mamba_layers": 0, "num_attention_layers": 0, "num_mlp_layers": 0}

    def total(**moe_overrides) -> int:
        return param_count(1, 8, 8, 8, True, {**cfg, "num_expert_layers": 1, **moe_overrides}, mamba, 1, 1, False)

    shared_5376 = total()
    fallback = total(shared_expert_ffn_size=None)

    # One shared expert, non-gated: 2 * d_model * width, so the two widths differ by 2 * 8 * (5376 - 2688).
    assert shared_5376 - fallback == 2 * 8 * (5376 - 2688)
