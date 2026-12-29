# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Public NeMo-RL schema tests: field defaults and the cross-field validators."""

from __future__ import annotations

from typing import Any

import pytest
from nhx.customization_common.schema import LEARNING_RATE_DEFAULTS_KEY
from nhx.customization_common.schemas.values import OutputNameType
from nhx.rl.app.jobs.training.schemas import BatchingStrategy, OptimizerType, PolicyBackend
from nhx.rl.schemas import (
    DPOTraining,
    GRPOTraining,
    GymEnvironmentImage,
    OutputResponse,
    ParallelismParams,
    RlJobOutput,
)
from nhx.rl.schemas.job import GRPO_LEARNING_RATE_DEFAULTS


def _make_output(name: str = "out", out_type: OutputNameType = OutputNameType.MODEL) -> OutputResponse:
    return OutputResponse(name=name, type=out_type, fileset=f"{name}-fs")


def _make_job_output(training: DPOTraining, out_type: OutputNameType = OutputNameType.MODEL) -> RlJobOutput:
    return RlJobOutput(
        model="default/base",
        dataset="default/prefs",
        training=training,
        output=_make_output(out_type=out_type),
    )


def test_dpo_training_defaults_preserve_prior_behavior() -> None:
    """The newly exposed knobs default to the values the compiler used to hardcode."""
    t = DPOTraining(type="dpo")
    assert t.type == "dpo"
    # Newly exposed configurability.
    assert t.optimizer_type is None  # → AdamW + cosine annealing
    assert t.adam_eps == 1e-5
    assert t.activation_checkpointing is False
    assert t.keep_top_k == 1
    # val_at_end defaults True so the final checkpoint carries validation metrics
    # and best-checkpoint selection works (otherwise NeMo-RL falls back to latest).
    assert t.val_at_end is True
    # Existing DPO hyperparameters.
    assert t.ref_policy_kl_penalty == 0.05
    assert t.sft_loss_weight == 0.0


def test_dpo_training_accepts_overrides() -> None:
    t = DPOTraining(
        type="dpo",
        optimizer_type=OptimizerType.ADAM_WITH_FLAT_LR,
        adam_eps=1e-8,
        activation_checkpointing=True,
        keep_top_k=3,
        val_at_end=True,
    )
    assert t.optimizer_type is OptimizerType.ADAM_WITH_FLAT_LR
    assert t.adam_eps == 1e-8
    assert t.activation_checkpointing is True
    assert t.keep_top_k == 3
    assert t.val_at_end is True


@pytest.mark.parametrize("bad", [0.0, -1e-5])
def test_adam_eps_must_be_positive(bad: float) -> None:
    with pytest.raises(ValueError):
        DPOTraining(type="dpo", adam_eps=bad)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("learning_rate", 0.0),
        ("learning_rate", -1e-4),
        ("min_learning_rate", -1e-4),
        ("weight_decay", -0.01),
        ("adam_beta1", -0.1),
        ("adam_beta1", 1.0),
        ("adam_beta2", -0.1),
        ("adam_beta2", 1.0),
    ],
)
def test_optimizer_bounds(field: str, bad: float) -> None:
    kwargs: dict[str, Any] = {field: bad}
    with pytest.raises(ValueError):
        DPOTraining(type="dpo", **kwargs)


def test_keep_top_k_must_be_positive() -> None:
    with pytest.raises(ValueError):
        DPOTraining(type="dpo", keep_top_k=0)


def test_validate_for_training_accepts_consistent_single_gpu() -> None:
    # 1 GPU, no model parallelism, gb divisible by micro*dp → no error.
    job = _make_job_output(DPOTraining(type="dpo", batch_size=32, micro_batch_size=1))
    job.validate_for_training()


def test_validate_for_training_rejects_indivisible_model_parallel() -> None:
    # total_gpus=1 but tensor_parallel_size=2 → 1 % 2 != 0.
    job = _make_job_output(
        DPOTraining(type="dpo", parallelism=ParallelismParams(num_gpus_per_node=1, tensor_parallel_size=2)),
    )
    with pytest.raises(ValueError, match="must be divisible by tensor_parallel_size"):
        job.validate_for_training()


