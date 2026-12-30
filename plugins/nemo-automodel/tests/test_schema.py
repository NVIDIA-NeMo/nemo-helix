# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from typing import Any

import jsonschema
import pytest
from nemo_automodel_plugin.cli.inputs import load_job_json
from nemo_automodel_plugin.schema import (
    AUTOMODEL_LEARNING_RATE_DEFAULTS,
    AutomodelJobInput,
    AutomodelJobOutput,
    BackendSpec,
    DeploymentParams,
    ExportSpec,
    ModuleSelector,
    OptimizerSpec,
)
from nhx.customization_common.schema import LEARNING_RATE_DEFAULTS_KEY
from pydantic import ValidationError


def test_reject_output_model() -> None:
    with pytest.raises(ValueError, match="output_model"):
        AutomodelJobInput.model_validate(
            {
                "model": "llama",
                "dataset": {"training": "default/train"},
                "training": {"training_type": "sft"},
                "output_model": "old-field",
            },
        )


def test_the_removed_pixel_fields_are_rejected_not_ignored() -> None:
    with pytest.raises(ValueError, match="max_pixels"):
        AutomodelJobInput.model_validate(
            {
                "model": "llama",
                "dataset": {"training": "default/train"},
                "training": {"training_type": "sft", "max_pixels": 2_621_440},
            },
        )


def test_distillation_requires_teacher() -> None:
    with pytest.raises(ValueError, match="teacher_model"):
        AutomodelJobInput.model_validate(
            {
                "model": "llama",
                "dataset": {"training": "default/train"},
                "training": {"training_type": "distillation"},
            },
        )


def test_training_recipe_defaults_to_auto() -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "llama",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "finetuning_type": "all_weights"},
        }
    )

    assert spec.training.recipe == "auto"
    assert spec.optimizer.optimizer == "auto"


def test_export_precision_rejects_unverified_bf16() -> None:
    with pytest.raises(ValueError, match="precision"):
        ExportSpec.model_validate({"precision": "bf16"})


def test_legacy_embedding_block_is_rejected() -> None:
    with pytest.raises(ValueError, match="embedding"):
        AutomodelJobInput.model_validate(
            {
                "model": "llama",
                "dataset": {"training": "default/train"},
                "training": {
                    "training_type": "sft",
                    "finetuning_type": "all_weights",
                    "embedding": {"train_n_passages": 7},
                },
            }
        )


@pytest.mark.parametrize("optimizer", ["auto", "Adam", "AdamW", "FusedAdam"])
def test_optimizer_is_selectable(optimizer: str) -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "llama",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "finetuning_type": "all_weights"},
            "optimizer": {"optimizer": optimizer},
        }
    )

    assert spec.optimizer.optimizer == optimizer


def test_distillation_rejects_encoder_recipe() -> None:
    with pytest.raises(ValueError, match="only supports the sft recipe"):
        AutomodelJobInput.model_validate(
            {
                "model": "llama",
                "dataset": {"training": "default/train"},
                "training": {
                    "training_type": "distillation",
                    "teacher_model": "default/teacher",
                    "recipe": "cross_encoder",
                },
            }
        )


def test_distillation_auto_rejects_resolved_encoder_recipe() -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "embed",
            "dataset": {"training": "default/train"},
            "training": {
                "training_type": "distillation",
                "teacher_model": "default/teacher",
                "recipe": "auto",
            },
        }
    )
    with pytest.raises(ValueError, match="only supports the sft recipe"):
        spec.with_resolved_recipe("embedding")
    with pytest.raises(ValueError, match="only supports the sft recipe"):
        spec.with_resolved_recipe("cross_encoder")
    resolved = spec.with_resolved_recipe("causal_lm")
    assert resolved.training.recipe == "auto"


