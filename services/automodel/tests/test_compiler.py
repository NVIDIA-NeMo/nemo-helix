# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.deployment import DeploymentParams, ToolCallParams
from nemo_helix_plugin.jobs.providers import DistributedGPUExecutionProvider, GPUExecutionProvider
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nemo_helix_plugin.models.types import ModelEntity
from nhx.automodel.adapter import automodel_spec_to_compiler_output
from nhx.automodel.api.v2.jobs.schemas import (
    CustomizationJobOutput,
    DistillationTraining,
    ExportParams,
    LoRAParams,
    ModuleSelectorParams,
    OutputResponse,
    RetrievalParams,
    SFTTraining,
    ValidationError,
)
from nhx.automodel.app.jobs.compiler import _build_file_download_config
from nhx.automodel.compile import platform_job_config_compiler
from nhx.automodel.entities.values import CheckpointSelection, FusedAdamOptions, OutputNameType
from nhx.automodel.images import get_tasks_image, get_training_image
from nhx.common.entities.utils import get_random_id
from nhx.common.jobs.exceptions import HelixJobCompilationError
from nhx.customization_common.schemas.file_io import model_upload_lifecycle
from nhx.customization_common.service.platform_client import AsyncCustomizationHelixClients


def _adapter_lookup(platform: AsyncCustomizationHelixClients) -> AsyncMock:
    """The mocked ``get_adapter`` on a test platform client."""
    return cast(AsyncMock, platform.models.get_adapter)


def _make_mock_model_entity(
    workspace: str = "default",
    name: str = "test-target",
    fileset: str | None = "default/base-model",
) -> ModelEntity:
    return ModelEntity(
        id=get_random_id("model"),
        workspace=workspace,
        name=name,
        fileset=fileset,
        trust_remote_code=False,
        finetuning_type=None,
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )


def _no_in_flight_jobs() -> MagicMock:
    """Jobs client whose in-flight output-name check finds no pending or running job."""
    page = MagicMock()
    page.items.return_value.__aiter__.return_value = []
    jobs = MagicMock()
    jobs.list_jobs = AsyncMock(return_value=page)
    return jobs


@pytest.fixture
def platform_clients() -> AsyncCustomizationHelixClients:
    models = AsyncMock()
    # Default to "no adapter with this output name exists", which is what every test that is
    # not about adapter re-parenting assumes.
    models.get_adapter.side_effect = _not_found()
    return AsyncCustomizationHelixClients(files=AsyncMock(), models=models, jobs=_no_in_flight_jobs())


def _not_found() -> NotFoundError:
    return NotFoundError(httpx.Response(status_code=404, request=httpx.Request("GET", "http://test")))


def _adapter_on(model_ref: str | None) -> Any:
    adapter = MagicMock()
    adapter.model = model_ref
    response = MagicMock()
    response.data.return_value = adapter
    return response


def _output(*, output_type: OutputNameType = OutputNameType.ADAPTER) -> OutputResponse:
    return OutputResponse(name="out", type=output_type, fileset="out-fs")


def _executor_container(step: Any) -> Any:
    """CPU/GPU executors have a container; subprocess does not. Tests only compile the former."""
    executor = step.executor if hasattr(step, "executor") else step["executor"]
    container = getattr(executor, "container", None)
    if container is None and isinstance(executor, dict):
        container = executor.get("container")
    assert container is not None, "expected a container-backed execution provider"
    return container


def _make_job_output() -> CustomizationJobOutput:
    return CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(
            peft=LoRAParams(rank=8, alpha=32, merge=False),
            learning_rate=1e-4,
            batch_size=4,
            micro_batch_size=1,
            max_seq_length=2048,
        ),
        output=_output(),
    )


def test_build_file_download_config_rejects_missing_model_fileset() -> None:
    with pytest.raises(HelixJobCompilationError, match="has no fileset"):
        _build_file_download_config(_make_job_output(), _make_mock_model_entity(fileset=None))


def test_compile_training_step_carries_pass2_fields() -> None:
    """Pass-2 hyperparameters on the v2 SFTTraining reach the internal TrainingStepConfig."""
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(
            peft=LoRAParams(rank=8, alpha=32, merge=False, exclude_modules=["*.out_proj"], use_triton=False),
            learning_rate=1e-4,
            adam_eps=1e-6,
            optimizer="FusedAdam",
            fused_adam=FusedAdamOptions(master_weights=True, store_param_remainders=True),
            lr_decay_style="linear",
            attn_implementation="flash_attention_2",
            batch_size=4,
            micro_batch_size=1,
            sequence_packing=True,
            sequence_packing_max_samples=256,
            max_seq_length=2048,
            mask_generation_prompt=True,
            type="partial_sft",
            freeze_modules=[ModuleSelectorParams(glob="*.layers.0.*")],
        ),
        output=_output(),
    )
    step = compile_training_step(job_output, base_env=[], me=_make_mock_model_entity())
    cfg = step.config if hasattr(step, "config") else step["config"]

    assert cfg["dataset"]["mask_generation_prompt"] is True
    assert cfg["training"]["training_type"] == "partial_sft"
    assert cfg["training"]["freeze_modules"] == [{"path": None, "glob": "*.layers.0.*"}]
    assert cfg["training"]["unfreeze_modules"] is None
    assert cfg["model"]["tokenizer_backend"] is None
    assert cfg["optimizer"]["optimizer_name"] == "FusedAdam"
    assert cfg["optimizer"]["fused_adam"] == {
        "master_weights": True,
        "store_param_remainders": True,
        "adam_w_mode": True,
    }
    assert cfg["optimizer"]["lr_decay_style"] == "linear"
    assert cfg["optimizer"]["eps"] == 1e-6
    assert cfg["model"]["attn_implementation"] == "flash_attention_2"
    assert cfg["batch"]["sequence_packing_max_samples"] == 256
    assert cfg["training"]["lora"]["exclude_modules"] == ["*.out_proj"]
    assert cfg["training"]["lora"]["use_triton"] is False