def test_validate_for_training_rejects_indivisible_batch() -> None:
    # total_gpus=2, mp=1 → data_parallel=2; batch_size=3 not divisible by micro(1)*dp(2).
    job = _make_job_output(
        DPOTraining(
            type="dpo",
            parallelism=ParallelismParams(num_gpus_per_node=2),
            batch_size=3,
            micro_batch_size=1,
        ),
    )
    with pytest.raises(ValueError, match="batch_size"):
        job.validate_for_training()


def test_dpo_output_must_be_full_weight_model() -> None:
    # DPO is full-weight; an adapter output is rejected at construction time.
    with pytest.raises(ValueError, match="full-weight model"):
        _make_job_output(DPOTraining(type="dpo"), out_type=OutputNameType.ADAPTER)


PINNED_IMAGE = "registry.example.com/envs/math@sha256:" + "a" * 64
IMAGE_ENV = {"image": PINNED_IMAGE, "config_paths": ["resources_servers/math/configs/math.yaml"]}


@pytest.mark.parametrize(
    ("training", "environment", "environment_image", "error"),
    [
        ({"type": "grpo"}, None, None, "exactly one of environment"),
        ({"type": "grpo"}, "default/env", IMAGE_ENV, "exactly one of environment"),
        ({"type": "grpo"}, "default/env", None, None),
        ({"type": "grpo"}, None, IMAGE_ENV, None),
        ({"type": "grpo"}, None, {"container_image": "math-env-1", "config_paths": IMAGE_ENV["config_paths"]}, None),
        ({"type": "dpo"}, None, IMAGE_ENV, "applies only to GRPO"),
    ],
)
def test_grpo_takes_one_environment(
    training: dict[str, Any], environment: str | None, environment_image: dict | None, error: str | None
) -> None:
    job = RlJobOutput.model_validate(
        {
            "model": "default/base",
            "dataset": "default/gym-data",
            "environment": environment,
            "environment_image": environment_image,
            "training": training,
            "output": _make_output().model_dump(),
        }
    )
    if error is None:
        job.validate_for_training()
    else:
        with pytest.raises(ValueError, match=error):
            job.validate_for_training()


@pytest.mark.parametrize(
    "environment_image",
    [
        {**IMAGE_ENV, "image": "registry.example.com/envs/math:latest"},
        {**IMAGE_ENV, "config_paths": []},
        {**IMAGE_ENV, "config_paths": ["/abs/config.yaml"]},
        {**IMAGE_ENV, "config_paths": ["../outside.yaml"]},
        {"config_paths": IMAGE_ENV["config_paths"]},
        {"container_image": "a/b/c", "config_paths": IMAGE_ENV["config_paths"]},
    ],
    ids=["unpinned", "no-configs", "absolute", "escapes", "no-image", "container-image-path"],
)
def test_environment_image_rejects_invalid(environment_image: dict) -> None:
    with pytest.raises(ValueError):
        GymEnvironmentImage.model_validate(environment_image)


def test_grpo_training_discriminator() -> None:
    t = GRPOTraining(type="grpo")
    assert t.type == "grpo"
    assert t.num_generations_per_prompt == 8
    assert t.finetuning_type == "all_weights"
    assert t.lora is None


def test_grpo_lora_defaults_params() -> None:
    t = GRPOTraining(type="grpo", finetuning_type="lora")
    assert t.lora is not None
    assert t.lora.rank == 16
    assert t.lora.alpha == 32


@pytest.mark.parametrize(
    ("training", "expected"),
    [
        ({"type": "dpo"}, 5e-6),
        ({"type": "grpo"}, 5e-6),
        ({"type": "grpo", "finetuning_type": "lora"}, 1e-5),
        ({"type": "grpo", "finetuning_type": "lora_merged"}, 1e-5),
        ({"type": "grpo", "finetuning_type": "lora", "learning_rate": 3e-5}, 3e-5),
        ({"type": "dpo", "learning_rate": 1e-6}, 1e-6),
    ],
)
def test_learning_rate_defaults_per_method(training: dict[str, Any], expected: float) -> None:
    model = DPOTraining if training["type"] == "dpo" else GRPOTraining
    assert model.model_validate(training).learning_rate == expected