def test_an_encoder_recipe_rejects_unfreeze_modules_with_lora() -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "embed",
            "dataset": {"training": "default/train"},
            "training": {
                "training_type": "partial_sft",
                "finetuning_type": "lora_merged",
                "unfreeze_modules": [{"glob": "*pooler*"}],
            },
        }
    )
    with pytest.raises(ValueError, match="not supported for the bi_encoder recipe"):
        spec.with_resolved_recipe("embedding")
    assert spec.with_resolved_recipe("causal_lm").training.recipe == "auto"


def test_encoder_recipes_apply_nemotron_job_defaults() -> None:
    embed = AutomodelJobInput.model_validate(
        {
            "model": "embed",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "recipe": "bi_encoder", "finetuning_type": "all_weights"},
        }
    ).with_resolved_recipe("embedding")
    rerank = AutomodelJobInput.model_validate(
        {
            "model": "rerank",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "recipe": "cross_encoder", "finetuning_type": "all_weights"},
        }
    ).with_resolved_recipe("cross_encoder")

    assert embed.batch.global_batch_size == 256
    assert embed.batch.micro_batch_size == 8
    assert embed.optimizer.learning_rate == 1e-5
    assert embed.optimizer.warmup_steps == 5
    assert rerank.batch.global_batch_size == 128
    assert rerank.batch.micro_batch_size == 8
    assert rerank.optimizer.learning_rate == 3e-6
    assert rerank.optimizer.warmup_steps == 100


@pytest.mark.parametrize(
    ("training", "optimizer", "expected"),
    [
        ({"finetuning_type": "lora"}, {}, 5e-5),
        ({"finetuning_type": "lora_merged"}, {}, 5e-5),
        ({"finetuning_type": "all_weights"}, {}, 5e-6),
        ({"finetuning_type": "all_weights"}, {"learning_rate": 2e-5}, 2e-5),
    ],
)
def test_sft_learning_rate_defaults_follow_finetuning_type(
    training: dict[str, str], optimizer: dict[str, float], expected: float
) -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "base",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", **training},
            "optimizer": optimizer,
        }
    ).with_resolved_recipe("causal_lm")
    assert spec.optimizer.learning_rate == expected


def test_job_input_schema_publishes_learning_rate_defaults() -> None:
    schema = AutomodelJobInput.model_json_schema()
    assert schema[LEARNING_RATE_DEFAULTS_KEY] == AUTOMODEL_LEARNING_RATE_DEFAULTS


def test_forwarded_spec_keeps_the_learning_rate_unset_only_without_defaults() -> None:
    """A client that forwards a parsed spec must drop unset fields, or the LoRA default arrives as a choice."""
    spec = AutomodelJobInput.model_validate(
        {
            "model": "base",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "finetuning_type": "all_weights"},
        }
    )

    forwarded = AutomodelJobInput.model_validate(spec.model_dump(mode="json", exclude_unset=True))
    with_defaults = AutomodelJobInput.model_validate(spec.model_dump(mode="json"))

    assert forwarded.with_resolved_recipe("causal_lm").optimizer.learning_rate == 5e-6
    assert with_defaults.with_resolved_recipe("causal_lm").optimizer.learning_rate == 5e-5


def test_encoder_recipe_defaults_do_not_override_explicit_hparams() -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "embed",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "recipe": "bi_encoder", "finetuning_type": "all_weights"},
            "batch": {"global_batch_size": 16, "micro_batch_size": 2},
            "optimizer": {"learning_rate": 2e-5, "warmup_steps": 1},
        }
    ).with_resolved_recipe("embedding")
    assert spec.batch.global_batch_size == 16
    assert spec.batch.micro_batch_size == 2
    assert spec.optimizer.learning_rate == 2e-5
    assert spec.optimizer.warmup_steps == 1


def test_auto_recipe_does_not_apply_retrieval_defaults_until_resolved() -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "embed",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "recipe": "auto", "finetuning_type": "all_weights"},
        }
    )
    assert spec.batch.global_batch_size == 8
    assert spec.optimizer.learning_rate == 5e-5

    resolved = spec.with_resolved_recipe("embedding")
    assert spec.training.recipe == "auto"
    assert spec.batch.global_batch_size == 8
    assert resolved.training.recipe == "bi_encoder"
    assert resolved.batch.global_batch_size == 256
    assert resolved.optimizer.learning_rate == 1e-5
    assert resolved.optimizer.warmup_steps == 5