@pytest.mark.parametrize(
    ("peft", "output_type", "shm_size"),
    [
        (None, OutputNameType.MODEL, "64Gi"),
        (LoRAParams(rank=8, alpha=32, merge=False), OutputNameType.ADAPTER, "8Gi"),
    ],
)
def test_compile_training_step_sets_shm_by_finetuning_type(
    peft: LoRAParams | None, output_type: OutputNameType, shm_size: str
) -> None:
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(peft=peft, learning_rate=1e-4, batch_size=4, micro_batch_size=1, max_seq_length=2048),
        output=_output(output_type=output_type),
    )
    step = compile_training_step(job_output, base_env=[], me=_make_mock_model_entity())
    executor = step.executor
    assert isinstance(executor, (GPUExecutionProvider, DistributedGPUExecutionProvider))
    assert executor.resources.shm_size == shm_size


def test_the_training_step_can_pause_within_the_configured_deadline() -> None:
    """Pause is rejected for a step without a deadline, so training declares one."""
    from nhx.automodel.app.jobs.training.compiler import compile_training_step
    from nhx.automodel.config import config

    step = compile_training_step(_make_job_output(), base_env=[], me=_make_mock_model_entity())

    assert step.lifecycle is not None
    assert step.lifecycle.pause_deadline_seconds == config.training_pause_deadline_seconds > 0


def test_compile_training_step_carries_explicit_cross_encoder_recipe() -> None:
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(
            recipe="cross_encoder",
            peft=None,
            batch_size=4,
            micro_batch_size=1,
        ),
        output=_output(output_type=OutputNameType.MODEL),
    )

    step = compile_training_step(job_output, base_env=[], me=_make_mock_model_entity())
    cfg = step.config if hasattr(step, "config") else step["config"]

    assert cfg["training"]["recipe"] == "cross_encoder"


def test_compile_training_step_carries_retrieval_config() -> None:
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(
            recipe="bi_encoder",
            peft=None,
            checkpoint_selection=CheckpointSelection.BOTH,
            batch_size=4,
            micro_batch_size=1,
            retrieval=RetrievalParams(
                train_n_passages=7,
                query_prefix="query: ",
                passage_prefix="passage: ",
                query_max_length=256,
                do_distributed_inbatch_negative=True,
                temperature=0.05,
                export=ExportParams(primary="hf", opset=18),
            ),
            tokenizer_backend="transformers_auto",
        ),
        output=_output(output_type=OutputNameType.MODEL),
    )

    step = compile_training_step(job_output, base_env=[], me=_make_mock_model_entity())
    cfg = step.config if hasattr(step, "config") else step["config"]

    assert cfg["model"]["tokenizer_backend"] == "transformers_auto"
    assert cfg["retrieval"]["temperature"] == 0.05
    assert cfg["retrieval"]["train_n_passages"] == 7
    assert cfg["retrieval"]["query_prefix"] == "query: "
    assert cfg["retrieval"]["passage_prefix"] == "passage: "
    assert cfg["retrieval"]["query_max_length"] == 256
    assert cfg["retrieval"]["do_distributed_inbatch_negative"] is True
    assert cfg["retrieval"]["export"]["primary"] == "hf"
    assert cfg["retrieval"]["export"]["opset"] == 18
    assert cfg["schedule"]["checkpoint_selection"] == "both"


def test_sft_training_applies_nemotron_defaults_for_encoder_recipes() -> None:
    embed = SFTTraining.model_validate({"recipe": "bi_encoder"}).with_resolved_recipe("bi_encoder")
    rerank = SFTTraining.model_validate({"recipe": "cross_encoder"}).with_resolved_recipe("cross_encoder")
    sft = SFTTraining.model_validate({"recipe": "sft"}).with_resolved_recipe("sft")

    assert embed.batch_size == 256
    assert embed.micro_batch_size == 8
    assert embed.learning_rate == 1e-5
    assert embed.warmup_steps == 5
    assert rerank.batch_size == 128
    assert rerank.micro_batch_size == 8
    assert rerank.learning_rate == 3e-6
    assert rerank.warmup_steps == 100
    assert sft.batch_size == 32
    assert sft.learning_rate == 1e-4
    assert sft.warmup_steps == 0


def test_sft_training_encoder_defaults_do_not_override_explicit_hparams() -> None:
    training = SFTTraining.model_validate(
        {"recipe": "bi_encoder", "batch_size": 16, "learning_rate": 2e-5, "warmup_steps": 1}
    ).with_resolved_recipe("bi_encoder")
    assert training.batch_size == 16
    assert training.learning_rate == 2e-5
    assert training.warmup_steps == 1


@pytest.mark.parametrize(
    "selectors",
    [{}, {"type": "partial_distillation", "freeze_modules": [{"glob": "*.layers.0.*"}]}],
    ids=["distillation", "partial-distillation"],
)
def test_distillation_with_resolved_recipe_rejects_encoder_recipes(selectors: dict[str, object]) -> None:
    training = DistillationTraining.model_validate({"recipe": "auto", "teacher_model": "default/teacher", **selectors})
    with pytest.raises(ValueError, match="only supports the sft recipe"):
        training.with_resolved_recipe("bi_encoder")
    resolved = training.with_resolved_recipe("sft")
    assert resolved.recipe == "sft"