def test_grpo_lora_default_rate_is_checked_against_min_learning_rate() -> None:
    """The LoRA default must be in place before the min-vs-peak check runs."""
    t = GRPOTraining.model_validate({"type": "grpo", "finetuning_type": "lora", "min_learning_rate": 9e-6})
    assert t.learning_rate == 1e-5


def test_grpo_schema_publishes_learning_rate_defaults() -> None:
    assert GRPOTraining.model_json_schema()[LEARNING_RATE_DEFAULTS_KEY] == GRPO_LEARNING_RATE_DEFAULTS


def test_grpo_advanced_knobs_default_to_current_behaviour() -> None:
    """Turning hardcoded values into settings must not move an unchanged job.

    The first three were fixed in the config compiler before they were fields; the
    rest are NeMo-RL's own defaults, which the compiler was already passing through.
    """
    t = GRPOTraining(type="grpo")

    assert t.normalize_rewards is True
    assert t.use_leave_one_out_baseline is True
    assert t.use_on_policy_kl_approximation is True
    assert t.use_importance_sampling_correction is True
    assert t.ratio_clip_c is None
    assert t.advantage_clip_low is None
    assert t.advantage_clip_high is None
    assert t.top_k is None


def test_grpo_dual_clip_must_exceed_one() -> None:
    """The loss asserts this at startup; rejecting it here fails the request instead."""
    with pytest.raises(ValueError, match="ratio_clip_c"):
        GRPOTraining(type="grpo", ratio_clip_c=1.0)


def test_grpo_rejects_an_inverted_advantage_clip_range() -> None:
    """Bounds that cross clip every advantage to one value and kill the gradient."""
    with pytest.raises(ValueError, match="advantage_clip_low"):
        GRPOTraining(type="grpo", advantage_clip_low=5.0, advantage_clip_high=-5.0)


def test_grpo_rejects_an_empty_advantage_clip_range() -> None:
    """Equal bounds are the same failure, and just as quiet."""
    with pytest.raises(ValueError, match="advantage_clip_low"):
        GRPOTraining(type="grpo", advantage_clip_low=1.0, advantage_clip_high=1.0)


def test_grpo_accepts_a_single_advantage_clip_bound() -> None:
    """Bounding one side is a real request; the pair check only applies to both."""
    assert GRPOTraining(type="grpo", advantage_clip_low=-5.0).advantage_clip_high is None
    assert GRPOTraining(type="grpo", advantage_clip_high=5.0).advantage_clip_low is None


def test_grpo_lora_rejects_params_with_all_weights() -> None:
    from nhx.rl.schemas import LoRAParams

    with pytest.raises(ValueError, match="lora must be omitted"):
        GRPOTraining(type="grpo", finetuning_type="all_weights", lora=LoRAParams(rank=8))


def test_router_aux_loss_coef_collides_with_hf_config_overrides() -> None:
    """Both write the same top-level key, and HuggingFace absorbs an unknown kwarg silently,
    so a losing setting shows up only as degraded accuracy many steps in."""
    with pytest.raises(ValueError, match="set both directly and inside hf_config_overrides"):
        GRPOTraining(
            type="grpo",
            router_aux_loss_coef=0.0,
            hf_config_overrides={"router_aux_loss_coef": 0.0},
        )


def test_router_aux_loss_coef_may_coexist_with_a_nested_override() -> None:
    """Only the top-level key collides. Nesting it under text_config is the Qwen3.5 case."""
    t = GRPOTraining(
        type="grpo",
        router_aux_loss_coef=0.0,
        hf_config_overrides={"text_config": {"router_aux_loss_coef": 0.0}},
    )
    assert t.router_aux_loss_coef == 0.0


def test_batching_defaults() -> None:
    t = GRPOTraining(type="grpo")
    assert t.batching_strategy is BatchingStrategy.DYNAMIC
    assert t.train_mb_tokens is None  # derived as max_seq_length * micro_batch_size
    assert t.sequence_length_round == 64