def test_cli_serialization_preserves_unset_fields_for_recipe_defaults(tmp_path) -> None:
    """A full dump reports every field as set, which suppressed the encoder defaults."""
    job = tmp_path / "job.json"
    job.write_text(
        json.dumps(
            {
                "model": "embed",
                "dataset": {"training": "default/train"},
                "training": {"training_type": "sft", "recipe": "bi_encoder", "finetuning_type": "all_weights"},
            }
        )
    )

    resolved = AutomodelJobInput.model_validate(json.loads(load_job_json(job))).with_resolved_recipe("embedding")

    assert resolved.batch.global_batch_size == 256
    assert resolved.batch.micro_batch_size == 8
    assert resolved.optimizer.learning_rate == 1e-5
    assert resolved.optimizer.warmup_steps == 5


def test_cli_serialization_still_carries_explicit_fields(tmp_path) -> None:
    job = tmp_path / "job.json"
    job.write_text(
        json.dumps(
            {
                "model": "embed",
                "dataset": {"training": "default/train"},
                "training": {"training_type": "sft", "recipe": "bi_encoder", "finetuning_type": "all_weights"},
                "batch": {"micro_batch_size": 2},
            }
        )
    )

    resolved = AutomodelJobInput.model_validate(json.loads(load_job_json(job))).with_resolved_recipe("embedding")

    assert resolved.batch.micro_batch_size == 2
    assert resolved.batch.global_batch_size == 256


def test_deployment_config_defaults_to_none() -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "meta/llama",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "finetuning_type": "lora"},
        }
    )
    assert spec.deployment_config is None


def test_deployment_config_accepts_string_ref_and_inline_params() -> None:
    base = {
        "model": "meta/llama",
        "dataset": {"training": "default/train"},
        "training": {"training_type": "sft", "finetuning_type": "lora"},
    }
    by_ref = AutomodelJobInput.model_validate({**base, "deployment_config": "shared/my-config"})
    assert by_ref.deployment_config == "shared/my-config"

    inline = AutomodelJobInput.model_validate({**base, "deployment_config": {"gpu": 2}})
    assert isinstance(inline.deployment_config, DeploymentParams)
    assert inline.deployment_config.gpu == 2
    assert inline.deployment_config.lora_enabled is True


def test_lora_adapter_rejects_lora_enabled_false() -> None:
    with pytest.raises(ValueError, match="lora_enabled must be true"):
        AutomodelJobInput.model_validate(
            {
                "model": "meta/llama",
                "dataset": {"training": "default/train"},
                "training": {"training_type": "sft", "finetuning_type": "lora"},
                "deployment_config": {"lora_enabled": False},
            }
        )


def test_merged_lora_allows_lora_enabled_false() -> None:
    """merge=True produces a full-weight model, so a non-LoRA deployment is fine."""
    spec = AutomodelJobInput.model_validate(
        {
            "model": "meta/llama",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "finetuning_type": "lora", "lora": {"merge": True}},
            "deployment_config": {"lora_enabled": False},
        }
    )
    assert spec.trains_standalone_lora_adapter() is False


def test_all_weights_allows_lora_enabled_false() -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "meta/llama",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "finetuning_type": "all_weights"},
            "deployment_config": {"lora_enabled": False},
        }
    )
    assert spec.trains_standalone_lora_adapter() is False


@pytest.mark.parametrize("gpu", [0, -1])
def test_deployment_config_rejects_non_positive_gpu(gpu: int) -> None:
    """Caught at submit, not at compile time where the task-side schema would reject it."""
    with pytest.raises(ValueError, match="greater than 0"):
        AutomodelJobInput.model_validate(
            {
                "model": "meta/llama",
                "dataset": {"training": "default/train"},
                "training": {"training_type": "sft", "finetuning_type": "lora"},
                "deployment_config": {"gpu": gpu},
            }
        )