@pytest.mark.parametrize(
    ("model", "fields", "error"),
    [
        (SFTTraining, {"type": "partial_sft"}, "needs freeze_modules or unfreeze_modules"),
        (
            DistillationTraining,
            {"type": "partial_distillation", "teacher_model": "default/teacher"},
            "needs freeze_modules or unfreeze_modules",
        ),
        (
            SFTTraining,
            {"freeze_modules": [{"path": "lm_head"}]},
            "need training type partial_sft or partial_distillation",
        ),
        (
            DistillationTraining,
            {"teacher_model": "default/teacher", "unfreeze_modules": [{"path": "lm_head"}]},
            "need training type partial_sft or partial_distillation",
        ),
    ],
    ids=[
        "partial-sft-without-selectors",
        "partial-distillation-without-selectors",
        "selectors-on-sft",
        "selectors-on-distillation",
    ],
)
def test_module_selectors_belong_to_the_partial_training_types(
    model: type[SFTTraining | DistillationTraining], fields: dict[str, object], error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        model.model_validate(fields)


def test_resolve_training_recipe_auto_uses_cross_encoder_head() -> None:
    from nhx.automodel.app.jobs.training.compiler import _resolve_training_recipe
    from nhx.automodel.app.jobs.training.schemas import TrainingRecipe

    me = Mock()
    me.spec.model_fields_set = {"head_type"}
    me.spec.head_type = "cross_encoder"
    assert _resolve_training_recipe(me, "auto") == TrainingRecipe.CROSS_ENCODER


def test_compile_training_step_applies_retrieval_defaults_after_auto_resolution() -> None:
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    me = _make_mock_model_entity()
    me.spec = Mock()
    me.spec.model_fields_set = {"head_type"}
    me.spec.head_type = "embedding"
    me.spec.chat_template = None
    me.spec.checkpoint_model_name = None
    me.spec.moe_config = None
    me.spec.family = None
    me.spec.is_chat = False

    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(recipe="auto"),
        output=_output(output_type=OutputNameType.MODEL),
    )
    step = compile_training_step(job_output, base_env=[], me=me)
    cfg = step.config if hasattr(step, "config") else step["config"]
    assert cfg["training"]["recipe"] == "bi_encoder"
    assert cfg["batch"]["global_batch_size"] == 256
    assert cfg["optimizer"]["learning_rate"] == 1e-5
    assert cfg["optimizer"]["warmup_steps"] == 5


def test_compile_training_step_copies_recorded_vision_traits() -> None:
    from nemo_helix_plugin.models.types import ModelSpec
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    me = _make_mock_model_entity()
    me.spec = ModelSpec.model_construct(
        has_vision_tower=True,
        has_audio_tower=False,
        num_experts=None,
        num_nextn_predict_layers=None,
        checkpoint_model_name="Qwen2_5_VLForConditionalGeneration",
        head_type="causal_lm",
        chat_template=None,
        moe_config=None,
        family="qwen2_5_vl",
        is_chat=True,
        is_embedding_model=False,
    )
    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(recipe="sft"),
        output=_output(output_type=OutputNameType.MODEL),
    )

    step = compile_training_step(job_output, base_env=[], me=me)
    cfg = step.config if hasattr(step, "config") else step["config"]

    assert cfg["model"]["has_vision_tower"] is True
    assert cfg["model"]["checkpoint_model_name"] == "Qwen2_5_VLForConditionalGeneration"


def _super_vl_entity(processor_keys: list[str]) -> ModelEntity:
    from nemo_helix_plugin.models.types import ModelSpec

    me = _make_mock_model_entity()
    me.spec = ModelSpec.model_construct(
        has_vision_tower=True,
        vision_patch_size=32,
        vision_processor_keys=processor_keys,
        has_audio_tower=False,
        checkpoint_model_name="NemotronHForCausalLM",
        head_type="causal_lm",
        chat_template=None,
        moe_config=None,
        is_chat=True,
        is_embedding_model=False,
    )
    return me


# Nemotron 3.5 Super VL processor_config.json: patch counts, no ``size``.
_PATCH_COUNT_PROCESSOR = ["patch_size", "min_num_patches", "max_num_patches", "downsample_ratio"]


def _vision_job(**training_fields) -> CustomizationJobOutput:
    return CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(recipe="sft", max_seq_length=8192, **training_fields),
        output=_output(output_type=OutputNameType.MODEL),
    )


def test_processor_arguments_reach_the_training_step() -> None:
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    job = _vision_job(processor_arguments={"min_num_patches": 256, "max_num_patches": 2304})

    step = compile_training_step(job, base_env=[], me=_super_vl_entity(_PATCH_COUNT_PROCESSOR))

    assert step.config["model"]["processor_kwargs"] == {"min_num_patches": 256, "max_num_patches": 2304}


def test_a_processor_argument_the_processor_does_not_read_is_rejected() -> None:
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    job = _vision_job(processor_arguments={"max_pixels": 589_824})

    with pytest.raises(HelixJobCompilationError, match="not read by this model's processor"):
        compile_training_step(job, base_env=[], me=_super_vl_entity(_PATCH_COUNT_PROCESSOR))


def _text_moe_entity(architecture: str) -> ModelEntity:
    from nemo_helix_plugin.models.types import ModelSpec

    me = _make_mock_model_entity()
    me.spec = ModelSpec.model_construct(
        has_vision_tower=False,
        has_audio_tower=False,
        num_experts=8,
        checkpoint_model_name=architecture,
        head_type="causal_lm",
        chat_template=None,
        moe_config=None,
        is_embedding_model=False,
    )
    return me


def _text_moe_job(*, expert_parallel_size: int | None = None, num_gpus_per_node: int = 8) -> CustomizationJobOutput:
    parallelism: dict[str, int] = {"num_gpus_per_node": num_gpus_per_node}
    if expert_parallel_size is not None:
        parallelism["expert_parallel_size"] = expert_parallel_size
    return CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(recipe="sft", parallelism=parallelism),
        output=_output(output_type=OutputNameType.MODEL),
    )


def test_compile_training_step_allows_unregistered_text_moe_without_expert_parallel() -> None:
    """An architecture outside Automodel's map keeps the Hugging Face path."""
    from nhx.automodel.app.jobs.training import compiler

    step = compiler.compile_training_step(
        _text_moe_job(),
        base_env=[],
        me=_text_moe_entity("MixtralForCausalLM"),
    )
    cfg = step.config if hasattr(step, "config") else step["config"]

    assert cfg["model"]["num_experts"] == 8
    assert cfg["parallelism"]["expert_parallel_size"] is None