def test_sequence_packing_rejected_under_context_parallel_at_submit() -> None:
    """AutomodelPolicyWorker rejects packing under CP; fail the request, not the GPU job."""
    with pytest.raises(ValueError, match="not supported with context_parallel_size"):
        GRPOTraining(
            type="grpo",
            batching_strategy=BatchingStrategy.SEQUENCE_PACKING,
            parallelism=ParallelismParams(num_gpus_per_node=2, context_parallel_size=2),
        )


def test_sequence_packing_accepted_without_context_parallel() -> None:
    t = GRPOTraining(type="grpo", batching_strategy=BatchingStrategy.SEQUENCE_PACKING)
    assert t.batching_strategy is BatchingStrategy.SEQUENCE_PACKING
    assert t.parallelism.context_parallel_size == 1


def test_train_mb_tokens_rejected_below_max_seq_length() -> None:
    """A budget under max_seq_length leaves the longest rollout unable to fit anywhere."""
    with pytest.raises(ValueError, match="below max_seq_length"):
        GRPOTraining(type="grpo", max_seq_length=2048, train_mb_tokens=1024)


def test_train_mb_tokens_accepted_at_max_seq_length() -> None:
    t = GRPOTraining(type="grpo", max_seq_length=2048, train_mb_tokens=2048)
    assert t.train_mb_tokens == 2048


def test_batch_multiplier_rejected_below_one() -> None:
    """NeMo-RL's DAPO contract is float >= 1.0; values below that shrink the prompt pool."""
    with pytest.raises(ValueError, match="batch_multiplier"):
        GRPOTraining(type="grpo", use_dynamic_sampling=True, batch_multiplier=0.5)


def test_batch_multiplier_requires_dynamic_sampling() -> None:
    with pytest.raises(ValueError, match="use_dynamic_sampling"):
        GRPOTraining(type="grpo", batch_multiplier=2.0)


def test_batch_multiplier_accepted_with_dynamic_sampling() -> None:
    t = GRPOTraining(type="grpo", use_dynamic_sampling=True, batch_multiplier=1.5)
    assert t.batch_multiplier == 1.5


def test_context_and_sequence_parallel_rejected_under_tensor_parallel() -> None:
    with pytest.raises(ValueError, match="incompatible with sequence parallel"):
        ParallelismParams(num_gpus_per_node=4, tensor_parallel_size=2, context_parallel_size=2, sequence_parallel=True)


def test_context_parallel_with_sequence_parallel_ok_at_tp_one() -> None:
    p = ParallelismParams(num_gpus_per_node=2, context_parallel_size=2, sequence_parallel=True)
    assert p.tensor_parallel_size == 1


def test_leave_one_out_rejected_with_singleton_group() -> None:
    with pytest.raises(ValueError, match="num_generations_per_prompt >= 2"):
        GRPOTraining(type="grpo", num_generations_per_prompt=1)


def test_singleton_group_ok_without_leave_one_out() -> None:
    t = GRPOTraining(type="grpo", num_generations_per_prompt=1, use_leave_one_out_baseline=False)
    assert t.num_generations_per_prompt == 1


def test_min_learning_rate_cannot_exceed_peak() -> None:
    with pytest.raises(ValueError, match="min_learning_rate"):
        DPOTraining(type="dpo", learning_rate=1e-4, min_learning_rate=1e-3)


def test_negative_val_check_interval_rejected() -> None:
    with pytest.raises(ValueError):
        DPOTraining(type="dpo", val_check_interval=-1.0)


def test_use_triton_defaults_to_unset() -> None:
    """Unset is what lets the compiler resolve it from TP without overriding a caller."""
    from nhx.rl.schemas import LoRAParams

    assert LoRAParams().use_triton is None
    t = GRPOTraining(type="grpo", finetuning_type="lora")
    assert t.lora is not None and t.lora.use_triton is None