def test_deployment_config_accepts_a_positive_gpu_count() -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "meta/llama",
            "dataset": {"training": "default/train"},
            "training": {"training_type": "sft", "finetuning_type": "lora"},
            "deployment_config": {"gpu": 1},
        }
    )

    assert isinstance(spec.deployment_config, DeploymentParams)
    assert spec.deployment_config.gpu == 1


def test_cli_serialization_carries_distributed_inbatch_negative(tmp_path) -> None:
    job = tmp_path / "job.json"
    job.write_text(
        json.dumps(
            {
                "model": "embed",
                "dataset": {"training": "default/train"},
                "training": {
                    "training_type": "sft",
                    "recipe": "bi_encoder",
                    "finetuning_type": "all_weights",
                    "retrieval": {"do_distributed_inbatch_negative": True},
                },
            }
        )
    )

    dumped = json.loads(load_job_json(job))
    assert dumped["training"]["retrieval"]["do_distributed_inbatch_negative"] is True

    spec = AutomodelJobInput.model_validate(dumped)
    assert spec.training.retrieval is not None
    assert spec.training.retrieval.do_distributed_inbatch_negative is True


def test_lora_rejects_both_module_filters() -> None:
    """Automodel's PeftConfig takes target_modules or exclude_modules, never both."""
    with pytest.raises(ValidationError, match="mutually exclusive"):
        AutomodelJobInput.model_validate(
            {
                "model": "qwen",
                "dataset": {"training": "default/train"},
                "training": {
                    "finetuning_type": "lora",
                    "lora": {"target_modules": ["*.q_proj"], "exclude_modules": ["*.out_proj"]},
                },
            }
        )


@pytest.mark.parametrize(
    "lora",
    [{"target_modules": ["*.q_proj"]}, {"exclude_modules": ["*.out_proj"]}, {}],
    ids=["target-only", "exclude-only", "neither"],
)
def test_lora_accepts_either_module_filter_alone(lora: dict[str, list[str]]) -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "qwen",
            "dataset": {"training": "default/train"},
            "training": {"finetuning_type": "lora", "lora": lora},
        }
    )
    assert spec.training.lora is not None


def test_backend_rejects_an_unknown_kernel() -> None:
    """The typed surface is the point: a bad value fails at submit, not in the container."""
    with pytest.raises(ValidationError, match="backend"):
        AutomodelJobInput.model_validate(
            {
                "model": "qwen",
                "dataset": {"training": "default/train"},
                "training": {"finetuning_type": "lora", "backend": {"experts": "not-a-kernel"}},
            }
        )


@pytest.mark.parametrize(
    "backend",
    [{"attn": "cudnn"}, {"dispatcher": "mok"}, {"dispatcher": "uccl_ep"}],
    ids=["attn-cudnn", "dispatcher-mok", "dispatcher-uccl-ep"],
)
def test_backend_rejects_kernels_the_training_image_cannot_run(backend: dict[str, str]) -> None:
    """Automodel has them, but none runs in a Customizer job.

    'mok' needs the mixture-of-kittens extra, which the nhx-automodel image does not install.
    'uccl_ep' needs the UCCL-EP library, which the image does not build (Automodel's image skips it too).
    'cudnn' attention exists only for a few sparse-attention models (GLM DSA, Qwen3.8 Flash-Next).
    """
    with pytest.raises(ValidationError, match="backend"):
        AutomodelJobInput.model_validate(
            {
                "model": "qwen",
                "dataset": {"training": "default/train"},
                "training": {"finetuning_type": "lora", "backend": backend},
            }
        )


def test_backend_rope_fusion_defaults_off_and_accepts_a_stored_null() -> None:
    """Automodel v0.7.0 forces it off; specs stored before the default changed carry null."""
    assert BackendSpec().rope_fusion is False
    assert BackendSpec.model_validate({"rope_fusion": None}).rope_fusion is None