@pytest.mark.parametrize(
    ("dispatcher", "num_gpus_per_node", "expert_parallel_size", "rejected"),
    [("deepep", 4, 8, True), ("deepep", 8, 16, False), ("deepep", 4, 4, False), ("hybridep", 4, 8, False)],
    ids=["deepep-across-partial-nodes", "deepep-across-full-nodes", "deepep-within-node", "hybridep-across-nodes"],
)
def test_validate_for_training_rejects_deepep_across_partial_nodes(
    dispatcher: str, num_gpus_per_node: int, expert_parallel_size: int, rejected: bool
) -> None:
    """DeepEP takes every 8 consecutive ranks as one NVLink domain; HybridEP detects the domain size."""
    job = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(
            recipe="sft",
            parallelism={
                "num_nodes": 2,
                "num_gpus_per_node": num_gpus_per_node,
                "expert_parallel_size": expert_parallel_size,
            },
            backend={"dispatcher": dispatcher},
        ),
        output=_output(output_type=OutputNameType.MODEL),
    )
    if not rejected:
        job.validate_for_training()
        return
    with pytest.raises(ValidationError, match="dispatcher 'deepep' cannot split an expert group"):
        job.validate_for_training()


def test_compile_training_step_rejects_registered_text_moe_without_expert_parallel() -> None:
    """A registered text MoE fails before the download step reserves GPUs."""
    from nhx.automodel.app.jobs.training import compiler

    with pytest.raises(HelixJobCompilationError, match="expert_parallel_size"):
        compiler.compile_training_step(
            _text_moe_job(),
            base_env=[],
            me=_text_moe_entity("NemotronHForCausalLM"),
        )


@pytest.mark.parametrize(
    ("has_vision_tower", "training", "match"),
    [
        (
            True,
            DistillationTraining.model_validate({"recipe": "sft", "teacher_model": "default/teacher"}),
            "distillation",
        ),
        (True, SFTTraining(recipe="sft", tokenizer_backend="nemo_wrapped_auto"), "tokenizer_backend"),
        (True, SFTTraining(recipe="sft", mask_generation_prompt=True), "mask_generation_prompt"),
        (False, SFTTraining(recipe="bi_encoder", mask_generation_prompt=True), "mask_generation_prompt"),
    ],
    ids=[
        "vlm-distillation",
        "vlm-tokenizer-backend",
        "vlm-mask-generation-prompt",
        "bi-encoder-mask-generation-prompt",
    ],
)
def test_compile_training_step_rejects_options_the_recipe_would_ignore(
    has_vision_tower: bool, training: SFTTraining | DistillationTraining, match: str
) -> None:
    """These fail at submission rather than once the training job has started."""
    from nemo_helix_plugin.models.types import ModelSpec
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    me = _make_mock_model_entity()
    me.spec = ModelSpec.model_construct(
        has_vision_tower=has_vision_tower,
        has_audio_tower=False,
        num_experts=None,
        head_type="causal_lm",
        chat_template=None,
        moe_config=None,
        is_embedding_model=False,
    )
    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=training,
        output=_output(output_type=OutputNameType.MODEL),
    )

    with pytest.raises(HelixJobCompilationError, match=match):
        compile_training_step(job_output, base_env=[], me=me)


def test_compile_training_step_auto_defaults_keep_explicit_lr() -> None:
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    me = _make_mock_model_entity()
    me.spec = Mock()
    me.spec.model_fields_set = {"head_type"}
    me.spec.head_type = "embedding"
    me.spec.chat_template = None
    me.spec.checkpoint_model_name = None
    me.spec.moe_config = None
    me.spec.family = None
    me.spec.is_chat = False

    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(recipe="auto", learning_rate=2e-5),
        output=_output(output_type=OutputNameType.MODEL),
    )
    step = compile_training_step(job_output, base_env=[], me=me)
    cfg = step.config if hasattr(step, "config") else step["config"]
    assert cfg["optimizer"]["learning_rate"] == 2e-5
    assert cfg["batch"]["global_batch_size"] == 256


def test_compile_training_step_carries_the_fused_loss_flag() -> None:
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    def compiled_flag(training: SFTTraining) -> bool:
        job_output = CustomizationJobOutput(
            model="default/test-target",
            dataset="default/my-dataset",
            training=training,
            output=_output(),
        )
        step = compile_training_step(job_output, base_env=[], me=_make_mock_model_entity())
        cfg = step.config if hasattr(step, "config") else step["config"]
        return cfg["training"]["fused_linear_cross_entropy"]

    assert compiled_flag(SFTTraining()) is False
    assert compiled_flag(SFTTraining(fused_linear_cross_entropy=True, precision="bf16")) is True


def test_compile_training_step_rejects_the_fused_loss_for_an_encoder_resolved_from_the_checkpoint() -> None:
    """`recipe: auto` becomes bi_encoder only once the checkpoint head is read, so the schema cannot see it."""
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    me = _make_mock_model_entity()
    me.spec = Mock()
    me.spec.model_fields_set = {"head_type"}
    me.spec.head_type = "embedding"
    me.spec.chat_template = None
    me.spec.checkpoint_model_name = None
    me.spec.moe_config = None
    me.spec.family = None
    me.spec.is_chat = False
    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(recipe="auto", fused_linear_cross_entropy=True),
        output=_output(output_type=OutputNameType.MODEL),
    )

    with pytest.raises(HelixJobCompilationError, match="fused_linear_cross_entropy.*bi_encoder"):
        compile_training_step(job_output, base_env=[], me=me)


@pytest.mark.parametrize(
    ("training", "match"),
    [
        (
            {"type": "distillation", "teacher_model": "default/teacher", "recipe": "sft"},
            "distillation",
        ),
        ({"recipe": "cross_encoder"}, "cross_encoder"),
        ({"precision": "fp32"}, "bf16 or fp16"),
        ({"precision": "fp8"}, "bf16 or fp16"),
        ({"parallelism": {"num_gpus_per_node": 2, "tensor_parallel_size": 2}}, "tensor parallelism"),
    ],
    ids=["distillation", "cross-encoder", "fp32", "fp8", "tensor-parallel"],
)
def test_the_fused_loss_is_rejected_where_it_cannot_run(training: dict, match: str) -> None:
    """The schema refuses these at submit, so the job never reaches the compiler."""
    from pydantic import ValidationError as PydanticValidationError

    model = DistillationTraining if training.get("type") == "distillation" else SFTTraining

    with pytest.raises(PydanticValidationError, match=match):
        model.model_validate({**training, "fused_linear_cross_entropy": True})