def test_triton_lora_rejected_with_tensor_parallelism() -> None:
    """The Triton kernels take raw tensors and TP makes them DTensors; NeMo-RL turns the
    pairing into a bare assert that fires only after the model loads."""
    from nhx.rl.schemas import LoRAParams

    with pytest.raises(ValueError, match="use_triton=true is incompatible"):
        GRPOTraining(
            type="grpo",
            finetuning_type="lora",
            lora=LoRAParams(rank=16, use_triton=True),
            parallelism=ParallelismParams(num_gpus_per_node=2, tensor_parallel_size=2),
        )


def test_triton_lora_accepted_without_tensor_parallelism() -> None:
    from nhx.rl.schemas import LoRAParams

    t = GRPOTraining(type="grpo", finetuning_type="lora", lora=LoRAParams(rank=16, use_triton=True))
    assert t.lora is not None and t.lora.use_triton is True


def test_triton_lora_explicitly_disabled_is_allowed_with_tensor_parallelism() -> None:
    """False is the value TP needs, so asking for it must not trip the same check."""
    from nhx.rl.schemas import LoRAParams

    t = GRPOTraining(
        type="grpo",
        finetuning_type="lora",
        lora=LoRAParams(rank=16, use_triton=False),
        parallelism=ParallelismParams(num_gpus_per_node=2, tensor_parallel_size=2),
    )
    assert t.lora is not None and t.lora.use_triton is False


def test_policy_backend_defaults_to_automodel() -> None:
    """LoRA and full weights both train on AutomodelPolicyWorker."""
    assert GRPOTraining(type="grpo").policy_backend is PolicyBackend.AUTOMODEL
    assert GRPOTraining(type="grpo", finetuning_type="lora").policy_backend is PolicyBackend.AUTOMODEL


def test_an_explicit_automodel_backend_is_kept() -> None:
    assert GRPOTraining(type="grpo", policy_backend=PolicyBackend.AUTOMODEL).policy_backend is PolicyBackend.AUTOMODEL


def test_policy_backend_has_no_megatron_or_dtensor_member() -> None:
    """The image prefetches MegatronPolicyWorker, and the compiler still emits an inert megatron_cfg.
    ``dtensor`` is not a second worker."""
    assert {b.value for b in PolicyBackend} == {"automodel"}


def test_automodel_backend_accepts_full_weight() -> None:
    """Automodel writes a consolidated HuggingFace tree the publisher can copy."""
    t = GRPOTraining(type="grpo", finetuning_type="all_weights", policy_backend=PolicyBackend.AUTOMODEL)
    assert t.policy_backend is PolicyBackend.AUTOMODEL
    assert t.finetuning_type == "all_weights"


def test_stored_dtensor_backend_reads_as_automodel() -> None:
    """Full-weight jobs persisted ``policy_backend: dtensor``. List and get revalidate that JSON."""
    t = GRPOTraining.model_validate({"type": "grpo", "finetuning_type": "all_weights", "policy_backend": "dtensor"})
    assert t.policy_backend is PolicyBackend.AUTOMODEL
    job = RlJobOutput.model_validate(
        {
            "model": "default/base",
            "dataset": "default/gym-data",
            "environment": "default/env",
            "training": {"type": "grpo", "finetuning_type": "all_weights", "policy_backend": "dtensor"},
            "output": {"name": "out", "type": "model", "fileset": "out-fs"},
        }
    )
    assert isinstance(job.training, GRPOTraining)
    assert job.training.policy_backend is PolicyBackend.AUTOMODEL


def test_grpo_lora_merged_trains_an_adapter_and_publishes_a_model() -> None:
    t = GRPOTraining(type="grpo", finetuning_type="lora_merged")
    assert t.lora is not None
    assert t.policy_backend is PolicyBackend.AUTOMODEL
    job = RlJobOutput(
        model="default/base",
        dataset="default/gym-data",
        environment="default/env",
        training=t,
        output=_make_output(out_type=OutputNameType.MODEL),
    )
    assert job.trains_lora_adapter is False


def test_grpo_lora_merged_rejects_adapter_output() -> None:
    with pytest.raises(ValueError, match="full-weight model"):
        RlJobOutput(
            model="default/base",
            dataset="default/gym-data",
            environment="default/env",
            training=GRPOTraining(type="grpo", finetuning_type="lora_merged"),
            output=_make_output(out_type=OutputNameType.ADAPTER),
        )


