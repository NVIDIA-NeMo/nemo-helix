# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Token-length estimation used by automatic sequence packing."""

from collections import UserDict
from types import SimpleNamespace
from typing import cast

import pytest
from nhx.automodel.tasks.training.schemas import TrainingStepConfig
from nhx.automodel.tasks.training.sequence_packing import _get_sample_token_length, calculate_optimal_pack_size

SAMPLE = {"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello there"}]}
TOKEN_IDS = list(range(37))


class _ListTokenizer:
    """Older transformers behaviour: ``tokenize=True`` returns a list of ids."""

    def apply_chat_template(self, messages, add_generation_prompt=False, tokenize=True, **kwargs):
        return list(TOKEN_IDS)


class _BatchEncodingTokenizer:
    """transformers 5 behaviour: a mapping is returned unless ``return_dict=False``."""

    def apply_chat_template(self, messages, add_generation_prompt=False, tokenize=True, return_dict=True, **kwargs):
        if return_dict:
            return UserDict(input_ids=list(TOKEN_IDS), attention_mask=[1] * len(TOKEN_IDS))
        return list(TOKEN_IDS)


class _AlwaysMappingTokenizer:
    """A tokenizer that ignores ``return_dict`` and always returns a mapping."""

    def apply_chat_template(self, messages, add_generation_prompt=False, tokenize=True, **kwargs):
        return UserDict(input_ids=list(TOKEN_IDS), attention_mask=[1] * len(TOKEN_IDS))


def test_list_result_counts_token_ids():
    assert _get_sample_token_length(SAMPLE, _ListTokenizer()) == len(TOKEN_IDS)


def test_batch_encoding_result_is_not_counted_by_key_count():
    # Before the fix this returned 2 (the number of keys in the mapping).
    assert _get_sample_token_length(SAMPLE, _BatchEncodingTokenizer()) == len(TOKEN_IDS)


def test_mapping_result_is_unwrapped_to_input_ids():
    assert _get_sample_token_length(SAMPLE, _AlwaysMappingTokenizer()) == len(TOKEN_IDS)


def _packing_config(*, global_batch_size: int, gpus: int, model_max_seq_length: int) -> TrainingStepConfig:
    # Only the fields the pack-size calculation reads, so no tokenizer or full job config is built.
    return cast(
        TrainingStepConfig,
        SimpleNamespace(
            model=SimpleNamespace(max_seq_length=model_max_seq_length),
            parallelism=SimpleNamespace(num_nodes=1, num_gpus_per_node=gpus),
            batch=SimpleNamespace(global_batch_size=global_batch_size),
        ),
    )


@pytest.mark.parametrize(
    ("global_batch_size", "gpus", "model_max", "avg", "longest", "expected"),
    [
        # avg * (gbs / gpus) = 512 * 4 = 2048: the target pack size.
        (32, 8, 4096, 512, 1024, 2048),
        # The target (301 * 1 -> 302) is below the longest sample, so the longest wins and nothing is truncated.
        (8, 8, 4096, 301, 900, 900),
        # The target (1000 * 8) exceeds the model limit, so it is clamped.
        (8, 1, 1024, 1000, 1000, 1024),
        # 255 * 2 = 510 is already even; an odd product is rounded up to the next even number.
        (2, 1, 4096, 255, 100, 510),
        (3, 1, 4096, 255, 100, 766),
    ],
)
def test_optimal_pack_size_is_the_target_bounded_by_longest_sample_and_model_limit(
    global_batch_size: int, gpus: int, model_max: int, avg: int, longest: int, expected: int
) -> None:
    config = _packing_config(global_batch_size=global_batch_size, gpus=gpus, model_max_seq_length=model_max)
    size = calculate_optimal_pack_size(config, avg, longest)
    assert size == expected
    assert size % 2 == 0 and size <= model_max


def test_optimal_pack_size_without_dataset_statistics_is_the_model_limit() -> None:
    config = _packing_config(global_batch_size=8, gpus=1, model_max_seq_length=2048)
    assert calculate_optimal_pack_size(config) == 2048