@pytest.mark.asyncio
async def test_platform_job_config_compiler_rejects_unmerged_lora_for_encoders(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    job = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(
            recipe="cross_encoder",
            peft=LoRAParams(rank=8, alpha=32, merge=False),
            batch_size=4,
            micro_batch_size=1,
        ),
        output=_output(),
    )
    with pytest.raises(HelixJobCompilationError, match="unmerged LoRA"):
        await platform_job_config_compiler(job, "default", platform_clients)


def test_the_reporting_budget_reaches_the_training_step_config() -> None:
    """One more hop in a chain that is long enough to break quietly.

    plugin ScheduleSpec -> adapter -> CustomizationJobOutput.training ->
    TrainingStepConfig.ScheduleConfig -> the recipe config -> the callback. Every
    link defaults, so a broken one reports at 200 rather than failing, which is
    exactly the kind of regression nothing else here would notice.
    """
    from nhx.automodel.app.jobs.training.compiler import compile_training_step
    from nhx.customization_common.training.reporting import ProgressReportingConfig

    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(progress_reporting=ProgressReportingConfig(time_series_metrics=["*_loss"])),
        output=_output(),
    )
    step = compile_training_step(job_output, base_env=[], me=_make_mock_model_entity())
    cfg = step.config if hasattr(step, "config") else step["config"]

    assert cfg["schedule"]["progress_reporting"]["time_series_metrics"] == ["*_loss"]


def test_a_spec_still_carrying_log_every_n_steps_compiles() -> None:
    """The removed field was inert, and removing it has to stay invisible.

    It described itself as controlling how often training metrics are logged and
    controlled nothing: nothing read it, it never reached the recipe config, and
    it was in neither the submitter-facing plugin schema nor any generated spec.
    What makes deleting it safe rather than breaking is that this model ignores
    extras -- so a stored spec that still carries the key parses as it always
    did. Pinned because a later `extra="forbid"` here would turn that silent
    tolerance into a hard failure for exactly those specs.
    """
    from nhx.automodel.app.jobs.training.compiler import compile_training_step

    training = SFTTraining.model_validate({"learning_rate": 1e-4, "log_every_n_steps": 10})
    assert not hasattr(training, "log_every_n_steps")

    job_output = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=training,
        output=_output(),
    )
    step = compile_training_step(job_output, base_env=[], me=_make_mock_model_entity())
    cfg = step.config if hasattr(step, "config") else step["config"]

    assert cfg["optimizer"]["learning_rate"] == 1e-4, "the spec compiles, key and all"
    assert "log_every_n_steps" not in cfg["schedule"]


def test_the_reporting_budget_survives_the_plugin_adapter() -> None:
    """The adapter flattens the plugin's schedule block and is easy to drop a field from."""
    from nhx.automodel.adapter import automodel_spec_to_compiler_output

    spec = {
        "model": "default/test-target",
        "dataset": {"training": "default/my-dataset"},
        "training": {"training_type": "sft", "finetuning_type": "lora"},
        "schedule": {"epochs": 1, "progress_reporting": {"time_series_metrics": ["*_loss"]}},
        "output": {"name": "out", "type": "adapter", "fileset": "out-fs"},
    }
    reporting = automodel_spec_to_compiler_output(spec).training.progress_reporting

    assert reporting.time_series_metrics == ["*_loss"]


def test_a_plugin_spec_without_a_schedule_block_still_compiles() -> None:
    """`schedule` is optional in the plugin shape, so the adapter must not index it."""
    from nhx.automodel.adapter import automodel_spec_to_compiler_output

    spec = {
        "model": "default/test-target",
        "dataset": {"training": "default/my-dataset"},
        "training": {"training_type": "sft", "finetuning_type": "lora"},
        "output": {"name": "out", "type": "adapter", "fileset": "out-fs"},
    }
    reporting = automodel_spec_to_compiler_output(spec).training.progress_reporting

    assert reporting.time_series_metrics is None