@pytest.mark.parametrize("stored", [True, False])
def test_stored_v4_compatible_is_dropped(stored: bool) -> None:
    """GRPO jobs persisted ``v4_compatible``. List and get revalidate that JSON."""
    job = RlJobOutput.model_validate(
        {
            "model": "default/base",
            "dataset": "default/gym-data",
            "environment": "default/env",
            "training": {"type": "grpo", "v4_compatible": stored},
            "output": {"name": "out", "type": "model", "fileset": "out-fs"},
        }
    )
    assert "v4_compatible" not in job.training.model_dump()


def test_grpo_lora_requires_adapter_output() -> None:
    with pytest.raises(ValueError, match="adapter"):
        RlJobOutput(
            model="default/base",
            dataset="default/gym-data",
            environment="default/env",
            training=GRPOTraining(type="grpo", finetuning_type="lora"),
            output=_make_output(out_type=OutputNameType.MODEL),
        )


def test_grpo_lora_accepts_adapter_output() -> None:
    job = RlJobOutput(
        model="default/base",
        dataset="default/gym-data",
        environment="default/env",
        training=GRPOTraining(type="grpo", finetuning_type="lora", lora=None),
        output=_make_output(out_type=OutputNameType.ADAPTER),
    )
    assert job.output.type is OutputNameType.ADAPTER
    job.validate_for_training()


def test_grpo_sampling_defaults_preserve_previous_behaviour() -> None:
    """These were hardcoded in the compiler; the defaults must reproduce them exactly."""
    t = GRPOTraining(type="grpo")
    assert t.temperature == 1.0
    # None means "use the whole context", which is what max_seq_length gave before.
    assert t.max_new_tokens is None


def test_grpo_rejects_greedy_temperature() -> None:
    """Temperature 0 makes every rollout in a group identical.

    GRPO's advantage is the spread of rewards within a prompt group. With no spread the
    advantage is zero for every sample and the run trains on nothing -- silently, since
    rewards still look plausible. Cheaper to reject at submit time than to discover after
    150 steps of flat loss.
    """
    with pytest.raises(ValueError):
        GRPOTraining(type="grpo", temperature=0.0)


def test_grpo_rejects_max_new_tokens_larger_than_context() -> None:
    with pytest.raises(ValueError, match="cannot exceed max_seq_length"):
        GRPOTraining(type="grpo", max_seq_length=2048, max_new_tokens=4096)


def test_grpo_accepts_max_new_tokens_up_to_the_context() -> None:
    t = GRPOTraining(type="grpo", max_seq_length=2048, max_new_tokens=2048)
    assert t.max_new_tokens == 2048


def _grpo_job(
    training: GRPOTraining,
    out_type: OutputNameType = OutputNameType.MODEL,
    integrations: Any = None,
) -> RlJobOutput:
    return RlJobOutput(
        model="default/base",
        dataset="default/gym-data",
        environment="default/env",
        training=training,
        integrations=integrations,
        output=_make_output(out_type=out_type),
    )


def test_expert_parallel_size_joins_the_model_parallel_divisor() -> None:
    """EP draws from the same world as TP/CP: NeMo-RL derives dp = world // (tp * cp * ep)."""
    job = _grpo_job(
        GRPOTraining(
            type="grpo",
            # EP is automodel-only, and automodel is LoRA-only, so an EP run is a LoRA run.
            finetuning_type="lora",
            parallelism=ParallelismParams(num_gpus_per_node=8, expert_parallel_size=3),
        ),
        OutputNameType.ADAPTER,
    )
    with pytest.raises(ValueError, match="expert_parallel_size"):
        job.validate_for_training()


def test_expert_parallel_size_accepted_when_it_divides_the_world() -> None:
    job = _grpo_job(
        GRPOTraining(
            type="grpo",
            finetuning_type="lora",
            parallelism=ParallelismParams(num_gpus_per_node=8, expert_parallel_size=8),
            batch_size=8,
            num_generations_per_prompt=8,
        ),
        OutputNameType.ADAPTER,
    )
    job.validate_for_training()