@pytest.mark.parametrize(
    ("training", "error"),
    [
        (
            {
                "training_type": "partial_sft",
                "finetuning_type": "all_weights",
                "freeze_modules": [{"glob": "*.layers.0.*"}],
                "unfreeze_modules": [{"path": "lm_head"}],
            },
            None,
        ),
        ({"training_type": "partial_sft", "freeze_modules": [{"glob": "*.layers.0.*"}]}, None),
        (
            {
                "training_type": "partial_sft",
                "finetuning_type": "lora_merged",
                "unfreeze_modules": [{"path": "lm_head"}],
            },
            None,
        ),
        (
            {"training_type": "partial_sft", "unfreeze_modules": [{"path": "lm_head"}]},
            "unfreeze_modules with LoRA needs finetuning_type lora_merged",
        ),
        (
            {
                "training_type": "partial_distillation",
                "teacher_model": "default/teacher",
                "finetuning_type": "lora_merged",
                "unfreeze_modules": [{"path": "lm_head"}],
            },
            None,
        ),
        ({"training_type": "partial_sft"}, "needs freeze_modules or unfreeze_modules"),
        ({"training_type": "partial_distillation", "freeze_modules": [{"path": "lm_head"}]}, "teacher_model"),
        ({"freeze_modules": [{"glob": "*.layers.0.*"}]}, "need training_type partial_sft or partial_distillation"),
        (
            {"training_type": "distillation", "teacher_model": "default/teacher", "unfreeze_modules": [{"path": "x"}]},
            "need training_type partial_sft or partial_distillation",
        ),
        (
            {"training_type": "partial_sft", "freeze_modules": [{"path": "lm_head", "glob": "*.lm_head"}]},
            "exactly one",
        ),
        ({"training_type": "partial_sft", "freeze_modules": [{}]}, "exactly one"),
        ({"training_type": "partial_sft", "freeze_modules": [{"path": ""}]}, "at least 1"),
    ],
    ids=[
        "partial-full-weights-both",
        "partial-lora-freeze",
        "partial-lora-merged-unfreeze",
        "partial-unmerged-lora-unfreeze",
        "partial-distillation-lora-merged",
        "partial-without-selectors",
        "partial-distillation-without-teacher",
        "selectors-on-sft",
        "selectors-on-distillation",
        "path-and-glob",
        "neither",
        "empty-path",
    ],
)
def test_module_selectors(training: dict[str, object], error: str | None) -> None:
    """Selectors belong to the partial training types, which need at least one."""
    payload = {"model": "qwen", "dataset": {"training": "default/train"}, "training": training}
    if error is None:
        AutomodelJobInput.model_validate(payload)
    else:
        with pytest.raises(ValidationError, match=error):
            AutomodelJobInput.model_validate(payload)


@pytest.mark.parametrize(
    ("selector", "valid"),
    [({"path": "lm_head"}, True), ({"glob": "*.lm_head"}, True), ({}, False), ({"path": "a", "glob": "b"}, False)],
    ids=["path", "glob", "neither", "both"],
)
def test_module_selector_json_schema_matches_validator(selector: dict[str, str], valid: bool) -> None:
    """The published schema rejects exactly the selectors the validator rejects."""
    assert jsonschema.Draft202012Validator(ModuleSelector.model_json_schema()).is_valid(selector) is valid
    if valid:
        ModuleSelector.model_validate(selector)
    else:
        with pytest.raises(ValidationError, match="exactly one"):
            ModuleSelector.model_validate(selector)