@pytest.mark.asyncio
async def test_platform_job_config_compiler_sft_lora(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    contract_dir = Path(__file__).resolve().parent / "contract" / "input_configs"
    input_path = contract_dir / "llama-3.2-1b" / "llama_3_2_1b_lora.json"
    if not input_path.exists():
        pytest.skip("contract configs not present")

    raw = json.loads(input_path.read_text())
    plugin_shape = {
        "model": raw["model"]["path"],
        "dataset": {"training": "default/train-data"},
        "training": {
            "training_type": "sft",
            "finetuning_type": "lora",
            "lora": {
                "rank": raw["training"]["lora"]["rank"],
                "alpha": raw["training"]["lora"]["alpha"],
                "merge": False,
            },
            "max_seq_length": raw["model"]["max_seq_length"],
        },
        "schedule": {
            "epochs": raw["schedule"]["epochs"],
            "max_steps": raw["schedule"]["max_steps"],
        },
        "batch": {
            "global_batch_size": raw["batch"]["global_batch_size"],
            "micro_batch_size": raw["batch"]["micro_batch_size"],
        },
        "optimizer": {"learning_rate": raw["optimizer"]["learning_rate"]},
        "parallelism": {
            "num_nodes": raw["parallelism"]["num_nodes"],
            "num_gpus_per_node": raw["parallelism"]["num_gpus_per_node"],
            "tensor_parallel_size": raw["parallelism"]["tensor_parallel_size"],
        },
        "output": {"name": "test-out", "type": "adapter", "fileset": "test-out-fs"},
    }
    compiler_spec = automodel_spec_to_compiler_output(plugin_shape)
    spec = await platform_job_config_compiler(compiler_spec, "default", platform_clients)

    steps = spec.steps if hasattr(spec, "steps") else spec["steps"]
    assert len(steps) == 4
    training_step = steps[1]
    training_name = training_step.name if hasattr(training_step, "name") else training_step["name"]
    assert training_name == "training"
    assert steps[2]["lifecycle"] == model_upload_lifecycle()
    training_cmd = _executor_container(training_step).command
    assert "nhx.automodel.tasks.training" in " ".join(training_cmd)
    download_cmd = _executor_container(steps[0]).command
    assert download_cmd == [
        "-m",
        "nhx.customization_common.tasks.file_io",
        "--service-source",
        "automodel",
        "--service-name",
        "customizer",
    ]
    download_entrypoint = _executor_container(steps[0]).entrypoint
    assert download_entrypoint == ["/opt/venv/bin/python"]
    for cpu_step in (steps[0], steps[2], steps[3]):
        executor = cpu_step.executor if hasattr(cpu_step, "executor") else cpu_step["executor"]
        profile = getattr(executor, "profile", None)
        if profile is None and isinstance(executor, dict):
            profile = executor.get("profile")
        assert profile == "gpu"

    def _step_image(step: Any) -> str:
        return _executor_container(step).image

    assert _step_image(steps[0]) == get_tasks_image()
    assert _step_image(steps[1]) == get_training_image()
    assert _step_image(steps[2]) == get_tasks_image()
    assert _step_image(steps[3]) == get_tasks_image()


@pytest.mark.asyncio
async def test_platform_job_config_compiler_applies_profile_to_task_steps(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )

    spec = await platform_job_config_compiler(_make_job_output(), "default", platform_clients, profile="custom-gpu")

    assert [step.executor.profile for step in spec.steps] == ["custom-gpu"] * 4


def test_build_model_entity_config_forwards_inline_deployment_config() -> None:
    """The plugin-supplied deployment_config must reach the model_entity step config."""
    from nhx.automodel.app.jobs.compiler import _build_model_entity_config

    job_spec = _make_job_output().model_copy(
        update={"deployment_config": DeploymentParams(gpu=2, image_name="img", lora_enabled=True)}
    )
    config = _build_model_entity_config("default", job_spec)

    assert isinstance(config.deployment_config, DeploymentParams)
    assert config.deployment_config.gpu == 2
    assert config.deployment_config.image_name == "img"
    assert config.deployment_config.lora_enabled is True


def test_build_model_entity_config_forwards_deployment_config_string_ref() -> None:
    from nhx.automodel.app.jobs.compiler import _build_model_entity_config

    job_spec = _make_job_output().model_copy(update={"deployment_config": "shared/existing-cfg"})
    config = _build_model_entity_config("default", job_spec)

    assert config.deployment_config == "shared/existing-cfg"


def test_build_model_entity_config_omits_deployment_config_by_default() -> None:
    from nhx.automodel.app.jobs.compiler import _build_model_entity_config

    config = _build_model_entity_config("default", _make_job_output())

    assert config.deployment_config is None


def test_deployment_config_survives_the_plugin_adapter() -> None:
    """End-to-end: plugin JSON -> adapter -> compiler -> model_entity step config."""
    from nhx.automodel.app.jobs.compiler import _build_model_entity_config

    spec = automodel_spec_to_compiler_output(
        {
            "model": "default/test-target",
            "dataset": {"training": "default/my-dataset"},
            "training": {"training_type": "sft", "finetuning_type": "lora"},
            "output": {"name": "out", "type": "adapter", "fileset": "out-fs"},
            "deployment_config": {"gpu": 3, "lora_enabled": True},
        },
    )
    config = _build_model_entity_config("default", spec)

    assert isinstance(config.deployment_config, DeploymentParams)
    assert config.deployment_config.gpu == 3


# --------------------------------------------------------------------------- #
# deployment_config: auth is only required by the branch that consults it
# --------------------------------------------------------------------------- #


def _deployable_job(deployment_config: str | DeploymentParams) -> CustomizationJobOutput:
    return CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(peft=None, batch_size=4, micro_batch_size=1),
        output=_output(output_type=OutputNameType.MODEL),
        deployment_config=deployment_config,
    )