def test_expert_parallel_size_defaults_to_one() -> None:
    assert ParallelismParams().expert_parallel_size == 1


def test_vllm_expert_parallel_size_cannot_span_nodes() -> None:
    job = _grpo_job(
        GRPOTraining(
            type="grpo",
            parallelism=ParallelismParams(num_nodes=2, num_gpus_per_node=4),
            vllm_expert_parallel_size=8,
            batch_size=8,
            num_generations_per_prompt=8,
        ),
    )
    with pytest.raises(ValueError, match="vllm_expert_parallel_size"):
        job.validate_for_training()


def test_vllm_expert_parallel_must_match_resolved_tensor_parallel() -> None:
    """async_engine is always on, so EP 4 with a resolved TP of 1 fails inside vLLM."""
    job = _grpo_job(
        GRPOTraining(
            type="grpo",
            parallelism=ParallelismParams(num_gpus_per_node=4),
            vllm_expert_parallel_size=4,
            batch_size=4,
            num_generations_per_prompt=4,
        ),
    )
    with pytest.raises(ValueError, match="vllm_expert_parallel_size"):
        job.validate_for_training()


def test_vllm_expert_parallel_matching_tensor_parallel_is_accepted() -> None:
    job = _grpo_job(
        GRPOTraining(
            type="grpo",
            parallelism=ParallelismParams(num_gpus_per_node=4),
            vllm_tensor_parallel_size=4,
            vllm_expert_parallel_size=4,
            batch_size=4,
            num_generations_per_prompt=4,
        ),
    )
    job.validate_for_training()


def test_vllm_tensor_parallel_size_cannot_span_nodes() -> None:
    """One vLLM engine lives inside a node; TP above the node size is unsatisfiable."""
    job = _grpo_job(
        GRPOTraining(
            type="grpo",
            parallelism=ParallelismParams(num_nodes=2, num_gpus_per_node=4),
            vllm_tensor_parallel_size=8,
            batch_size=8,
            num_generations_per_prompt=8,
        ),
    )
    with pytest.raises(ValueError, match="cannot exceed num_gpus_per_node"):
        job.validate_for_training()


def test_vllm_tensor_parallel_size_must_divide_total_gpus() -> None:
    job = _grpo_job(
        GRPOTraining(
            type="grpo",
            parallelism=ParallelismParams(num_gpus_per_node=6),
            vllm_tensor_parallel_size=4,
            batch_size=6,
            num_generations_per_prompt=6,
        ),
    )
    with pytest.raises(ValueError, match="vllm_tensor_parallel_size"):
        job.validate_for_training()


def test_vllm_kwargs_rejects_hf_overrides() -> None:
    with pytest.raises(ValueError, match="hf_overrides"):
        GRPOTraining(type="grpo", vllm_kwargs={"hf_overrides": {"rope_scaling": {}}})


def test_vllm_kwargs_rejects_worker_owned_keys() -> None:
    with pytest.raises(ValueError, match="enable_prefix_caching"):
        GRPOTraining(type="grpo", vllm_kwargs={"enable_prefix_caching": False, "moe_backend": "triton"})


def test_vllm_kwargs_rejects_a_non_dict_mm_processor_kwargs() -> None:
    with pytest.raises(ValueError, match="mm_processor_kwargs must be a dict"):
        GRPOTraining(type="grpo", vllm_kwargs={"mm_processor_kwargs": "max_pixels=1"})


def test_vllm_kwargs_accepts_engine_options() -> None:
    t = GRPOTraining(type="grpo", vllm_kwargs={"moe_backend": "triton"})
    assert t.vllm_kwargs == {"moe_backend": "triton"}


def test_backend_settings_default_to_unset() -> None:
    """Unset means the compiler picks, so a plain job compiles without any of these."""
    t = GRPOTraining(type="grpo")
    assert t.vllm_tensor_parallel_size is None  # falls back to min(training tp, gpus per node)
    assert t.vllm_expert_parallel_size == 1
    assert t.vllm_gpu_memory_utilization == 0.5
    assert t.automodel_kwargs is None
    assert t.router_aux_loss_coef is None