@pytest.mark.parametrize(
    ("training", "match"),
    [
        ({"tokenizer_backend": "huggingface"}, "tokenizer_backend"),
        ({"recipe": "cross_encoder", "finetuning_type": "all_weights", "retrieval": {"temperature": 0}}, "temperature"),
    ],
    ids=["unknown-tokenizer-backend", "zero-temperature"],
)
def test_new_training_fields_fail_at_submit(training: dict[str, object], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        AutomodelJobInput.model_validate(
            {"model": "qwen", "dataset": {"training": "default/train"}, "training": training}
        )


def test_backend_rejects_an_unknown_field() -> None:
    with pytest.raises(ValidationError, match="Extra inputs"):
        AutomodelJobInput.model_validate(
            {
                "model": "qwen",
                "dataset": {"training": "default/train"},
                "training": {"finetuning_type": "lora", "backend": {"dispatchr": "deepep"}},
            }
        )


def test_backend_accepts_the_moe_recipe_combination() -> None:
    spec = AutomodelJobInput.model_validate(
        {
            "model": "qwen",
            "dataset": {"training": "default/train"},
            "training": {
                "finetuning_type": "lora",
                "backend": {
                    "attn": "te",
                    "linear": "torch",
                    "rms_norm": "torch_fp32",
                    "experts": "gmm",
                    "dispatcher": "deepep",
                    "enable_hf_state_dict_adapter": True,
                },
            },
        }
    )
    assert spec.training.backend is not None
    assert spec.training.backend.dispatcher == "deepep"
    # Unset fields stay None so Automodel's hardware-aware defaults survive.
    assert spec.training.backend.rope is None


def test_pipeline_schedule_rejects_an_unknown_rounding_mode() -> None:
    with pytest.raises(ValidationError, match="pipeline"):
        AutomodelJobInput.model_validate(
            {
                "model": "qwen",
                "dataset": {"training": "default/train"},
                "training": {"finetuning_type": "lora"},
                "parallelism": {"pipeline": {"round_virtual_stages_to_pp_multiple": "sideways"}},
            }
        )


@pytest.mark.parametrize(
    ("dataset", "training", "match"),
    [
        ({"training": "default/train", "validation": "default/val"}, {"training_type": "sft"}, "validation"),
        (
            {"training": "default/train"},
            {"training_type": "sft", "retrieval": {"export": {"pooling": "avg"}}},
            "Set training.retrieval.pooling",
        ),
    ],
    ids=["validation-fileset", "export-pooling"],
)
def test_a_removed_field_is_rejected(dataset: dict[str, Any], training: dict[str, Any], match: str) -> None:
    """Validation files live in the dataset fileset, and ONNX pools the way the model trained."""
    with pytest.raises(ValidationError, match=match):
        AutomodelJobInput.model_validate({"model": "llama", "dataset": dataset, "training": training})


@pytest.mark.parametrize(
    ("dataset", "export", "backend"),
    [
        ({"training": "default/train", "validation": None}, None, None),
        ({"training": "default/train", "validation": "default/val"}, None, None),
        ({"training": "default/train"}, {"primary": "hf", "pooling": "avg", "normalize": True}, None),
        ({"training": "default/train"}, None, {"dispatcher": "uccl_ep", "attn": "te"}),
    ],
    ids=["validation-null", "validation-reference", "export-pooling", "dispatcher-uccl-ep"],
)
def test_a_stored_job_with_a_removed_field_still_renders(
    dataset: dict[str, Any], export: dict | None, backend: dict | None
) -> None:
    """Jobs stored before ``dataset.validation``, ``export.pooling``/``normalize`` or ``uccl_ep`` were removed."""
    training: dict[str, Any] = {"training_type": "sft"}
    if export is not None:
        training["retrieval"] = {"export": export}
    if backend is not None:
        training["backend"] = backend
    stored = {
        "model": "default/base",
        "dataset": dataset,
        "training": training,
        "schedule": {"epochs": 1},
        "batch": {"global_batch_size": 4, "micro_batch_size": 1},
        "optimizer": {},
        "parallelism": {},
        "output": {"name": "out", "type": "adapter", "fileset": "out-fs"},
    }

    job = AutomodelJobOutput.model_validate(stored)

    assert "validation" not in job.dataset.model_dump()
    if export is not None:
        assert job.training.retrieval is not None and job.training.retrieval.export is not None
        assert job.training.retrieval.export.primary == "hf"
    if backend is not None:
        assert job.training.backend is not None
        assert job.training.backend.dispatcher is None and job.training.backend.attn == "te"


def test_fused_adam_options_are_typed_and_need_the_fused_adam_optimizer() -> None:
    options = {"master_weights": True, "store_param_remainders": True}
    spec = OptimizerSpec(optimizer="FusedAdam", fused_adam=options)
    assert spec.fused_adam is not None and spec.fused_adam.store_param_remainders is True
    assert OptimizerSpec().fused_adam is None
    with pytest.raises(ValidationError, match="require optimizer 'FusedAdam'"):
        OptimizerSpec(optimizer="AdamW", fused_adam=options)
    with pytest.raises(ValidationError, match="store_param_remainders requires master_weights"):
        OptimizerSpec(optimizer="FusedAdam", fused_adam={"store_param_remainders": True})
    with pytest.raises(ValidationError):
        OptimizerSpec(optimizer="FusedAdam", fused_adam={"_target_": "os.system"})
    job = {
        "model": "llama",
        "dataset": {"training": "default/train"},
        "optimizer": {"optimizer": "FusedAdam", "fused_adam": options},
    }
    AutomodelJobInput.model_validate({**job, "training": {"finetuning_type": "all_weights", "precision": "bf16"}})
    with pytest.raises(ValidationError, match="requires bf16 weights"):
        AutomodelJobInput.model_validate({**job, "training": {"finetuning_type": "all_weights", "precision": "fp16"}})


_FUSED_JOB = {"model": "llama", "dataset": {"training": "default/train"}}


def test_the_fused_loss_is_off_by_default_and_accepted_for_text_sft() -> None:
    assert AutomodelJobInput.model_validate({**_FUSED_JOB, "training": {}}).training.fused_linear_cross_entropy is False
    for precision in (None, "bf16", "fp16"):
        training = {"fused_linear_cross_entropy": True, **({"precision": precision} if precision else {})}
        job = AutomodelJobInput.model_validate({**_FUSED_JOB, "training": training})
        assert job.training.fused_linear_cross_entropy is True


@pytest.mark.parametrize(
    ("job", "match"),
    [
        (
            {
                "training": {
                    "training_type": "distillation",
                    "teacher_model": "default/teacher",
                    "fused_linear_cross_entropy": True,
                }
            },
            "distillation",
        ),
        ({"training": {"recipe": "bi_encoder", "fused_linear_cross_entropy": True}}, "bi_encoder"),
        ({"training": {"recipe": "cross_encoder", "fused_linear_cross_entropy": True}}, "cross_encoder"),
        ({"training": {"precision": "fp32", "fused_linear_cross_entropy": True}}, "bf16 or fp16"),
        ({"training": {"precision": "fp8", "fused_linear_cross_entropy": True}}, "bf16 or fp16"),
        (
            {
                "training": {"fused_linear_cross_entropy": True},
                "parallelism": {"num_gpus_per_node": 2, "tensor_parallel_size": 2},
            },
            "tensor parallelism",
        ),
    ],
    ids=["distillation", "bi-encoder", "cross-encoder", "fp32", "fp8", "tensor-parallel"],
)
def test_the_fused_loss_is_rejected_where_it_cannot_run(job: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        AutomodelJobInput.model_validate({**_FUSED_JOB, **job})


@pytest.mark.parametrize("head_type", ["embedding", "cross_encoder"])
def test_the_fused_loss_is_rejected_for_an_encoder_resolved_from_the_checkpoint(head_type: str) -> None:
    job = AutomodelJobInput.model_validate({**_FUSED_JOB, "training": {"fused_linear_cross_entropy": True}})

    with pytest.raises(ValueError, match="fused_linear_cross_entropy"):
        job.with_resolved_recipe(head_type)
    assert job.with_resolved_recipe("causal_lm").training.fused_linear_cross_entropy is True