@pytest.mark.asyncio
async def test_inline_deployment_config_compiles_without_an_auth_context(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only tool_call_plugin is permission-gated; plain params must not demand auth."""
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    monkeypatch.setattr("nhx.automodel.app.jobs.compiler.auth_client_context", SimpleNamespace(get=lambda: None))

    spec = await platform_job_config_compiler(_deployable_job(DeploymentParams(gpu=2)), "default", platform_clients)

    steps = spec.steps if hasattr(spec, "steps") else spec["steps"]
    me_step = next(s for s in steps if s["name"] == "model-entity-creation")
    assert me_step["config"]["deployment_config"]["gpu"] == 2


@pytest.mark.asyncio
async def test_string_deployment_config_compiles_without_an_auth_context(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    monkeypatch.setattr("nhx.automodel.app.jobs.compiler.auth_client_context", SimpleNamespace(get=lambda: None))
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: SimpleNamespace(
                workspace="default",
                name="existing-cfg",
                model_entity_id="default/out",
                model_spec=SimpleNamespace(lora_enabled=True, model_name="out", model_namespace="default"),
            )
        )
    )
    platform_clients.models.get_model = AsyncMock(
        return_value=SimpleNamespace(data=lambda: SimpleNamespace(workspace="default", name="out"))
    )

    spec = await platform_job_config_compiler(_deployable_job("default/existing-cfg"), "default", platform_clients)

    steps = spec.steps if hasattr(spec, "steps") else spec["steps"]
    me_step = next(s for s in steps if s["name"] == "model-entity-creation")
    assert me_step["config"]["deployment_config"] == "default/existing-cfg"


@pytest.mark.asyncio
async def test_tool_call_plugin_without_an_auth_context_is_rejected(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    monkeypatch.setattr("nhx.automodel.app.jobs.compiler.auth_client_context", SimpleNamespace(get=lambda: None))
    job = _deployable_job(DeploymentParams(tool_call_config=ToolCallParams(tool_call_plugin="default/my-plugin")))

    with pytest.raises(HelixJobCompilationError, match="No auth context available"):
        await platform_job_config_compiler(job, "default", platform_clients)


@pytest.mark.asyncio
async def test_tool_call_plugin_without_the_permission_is_rejected(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    auth_client = AsyncMock()
    auth_client.has_permissions = AsyncMock(return_value=False)
    monkeypatch.setattr("nhx.automodel.app.jobs.compiler.auth_client_context", SimpleNamespace(get=lambda: auth_client))
    job = _deployable_job(DeploymentParams(tool_call_config=ToolCallParams(tool_call_plugin="default/my-plugin")))

    with pytest.raises(HelixJobCompilationError, match="models.tool-call-plugin.set"):
        await platform_job_config_compiler(job, "default", platform_clients)


def _lora_job(deployment_config: str | DeploymentParams) -> CustomizationJobOutput:
    return CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(peft=LoRAParams(rank=8, alpha=32, merge=False), batch_size=4, micro_batch_size=1),
        output=_output(),
        deployment_config=deployment_config,
    )


def _not_found() -> NotFoundError:
    return NotFoundError(httpx.Response(status_code=404, request=httpx.Request("GET", "http://test")))


def _deployment_config(
    *,
    lora_enabled: bool = True,
    model_entity_id: str | None = "default/test-target",
    model_name: str | None = "test-target",
    model_namespace: str | None = "default",
) -> Any:
    return SimpleNamespace(
        workspace="default",
        name="existing-cfg",
        model_entity_id=model_entity_id,
        model_spec=SimpleNamespace(lora_enabled=lora_enabled, model_name=model_name, model_namespace=model_namespace),
    )


@pytest.mark.asyncio
async def test_lora_job_rejects_a_config_for_a_different_base_model(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The adapter is served from its base model's deployment, so the config must target it."""
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _deployment_config(model_entity_id="default/unrelated", model_name="unrelated")
        )
    )

    with pytest.raises(HelixJobCompilationError, match="different model entity than the base model"):
        await platform_job_config_compiler(_lora_job("default/other-cfg"), "default", platform_clients)


@pytest.mark.asyncio
async def test_lora_job_accepts_a_config_targeting_its_base_model(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(data=lambda: _deployment_config())
    )

    spec = await platform_job_config_compiler(_lora_job("default/existing-cfg"), "default", platform_clients)

    steps = spec.steps if hasattr(spec, "steps") else spec["steps"]
    me_step = next(s for s in steps if s["name"] == "model-entity-creation")
    assert me_step["config"]["deployment_config"] == "default/existing-cfg"


@pytest.mark.asyncio
async def test_lora_job_accepts_an_unbound_config(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config naming no model is a template, bound to the base model at deploy time."""
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _deployment_config(model_entity_id=None, model_name=None, model_namespace=None)
        )
    )

    spec = await platform_job_config_compiler(_lora_job("default/template-cfg"), "default", platform_clients)

    steps = spec.steps if hasattr(spec, "steps") else spec["steps"]
    me_step = next(s for s in steps if s["name"] == "model-entity-creation")
    assert me_step["config"]["deployment_config"] == "default/template-cfg"


@pytest.mark.asyncio
async def test_lora_job_rejects_an_unbound_config_without_lora_enabled(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unbound-ness excuses the model link, not a deployment that cannot load adapters."""
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _deployment_config(
                lora_enabled=False, model_entity_id=None, model_name=None, model_namespace=None
            )
        )
    )

    with pytest.raises(HelixJobCompilationError, match="lora_enabled=false"):
        await platform_job_config_compiler(_lora_job("default/template-cfg"), "default", platform_clients)


@pytest.mark.asyncio
async def test_all_weights_job_accepts_a_config_pointing_at_the_unborn_output_model(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config created before the run, naming forward at the model it will produce.

    Studio creates the config up front so a bad engine or image surfaces at submit
    rather than after training, and so the deployment can start the moment the run
    ends. The output entity does not exist yet; the reference is still correct.
    """
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _deployment_config(model_entity_id="default/out", model_name="out", model_namespace="default")
        )
    )
    platform_clients.models.get_model = AsyncMock(side_effect=_not_found())

    spec = await platform_job_config_compiler(_deployable_job("default/existing-cfg"), "default", platform_clients)

    steps = spec.steps if hasattr(spec, "steps") else spec["steps"]
    me_step = next(s for s in steps if s["name"] == "model-entity-creation")
    assert me_step["config"]["deployment_config"] == "default/existing-cfg"
    # The entity's existence is never consulted -- only the config's target.
    platform_clients.models.get_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_all_weights_job_accepts_an_unbound_config_for_a_new_model_entity(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The output entity does not exist on a first run, so it cannot be named up front."""
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _deployment_config(model_entity_id=None, model_name=None, model_namespace=None)
        )
    )
    platform_clients.models.get_model = AsyncMock(side_effect=_not_found())

    spec = await platform_job_config_compiler(_deployable_job("default/template-cfg"), "default", platform_clients)

    steps = spec.steps if hasattr(spec, "steps") else spec["steps"]
    me_step = next(s for s in steps if s["name"] == "model-entity-creation")
    assert me_step["config"]["deployment_config"] == "default/template-cfg"
    platform_clients.models.get_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_all_weights_job_rejects_a_config_naming_another_model_for_a_new_entity(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _deployment_config(model_entity_id="default/unrelated", model_name="unrelated")
        )
    )
    platform_clients.models.get_model = AsyncMock(side_effect=_not_found())

    with pytest.raises(HelixJobCompilationError, match="targets a different model entity"):
        await platform_job_config_compiler(_deployable_job("default/other-cfg"), "default", platform_clients)