def test_router_aux_loss_coef_accepts_zero() -> None:
    """0.0 is the value an MoE RL run actually wants, so it must survive validation."""
    assert GRPOTraining(type="grpo", router_aux_loss_coef=0.0).router_aux_loss_coef == 0.0


def test_no_validation_generations_knob_is_exposed() -> None:
    """NeMo-RL's validate() runs one rollout per validation row and has no per-prompt fan-out.

    ``grpo.GRPOConfig`` is ``extra="allow"``, so a ``num_val_generations_per_prompt`` key would
    be accepted and read by nothing. mean@k comes from repeating rows in validation.jsonl.
    """
    assert "num_val_generations_per_prompt" not in GRPOTraining.model_fields


def test_job_output_trains_lora_adapter_for_grpo_lora() -> None:
    job = RlJobOutput(
        model="default/base-model",
        dataset="default/gym",
        environment="default/my-env",
        training=GRPOTraining(type="grpo", finetuning_type="lora"),
        output=_make_output(out_type=OutputNameType.ADAPTER),
    )

    assert job.trains_lora_adapter is True


def test_job_output_does_not_train_lora_adapter_for_dpo() -> None:
    job = _make_job_output(DPOTraining(type="dpo"))

    assert job.trains_lora_adapter is False


def test_job_output_deployment_config_defaults_to_none() -> None:
    assert _make_job_output(DPOTraining(type="dpo")).deployment_config is None


def test_full_result_tables_default_off() -> None:
    """NeMo-RL's own reference configs ship it false; the payloads are large."""
    assert GRPOTraining(type="grpo").log_nemo_gym_full_result_tables is False


def test_full_result_tables_require_the_wandb_integration() -> None:
    """NeMo-RL gates on ``wandb_enabled AND the flag``, so without it this is a no-op."""
    job = _grpo_job(GRPOTraining(type="grpo", log_nemo_gym_full_result_tables=True))
    with pytest.raises(ValueError, match="requires the W&B integration"):
        job.validate_for_training()


def test_full_result_tables_accepted_with_the_wandb_integration() -> None:
    from nemo_helix_plugin.integrations import IntegrationsSpec, WandbIntegration

    job = _grpo_job(
        GRPOTraining(type="grpo", log_nemo_gym_full_result_tables=True),
        integrations=IntegrationsSpec(wandb=WandbIntegration(project="p")),
    )
    job.validate_for_training()


def test_router_recompute_override_rejected_under_moe_checkpointing() -> None:
    """NeMo-RL's Automodel defaults ignore_router_for_ac to False, so this would crash backward."""
    with pytest.raises(ValueError, match="ignore_router_for_ac=false"):
        GRPOTraining(
            type="grpo",
            policy_backend=PolicyBackend.AUTOMODEL,
            activation_checkpointing=True,
            parallelism=ParallelismParams(num_gpus_per_node=2, expert_parallel_size=2),
            moe_parallelizer={"ignore_router_for_ac": False},
        )


@pytest.mark.parametrize(
    ("activation_checkpointing", "expert_parallel_size", "moe_parallelizer"),
    [
        (False, 2, {"ignore_router_for_ac": False}),
        (True, 1, {"ignore_router_for_ac": False}),
        (True, 2, {"ignore_router_for_ac": True}),
        (True, 2, {"some_other_knob": 7}),
    ],
    ids=["no-checkpointing", "no-expert-parallelism", "explicit-true", "other-knob"],
)
def test_moe_parallelizer_accepted_when_the_router_is_saved_or_irrelevant(
    activation_checkpointing: bool, expert_parallel_size: int, moe_parallelizer: dict[str, Any]
) -> None:
    GRPOTraining(
        type="grpo",
        policy_backend=PolicyBackend.AUTOMODEL,
        activation_checkpointing=activation_checkpointing,
        parallelism=ParallelismParams(num_gpus_per_node=2, expert_parallel_size=expert_parallel_size),
        moe_parallelizer=moe_parallelizer,
    )