@pytest.mark.asyncio
async def test_inline_lora_enabled_false_is_rejected_at_compile(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AutomodelJobInput rejects this at submit; the compiler takes the output spec."""
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )

    with pytest.raises(HelixJobCompilationError, match="lora_enabled must be true"):
        await platform_job_config_compiler(_lora_job(DeploymentParams(lora_enabled=False)), "default", platform_clients)


def _adapter_retrain_job(model: str = "default/test-target") -> CustomizationJobOutput:
    return CustomizationJobOutput(
        model=model,
        dataset="default/my-dataset",
        training=SFTTraining(
            peft=LoRAParams(rank=8, alpha=32, merge=False),
            batch_size=4,
            micro_batch_size=1,
        ),
        output=_output(),
    )


@pytest.mark.asyncio
async def test_lora_job_rejects_an_output_name_owned_by_a_different_base_model(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adapter names are workspace-unique, so this can never succeed -- fail before training."""
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    lookup = _adapter_lookup(platform_clients)
    lookup.side_effect = None
    lookup.return_value = _adapter_on("default/some-other-model")

    with pytest.raises(HelixJobCompilationError, match="default/some-other-model"):
        await platform_job_config_compiler(_adapter_retrain_job(), "default", platform_clients)


@pytest.mark.asyncio
async def test_lora_job_allows_retraining_its_own_adapter(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same base model is the supported retrain path -- the fileset is updated in place."""
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    lookup = _adapter_lookup(platform_clients)
    lookup.side_effect = None
    lookup.return_value = _adapter_on("default/test-target")

    spec = await platform_job_config_compiler(_adapter_retrain_job(), "default", platform_clients)
    assert spec is not None


@pytest.mark.asyncio
async def test_full_weight_job_rejects_an_output_name_a_running_job_will_register(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two in-flight jobs with one output name share a fileset and collide at registration.

    Checking existing entities misses this: neither job has registered yet. Not LoRA-specific.
    """
    monkeypatch.setattr(
        "nhx.automodel.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_mock_model_entity()),
    )
    running = SimpleNamespace(name="automodel-job-1", status=HelixJobStatus.ACTIVE, spec={"output": {"name": "out"}})
    jobs_page = cast(MagicMock, platform_clients.jobs).list_jobs.return_value
    jobs_page.items.return_value.__aiter__.return_value = [running]
    job = CustomizationJobOutput(
        model="default/test-target",
        dataset="default/my-dataset",
        training=SFTTraining(batch_size=4, micro_batch_size=1),
        output=_output(output_type=OutputNameType.MODEL),
    )

    with pytest.raises(HelixJobCompilationError, match=r"Job 'automodel-job-1' \(active\) is already producing"):
        await platform_job_config_compiler(job, "default", platform_clients)


class TestLoraModuleFilters:
    """target_modules / exclude_modules reach Automodel's PeftConfig, which takes one or the other."""

    @staticmethod
    def _model_entity(checkpoint_model_name: str | None = None) -> Mock:
        me = Mock()
        me.spec = (
            Mock(checkpoint_model_name=checkpoint_model_name, linear_layers=None) if checkpoint_model_name else None
        )
        return me

    def test_exclude_modules_alone_is_not_overwritten_by_the_default(self) -> None:
        """The backfill used to fire here, sending both filters and failing at training time."""
        from nhx.automodel.app.jobs.training.compiler import _translate_lora_config

        lora = _translate_lora_config(LoRAParams(exclude_modules=["*.out_proj"]), self._model_entity())

        assert lora.exclude_modules == ["*.out_proj"]
        assert not lora.target_modules

    def test_nemotron_h_exclude_modules_alone_skips_the_derived_target_list(self) -> None:
        from nhx.automodel.app.jobs.training.compiler import _translate_lora_config

        lora = _translate_lora_config(
            LoRAParams(exclude_modules=["*.out_proj"]), self._model_entity("NemotronHForCausalLM")
        )

        assert lora.exclude_modules == ["*.out_proj"]
        assert not lora.target_modules

    @pytest.mark.parametrize(
        ("checkpoint_model_name", "expected"),
        [(None, ["*proj"]), ("NemotronHForCausalLM", ["*proj"])],
    )
    def test_neither_filter_still_backfills_target_modules(
        self, checkpoint_model_name: str | None, expected: list[str]
    ) -> None:
        """PeftConfig needs at least one filter, so the default still applies when both are absent."""
        from nhx.automodel.app.jobs.training.compiler import _translate_lora_config

        lora = _translate_lora_config(LoRAParams(), self._model_entity(checkpoint_model_name))

        assert lora.target_modules == expected
        assert not lora.exclude_modules

    def test_target_modules_alone_is_preserved(self) -> None:
        from nhx.automodel.app.jobs.training.compiler import _translate_lora_config

        lora = _translate_lora_config(LoRAParams(target_modules=["*.q_proj"]), self._model_entity())

        assert lora.target_modules == ["*.q_proj"]
        assert not lora.exclude_modules

    def test_both_filters_are_rejected_at_the_api_boundary(self) -> None:
        with pytest.raises(ValueError, match="mutually exclusive"):
            LoRAParams(target_modules=["*.q_proj"], exclude_modules=["*.out_proj"])


@pytest.mark.parametrize("value", [True, False, None])
def test_use_memory_efficient_lora_reaches_the_internal_config(value: bool | None) -> None:
    """An explicit False has to survive: Automodel's PeftConfig turns the path on by default."""
    from nhx.automodel.app.jobs.training.compiler import _translate_lora_config

    lora = _translate_lora_config(
        LoRAParams(target_modules=["*.q_proj"], use_memory_efficient_lora=value),
        TestLoraModuleFilters._model_entity(),
    )

    assert lora.use_memory_efficient_lora is value


def test_packed_sequence_size_requires_sequence_packing() -> None:
    """Automodel ignores the size with packing off, so the API rejects it like the plugin does."""
    with pytest.raises(ValueError, match="requires sequence_packing=true"):
        SFTTraining(packed_sequence_size=2048)

    assert SFTTraining(sequence_packing=True, packed_sequence_size=2048).packed_sequence_size == 2048
