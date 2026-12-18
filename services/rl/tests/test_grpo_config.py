# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for GRPO config compilation (sandbox paths + egress)."""

from __future__ import annotations

import json
import logging
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from nhx.customization_common.service.context import NHXJobContext
from nhx.rl.app.jobs.training.schemas import (
    BatchingStrategy,
    GRPOConfig,
    LoRAConfig,
    ModelConfig,
    PolicyBackend,
    TrainingBackend,
    TrainingStepConfig,
    WandBConfig,
)
from nhx.rl.entities.values import FinetuningType, TrainingType
from nhx.rl.tasks.training.backends.nemo_rl.grpo_config import compile_grpo_config
from nhx.rl.tasks.training.backends.nemo_rl.sandbox_config import (
    DEFAULT_ROLLOUT_CHUNK_SIZE,
    DEFAULT_ROLLOUT_MAX_IN_FLIGHT,
)
from nhx.rl.tasks.training.datasets.preparation import DatasetFormatError

JOB_UID = "6f1d2c3b-4a59-4e87-9d6c-5b4a39281706"


@pytest.fixture
def job_ctx(tmp_path: Path) -> NHXJobContext:
    return NHXJobContext(
        workspace="default",
        job_id="job-123",
        attempt_id="attempt-1",
        step="grpo-training",
        task="training",
        jobs_url=None,
        files_url=None,
        storage_path=tmp_path,
        config_path=tmp_path / "config.yaml",
        job_uid=JOB_UID,
    )


def _write_gym_dataset(root: Path, filename: str = "training.jsonl") -> None:
    row = {
        "task_idx": 0,
        "vf_env_id": "ascii-tree",
        "responses_create_params": {"input": [{"role": "user", "content": "hello"}]},
        "agent_ref": {"name": "verifiers_agent"},
        "answer": "42",
        "example_id": "ex-0",
        "info": {},
    }
    (root / filename).write_text(json.dumps(row) + "\n", encoding="utf-8")


def _make_grpo_step(
    tmp_path: Path,
    dataset_pvc: Path,
    *,
    finetuning_type: FinetuningType = FinetuningType.ALL_WEIGHTS,
    lora: LoRAConfig | None = None,
    tensor_parallel_size: int = 1,
    expert_parallel_size: int = 1,
    activation_checkpointing: bool = False,
    grpo: GRPOConfig | None = None,
    policy_backend: PolicyBackend = PolicyBackend.AUTOMODEL,
    integrations: TrainingStepConfig.IntegrationsConfig | None = None,
    has_vision_tower: bool = False,
    has_audio_tower: bool = False,
    num_experts: int | None = None,
    num_nextn_predict_layers: int | None = None,
) -> TrainingStepConfig:
    env_root = tmp_path / "environment"
    env_root.mkdir(exist_ok=True)
    (env_root / "nemo-environment.yaml").write_text(
        "format: adapter-wheels-v1\nadapter:\n  agent: verifiers_agent\n"
        "config_paths:\n  - configs/verifiers_agent.yaml\n",
        encoding="utf-8",
    )
    return TrainingStepConfig(
        backend=TrainingBackend.NEMO_RL,
        model=ModelConfig(
            path=str(tmp_path / "model"),
            max_seq_length=512,
            has_vision_tower=has_vision_tower,
            has_audio_tower=has_audio_tower,
            num_experts=num_experts,
            num_nextn_predict_layers=num_nextn_predict_layers,
        ),
        dataset=TrainingStepConfig.DatasetConfig(path=str(dataset_pvc)),
        gym=TrainingStepConfig.GymConfig(
            environment_path=str(env_root),
            sandbox_environment_path="/job/environment",
            sandbox_dataset_path="/job/dataset",
            sandboxed=True,
            gym_runtime_image="nvcr.io/nvidia/nhx-gym-host-rl:test",
        ),
        training=TrainingStepConfig.TrainingConfig(
            training_type=TrainingType.GRPO,
            finetuning_type=finetuning_type,
            grpo=grpo or GRPOConfig(num_generations_per_prompt=4),
            lora=lora,
        ),
        schedule=TrainingStepConfig.ScheduleConfig(epochs=1),
        batch=TrainingStepConfig.BatchConfig(global_batch_size=8, micro_batch_size=1),
        optimizer=TrainingStepConfig.OptimizerConfig(),
        parallelism=TrainingStepConfig.ParallelismConfig(
            num_gpus_per_node=1,
            tensor_parallel_size=tensor_parallel_size,
            expert_parallel_size=expert_parallel_size,
            activation_checkpointing=activation_checkpointing,
            policy_backend=policy_backend,
        ),
        integrations=integrations or TrainingStepConfig.IntegrationsConfig(),
        output_model="out",
        workspace_path=str(tmp_path / "workspace"),
    )


def _prepared_step(
    tmp_path: Path,
    *,
    finetuning_type: FinetuningType = FinetuningType.ALL_WEIGHTS,
    lora: LoRAConfig | None = None,
    tensor_parallel_size: int = 1,
    expert_parallel_size: int = 1,
    activation_checkpointing: bool = False,
    grpo: GRPOConfig | None = None,
    policy_backend: PolicyBackend = PolicyBackend.AUTOMODEL,
    integrations: TrainingStepConfig.IntegrationsConfig | None = None,
    has_vision_tower: bool = False,
    has_audio_tower: bool = False,
    num_experts: int | None = None,
    num_nextn_predict_layers: int | None = None,
) -> tuple[TrainingStepConfig, Path]:
    dataset_pvc = tmp_path / "dataset"
    dataset_pvc.mkdir(exist_ok=True)
    _write_gym_dataset(dataset_pvc)
    (tmp_path / "workspace").mkdir(exist_ok=True)
    return (
        _make_grpo_step(
            tmp_path,
            dataset_pvc,
            finetuning_type=finetuning_type,
            lora=lora,
            tensor_parallel_size=tensor_parallel_size,
            expert_parallel_size=expert_parallel_size,
            activation_checkpointing=activation_checkpointing,
            grpo=grpo,
            policy_backend=policy_backend,
            integrations=integrations,
            has_vision_tower=has_vision_tower,
            has_audio_tower=has_audio_tower,
            num_experts=num_experts,
            num_nextn_predict_layers=num_nextn_predict_layers,
        ),
        dataset_pvc,
    )


def test_compile_grpo_config_sandboxed_paths(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset_pvc = _prepared_step(tmp_path)
    cfg = compile_grpo_config(step, job_ctx)

    assert (job_ctx.storage_path / "gym-work").is_dir()

    nemo_gym = cfg["env"]["nemo_gym"]
    assert cfg["env"]["should_use_nemo_gym"] is True
    assert nemo_gym["sandboxed"] is True
    assert nemo_gym["environment_path"] == "/job/environment"
    assert nemo_gym["environment_offline"] is True
    assert nemo_gym["episode_broker"] == {"port": 51234}
    # The master reads the dataset itself, so the dataloader path stays on job storage
    # even though the sandbox sees the same file at /job/dataset.
    assert cfg["data"]["train"]["data_path"] == str((dataset_pvc / "training.jsonl").resolve())
    assert nemo_gym["sandbox"]["network_policy"]["egress_allow"]
    # The Gym actor builds the sandbox's own env inside the sandbox pod, where paths differ
    # from the training pod's. Emitting them here would conflict, and nothing reads them.
    assert "bootstrap_env" not in nemo_gym
    assert "host_work_path" not in nemo_gym
    # config_paths must reach Gym in sandboxed mode too, or no servers start — and they must
    # be anchored to the SANDBOX mount. The manifest stores them relative to the package root;
    # Gym resolves relative paths against its CWD (the runtime image's WORKDIR), so a relative
    # entry sends it looking at /opt/nemo-rl/configs/... and it dies with FileNotFoundError.
    assert nemo_gym["config_paths"] == ["/job/environment/configs/verifiers_agent.yaml"]
    # job_id is the sandboxes' label, which the jobs controller admits to the training pods and the job's sweeps
    # match: the job's unique id, because the name job-123 is unique only within its workspace.
    assert nemo_gym["job_id"] == JOB_UID
    # Full-weight omits lora_cfg entirely rather than emitting enabled=False.
    assert "lora_cfg" not in cfg["policy"]["automodel_cfg"]

    sandbox = nemo_gym["sandbox"]
    # OpenSandbox runs no image CMD, so the image's launcher is named as the start command.
    assert sandbox["entrypoint"] == ["/opt/gym-host-venv/bin/sandboxed-gym-host"]
    assert sandbox["environment_pvc_claim"] == "nhx-job-storage"
    assert sandbox["workspace_pvc_claim"] == "nhx-job-storage"
    assert sandbox["dataset_pvc_claim"] == "nhx-job-storage"
    assert sandbox["environment_sub_path"] == "jobs/default/job-123/environment"
    assert sandbox["dataset_sub_path"] == "jobs/default/job-123/dataset"


@pytest.mark.parametrize("allow_internet", [False, True])
def test_compile_grpo_config_image_environment(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch, allow_internet: bool
) -> None:
    """An environment built into the sandbox image: no package, relative config_paths, the job's image."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    image = "registry.example.com/envs/math@sha256:" + "a" * 64
    config_paths = ["resources_servers/math_with_judge/configs/math_with_judge.yaml"]
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None
    step.gym = step.gym.model_copy(
        update={
            "environment_path": None,
            "sandbox_environment_path": None,
            "config_paths": config_paths,
            "gym_runtime_image": image,
            "allow_internet": allow_internet,
        }
    )
    shutil.rmtree(tmp_path / "environment")

    nemo_gym = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]

    assert nemo_gym["config_paths"] == config_paths
    # Unset, so the host runs the image's Gym tree instead of requiring a package at the mount.
    assert "environment_path" not in nemo_gym
    assert nemo_gym["environment_offline"] is not allow_internet
    assert nemo_gym["sandbox"]["image"] == image
    assert nemo_gym["sandbox"]["entrypoint"] == ["/opt/gym-host-venv/bin/sandboxed-gym-host"]
    assert nemo_gym["sandbox"]["environment_sub_path"] == "jobs/default/job-123/environment"
    assert (job_ctx.storage_path / "environment").is_dir()


def test_compile_grpo_config_colocated_anchors_config_paths(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mode A anchors config_paths to the job-storage package, not the sandbox mount.

    Same underlying hazard as the sandboxed case: the manifest stores paths relative to the
    package root, and Gym resolves them against its CWD. Colocated Gym has a different root
    from the sandbox, so the two modes must not share one answer.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset_pvc = _prepared_step(tmp_path)
    assert step.gym is not None
    step.gym.sandboxed = False
    # Unlike the sandboxed path, mode A runs prepare_dataset, which needs at least two rows
    # to carve out a validation split.
    train_jsonl = dataset_pvc / "training.jsonl"
    train_jsonl.write_text(train_jsonl.read_text(encoding="utf-8") * 2, encoding="utf-8")

    nemo_gym = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]

    assert nemo_gym["config_paths"] == [f"{step.gym.environment_path}/configs/verifiers_agent.yaml"]
    assert Path(nemo_gym["config_paths"][0]).is_absolute()


def test_compile_grpo_config_sandboxed_reads_the_train_and_val_patterns(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandboxed dataset is read in place, by the shared train/val naming rule."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset_pvc = _prepared_step(tmp_path)
    (dataset_pvc / "training.jsonl").rename(dataset_pvc / "train.jsonl")
    _write_gym_dataset(dataset_pvc, filename="dev.jsonl")

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["data"]["train"]["data_path"] == str((dataset_pvc / "train.jsonl").resolve())
    assert cfg["data"]["validation"]["data_path"] == str((dataset_pvc / "dev.jsonl").resolve())


def test_compile_grpo_config_sandboxed_refuses_several_training_files(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset_pvc = _prepared_step(tmp_path)
    _write_gym_dataset(dataset_pvc, filename="train_extra.jsonl")

    with pytest.raises(DatasetFormatError, match="one training file and at most one validation file"):
        compile_grpo_config(step, job_ctx)


def test_compile_grpo_config_sandboxed_requires_pvc_claim(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NHX_JOB_STORAGE_PVC_CLAIM", raising=False)
    step, _ = _prepared_step(tmp_path)
    with pytest.raises(ValueError, match="NHX_JOB_STORAGE_PVC_CLAIM"):
        compile_grpo_config(step, job_ctx)


def test_compile_grpo_config_disables_validation_without_val_split(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Gym dataset only has to ship training.jsonl; NeMo-RL asserts on a missing
    val dataset whenever val_period / val_at_start / val_at_end is set."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["data"]["validation"] is None
    assert cfg["grpo"]["val_period"] == 0
    assert cfg["grpo"]["val_at_end"] is False
    assert cfg["grpo"]["val_at_start"] is False
    assert cfg["checkpointing"]["metric_name"] is None
    assert cfg["checkpointing"]["save_period"] > 0


def test_compile_grpo_config_emits_val_at_start_when_requested(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """val_at_start gives the uplift baseline: step-0 validation on the same data."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset_pvc = _prepared_step(tmp_path)
    _write_gym_dataset(dataset_pvc, filename="validation.jsonl")
    step.schedule.val_at_start = True

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["grpo"]["val_at_start"] is True
    assert cfg["grpo"]["val_period"] > 0


def test_compile_grpo_config_val_at_start_defaults_off(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GRPO baseline pass costs a full rollout, so it must be opt-in."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset_pvc = _prepared_step(tmp_path)
    _write_gym_dataset(dataset_pvc, filename="validation.jsonl")

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["grpo"]["val_at_start"] is False


def test_compile_grpo_config_ignores_val_at_start_without_val_split(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NeMo-RL asserts on a missing val dataloader whenever val_at_start is set."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    step.schedule.val_at_start = True

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["grpo"]["val_at_start"] is False
    assert cfg["grpo"]["val_period"] == 0


def test_compiled_config_selects_only_prefetched_actors(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard the config -> Ray actor -> venv coupling.

    NeMo-RL picks the policy actor from the compiled config, and
    ray_actor_environment_registry maps each actor to a py_executable (a `uv run
    --extra <X>` venv). Only the extras prefetched in
    docker/rl/Dockerfile.nhx-rl-base exist in the image; anything else is built on
    the node at job startup, which on a deny-egress training cluster fails outright.

    Each assertion below corresponds to a prefetch filter in that Dockerfile. If you
    flip one, add the matching actor to the prefetch filter list *and* its
    verification loop first.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    cfg = compile_grpo_config(step, job_ctx)

    # policy_backend defaults to `automodel` -> AutomodelPolicyWorker -> the
    # `automodel` venv. Upstream no longer reads `_v2`.
    assert "_v2" not in cfg["policy"]["automodel_cfg"]
    # megatron_cfg would select MegatronPolicyWorker -> `mcore`.
    assert cfg["policy"]["megatron_cfg"]["enabled"] is False
    assert cfg["policy"]["offload_policy_before_refit"] is False
    assert cfg["policy"]["offload_optimizer_for_refit"] is True
    # vLLM is the only prefetched generation backend (`vllm`); sglang/trtllm are not.
    assert cfg["policy"]["generation"]["backend"] == "vllm"
    assert "lora_refit_mode" not in cfg["policy"]["generation"]


def test_compile_grpo_config_enables_lora(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        finetuning_type=FinetuningType.LORA,
        lora=LoRAConfig(rank=32, alpha=64, use_triton=True),
    )
    cfg = compile_grpo_config(step, job_ctx)
    lora_cfg = cfg["policy"]["automodel_cfg"]["lora_cfg"]
    assert lora_cfg["enabled"] is True
    assert lora_cfg["dim"] == 32
    assert lora_cfg["alpha"] == 64
    assert lora_cfg["use_triton"] is True
    assert cfg["policy"]["generation"]["lora_refit_mode"] == "merged"
    assert "_v2" not in cfg["policy"]["automodel_cfg"]
    assert cfg["policy"]["generation"]["lora_refit_mode"] == "merged"


def test_full_weight_generation_omits_lora_refit_mode(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert "lora_refit_mode" not in compile_grpo_config(step, job_ctx)["policy"]["generation"]


def test_compiled_config_has_master_config_required_fields(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fields NeMo-RL's ``MasterConfig`` requires but gives no default for.

    ``MasterConfig`` is a pydantic model, so a missing key is a hard
    ValidationError -- and it is raised by the *driver*, after the Ray cluster is
    already up. On a real job that is minutes of GPU time and four pods in before
    anything complains, and none of it is visible to the compiler's own tests.

    ``make_sequence_length_divisible_by`` was set by dpo_config but not here, and
    the three generation fields are GRPO-only (DPO runs no vLLM), so nothing
    exercised them. Values mirror upstream's reference config
    ``examples/configs/grpo_math_1B.yaml``.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    policy = compile_grpo_config(step, job_ctx)["policy"]

    # None is meaningful, not absent: generation/__init__.py fills stop_token_ids
    # with [tokenizer.eos_token_id] when it is None.
    for field in ("top_k", "val_top_k", "stop_token_ids", "stop_strings"):
        assert field in policy["generation"], f"policy.generation.{field} missing"
        assert policy["generation"][field] is None
    # Exemplar YAMLs interpolate these from the train sampling params. They are
    # required, and validation must sample the same way training does.
    assert policy["generation"]["val_temperature"] == policy["generation"]["temperature"]
    assert policy["generation"]["val_top_p"] == policy["generation"]["top_p"]

    assert policy["make_sequence_length_divisible_by"] == step.parallelism.tensor_parallel_size


def test_tokenizer_omits_chat_template_when_none(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model with no chat template must omit the key, not emit ``None``.

    TokenizerConfig declares ``chat_template: NotRequired[str]``, so absent is
    valid and ``None`` is not -- MasterConfig rejects it with "Input should be a
    valid string". ``resolve_chat_template`` returns None whenever the model ships
    no template and the user gave none, which is every model without a built-in
    one. Qwen3 has one, so a single-model GPU run never sees this.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    # The fixture model dir has no tokenizer, so resolution falls through to None.
    tokenizer = compile_grpo_config(step, job_ctx)["policy"]["tokenizer"]

    assert "chat_template" not in tokenizer
    # chat_template_kwargs is NotRequired[dict | None], so None is accepted there.
    assert tokenizer["chat_template_kwargs"] is None
    assert tokenizer["name"] == step.model.path


def test_tokenizer_keeps_chat_template_when_present(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    monkeypatch.setattr(
        "nhx.rl.tasks.training.backends.nemo_rl.grpo_config.resolve_chat_template",
        lambda **_: "{{ bos_token }}",
    )
    step, _ = _prepared_step(tmp_path)
    tokenizer = compile_grpo_config(step, job_ctx)["policy"]["tokenizer"]

    assert tokenizer["chat_template"] == "{{ bos_token }}"


def test_compiled_vllm_cfg_has_required_typeddict_fields(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-NotRequired members of NeMo-RL's ``VllmSpecificArgs``.

    ``vllm_cfg`` is a TypedDict that MasterConfig does not validate the keys of, so
    a missing one is not a config error — it is a KeyError raised wherever vLLM
    first reads it, well after the Ray cluster is up.

    ``skip_tokenizer_init`` is deliberately NOT asserted: it is required by the
    TypedDict, but generation/__init__.py fills it in when absent based on
    stop_strings and expose_http_server, and hardcoding it would override that
    VLM-aware logic.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    vllm_cfg = compile_grpo_config(step, job_ctx)["policy"]["generation"]["vllm_cfg"]

    for field in (
        "tensor_parallel_size",
        "pipeline_parallel_size",
        "expert_parallel_size",
        "gpu_memory_utilization",
        "max_model_len",
        "async_engine",
        "kv_cache_dtype",
    ):
        assert field in vllm_cfg, f"vllm_cfg.{field} missing"

    # Literal["auto", "fp8", "fp8_e4m3"]; fp8 additionally requires precision=fp8.
    assert vllm_cfg["kv_cache_dtype"] == "auto"
    assert "skip_tokenizer_init" not in vllm_cfg


@pytest.mark.parametrize(
    ("finetuning_type", "lora", "expected"),
    [
        (FinetuningType.ALL_WEIGHTS, None, False),
        (FinetuningType.LORA, LoRAConfig(rank=8), True),
        (FinetuningType.LORA_MERGED, LoRAConfig(rank=8), True),
        # finetuning_type is what enables LoRA; an omitted lora block just takes defaults.
        (FinetuningType.LORA, None, True),
    ],
)
def test_lora_cfg_follows_finetuning_type_under_automodel(
    tmp_path: Path,
    job_ctx: NHXJobContext,
    monkeypatch: pytest.MonkeyPatch,
    finetuning_type: FinetuningType,
    lora: LoRAConfig | None,
    expected: bool,
) -> None:
    """``finetuning_type`` drives ``lora_cfg``. ``_v2`` stays absent: the backend is not a function of LoRA."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, finetuning_type=finetuning_type, lora=lora)
    dtensor_cfg = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]

    # Read exactly the way NeMo-RL does, so "key omitted" and "enabled: False" are
    # equivalent here and the test does not depend on which one we emit.
    assert dtensor_cfg.get("lora_cfg", {}).get("enabled", False) is expected
    assert "_v2" not in dtensor_cfg
    generation = compile_grpo_config(step, job_ctx)["policy"]["generation"]
    if expected:
        assert generation["lora_refit_mode"] == "merged"
    else:
        assert "lora_refit_mode" not in generation


@pytest.mark.parametrize(
    ("tensor_parallel_size", "expected"),
    [(1, True), (2, False)],
)
def test_unset_triton_is_resolved_from_tensor_parallel_size(
    tmp_path: Path,
    job_ctx: NHXJobContext,
    monkeypatch: pytest.MonkeyPatch,
    tensor_parallel_size: int,
    expected: bool,
) -> None:
    """Unset means the compiler picks the only value that works: NeMo-RL asserts on
    Triton + TP > 1, so choosing wrong here is a crash, not a slowdown."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        finetuning_type=FinetuningType.LORA,
        lora=LoRAConfig(rank=16),
        tensor_parallel_size=tensor_parallel_size,
    )
    # Batch divisibility for tp=2 on 1 gpu would fail validate_for_training — this is the
    # compiler path only, so TP is just a knob on lora_cfg here.
    cfg = compile_grpo_config(step, job_ctx)
    assert cfg["policy"]["automodel_cfg"]["lora_cfg"]["use_triton"] is expected


@pytest.mark.parametrize("requested", [True, False])
def test_explicit_triton_is_passed_through_verbatim(
    tmp_path: Path,
    job_ctx: NHXJobContext,
    monkeypatch: pytest.MonkeyPatch,
    requested: bool,
) -> None:
    """An explicit choice survives compilation. The TP > 1 conflict is rejected up in
    ``GRPOTraining``, so the compiler never has to second-guess the caller."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        finetuning_type=FinetuningType.LORA,
        lora=LoRAConfig(rank=16, use_triton=requested),
    )
    cfg = compile_grpo_config(step, job_ctx)
    assert cfg["policy"]["automodel_cfg"]["lora_cfg"]["use_triton"] is requested


def test_sandbox_egress_comes_from_the_compiled_step_not_service_config(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """allow_internet must follow gym.allow_internet on the step config.

    RlConfig is not readable from the training pod, so the compiler resolves the operator
    setting and passes it through. Reading it here instead would silently use the default.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None
    step.gym.allow_internet = False

    nemo_gym = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]
    sandbox = nemo_gym["sandbox"]
    assert sandbox["allow_internet"] is False
    assert nemo_gym["environment_offline"] is True

    step.gym.allow_internet = True
    nemo_gym = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]
    sandbox = nemo_gym["sandbox"]
    assert sandbox["allow_internet"] is True
    assert nemo_gym["environment_offline"] is False


def test_public_dns_allow_reaches_the_sandbox_network_policy(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operator-configured suffixes must land where NeMo-RL reads them.

    NeMo-RL takes them from ``sandbox.network_policy.public_dns_allow`` (nemo_gym_actor), not
    from ``sandbox`` directly, and only consults them when ``allow_internet`` is set. Its
    built-in list is ``*.com``/``*.org``, so an index on any other TLD needs this to resolve.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None

    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert sandbox["network_policy"]["public_dns_allow"] == []

    step.gym.allow_internet = True
    step.gym.public_dns_allow = ["hub.primeintellect.ai"]
    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert sandbox["network_policy"]["public_dns_allow"] == ["hub.primeintellect.ai"]


def test_compiled_config_survives_the_yaml_round_trip(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The compiled dict must round-trip through the writer/reader pair the job uses.

    ``TrainingRunner._compile_library_config`` writes it with ``yaml.dump`` and the driver
    reads it back with ``OmegaConf.load``, whose loader is SafeLoader-based. ``yaml.dump``
    happily emits ``!!python/tuple`` for a tuple, which that loader then refuses -- so a
    tuple anywhere in the config kills the job at driver start with an opaque
    ``ConstructorError`` pointing at a line number, minutes after compile succeeded.
    ``yaml.safe_load`` stands in for OmegaConf's loader here (omegaconf is a NeMo-RL image
    dependency, not a platform one) and rejects the same tags. Asserting on the round trip
    rather than on any one field catches the next non-plain value here, not on a cluster.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None
    step.gym.allow_internet = True
    step.gym.public_dns_allow = ["hub.primeintellect.ai"]

    cfg = compile_grpo_config(step, job_ctx)
    config_path = tmp_path / "nemo_rl_config.yaml"
    with config_path.open("w", encoding="utf-8") as handle:
        yaml.dump(cfg, handle, default_flow_style=False)

    text = config_path.read_text(encoding="utf-8")
    assert "!!python/" not in text
    loaded = yaml.safe_load(text)
    assert loaded["env"]["nemo_gym"]["sandbox"]["network_policy"]["public_dns_allow"] == ["hub.primeintellect.ai"]


def test_sandbox_server_protocol_reaches_the_host_provider(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scheme must be declarable, because NeMo-RL cannot know it.

    NeMo-RL defaults the health/rollout proxy URLs to https. Against a plain-HTTP
    in-cluster OpenSandbox server every poll then stalls in the TLS handshake and the job
    dies after ready_timeout_s with a bare `<urlopen error timed out>`. The same key also
    feeds the SDK connection used by create_host, so create and health cannot disagree.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None

    # Unset leaves NeMo-RL's https default in place rather than asserting one here.
    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert "protocol" not in sandbox["host_provider_options"]["connection"]

    step.gym.sandbox_server_protocol = "http"
    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert sandbox["host_provider_options"]["connection"]["protocol"] == "http"


def test_the_sdk_request_timeout_covers_the_hosts_ready_wait(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The driver lengthens the create timeout itself. A value set here also covers destroy."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]

    assert "request_timeout_s" not in sandbox["host_provider_options"]["connection"]


def test_generation_sampling_comes_from_the_grpo_hyperparameters(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Temperature has to reach policy.generation, which is what stamps every Gym row.

    ``_prepare_nemo_gym_rows`` copies temperature/top_p/max_output_tokens from that block
    onto each row before it is POSTed, so this is the single point that decides how both
    colocated and sandboxed rollouts sample.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, grpo=GRPOConfig(num_generations_per_prompt=4, temperature=0.7, top_k=20))

    generation = compile_grpo_config(step, job_ctx)["policy"]["generation"]
    assert generation["temperature"] == 0.7
    assert generation["top_k"] == 20
    # Neutral value, not a knob: the job schema exposes no top_p.
    assert generation["top_p"] == 1.0
    # Validation uses the same profile. A val_* that differs is a separate code
    # path, and NeMo-Gym rejects a val_top_k that is not also the train top_k.
    assert generation["val_temperature"] == 0.7
    assert generation["val_top_p"] == 1.0
    assert generation["val_top_k"] == 20


def test_generation_samples_the_full_distribution_by_default(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset top_k means no truncation, which is what standard GRPO does."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    assert compile_grpo_config(step, job_ctx)["policy"]["generation"]["top_k"] is None


def test_generation_temperature_defaults_to_one(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The previous hardcoded value stays the default, so existing jobs do not shift."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    assert compile_grpo_config(step, job_ctx)["policy"]["generation"]["temperature"] == 1.0


def test_normalize_rewards_reaches_the_block_the_estimator_reads(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The advantage estimator reads `grpo.adv_estimator`, not `grpo`.

    NeMo-RL's YAML recipes wire the two together with OmegaConf interpolation, which
    this config never goes through -- it is assembled in Python. Writing only the
    top-level field left AdvEstimatorConfig on its own default of True, so asking for
    unnormalized advantages did nothing and said nothing.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, normalize_rewards=False, use_leave_one_out_baseline=False),
    )

    grpo_cfg = compile_grpo_config(step, job_ctx)["grpo"]
    assert grpo_cfg["adv_estimator"]["name"] == "grpo"
    assert grpo_cfg["adv_estimator"]["normalize_rewards"] is False
    assert grpo_cfg["adv_estimator"]["use_leave_one_out_baseline"] is False
    # Written in both places so the config matches a resolved NeMo-RL recipe, which
    # carries the top-level pair as the interpolation source.
    assert grpo_cfg["normalize_rewards"] is False
    assert grpo_cfg["use_leave_one_out_baseline"] is False


def test_advantage_estimation_defaults_are_unchanged(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both were effectively on before they were knobs; a default job must not shift."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    estimator = compile_grpo_config(step, job_ctx)["grpo"]["adv_estimator"]
    assert estimator["normalize_rewards"] is True
    assert estimator["use_leave_one_out_baseline"] is True


def test_advantage_clip_bounds_reach_the_grpo_block(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Applied after normalization, so they live on `grpo` rather than on the loss."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, advantage_clip_low=-5.0, advantage_clip_high=5.0),
    )

    grpo_cfg = compile_grpo_config(step, job_ctx)["grpo"]
    assert grpo_cfg["advantage_clip_low"] == -5.0
    assert grpo_cfg["advantage_clip_high"] == 5.0


def test_advantages_are_unbounded_by_default(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """None on both sides is NeMo-RL's default and standard GRPO."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    grpo_cfg = compile_grpo_config(step, job_ctx)["grpo"]
    assert grpo_cfg["advantage_clip_low"] is None
    assert grpo_cfg["advantage_clip_high"] is None


def test_loss_clipping_and_correction_knobs_reach_the_loss(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All three belong to ClippedPGLossConfig, so they compile into `loss_fn`."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(
            num_generations_per_prompt=4,
            ratio_clip_c=3.0,
            use_on_policy_kl_approximation=False,
            use_importance_sampling_correction=False,
        ),
    )

    loss_fn = compile_grpo_config(step, job_ctx)["loss_fn"]
    assert loss_fn["ratio_clip_c"] == 3.0
    assert loss_fn["use_on_policy_kl_approximation"] is False
    assert loss_fn["use_importance_sampling_correction"] is False


def test_loss_knob_defaults_are_unchanged(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """These two were hardcoded on before they were knobs; the default keeps them on.

    NeMo-RL's own defaults are False. The platform has been running with them True, so
    the default here follows the platform rather than the library: turning them into
    settings must not silently change the loss every existing job computes.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    loss_fn = compile_grpo_config(step, job_ctx)["loss_fn"]
    assert loss_fn["use_on_policy_kl_approximation"] is True
    assert loss_fn["use_importance_sampling_correction"] is True
    # Dual clipping stays off unless asked for, matching NeMo-RL.
    assert loss_fn["ratio_clip_c"] is None


def test_max_new_tokens_is_independent_of_max_seq_length(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generation length must be settable without shrinking the context.

    max_seq_length sizes the context in three places (total sequence, vLLM max_model_len,
    and previously the generation cap). Bounding response length by lowering it would also
    shrink the prompt budget, so the two have to be separate fields.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, grpo=GRPOConfig(num_generations_per_prompt=4, max_new_tokens=128))

    policy = compile_grpo_config(step, job_ctx)["policy"]
    assert policy["generation"]["max_new_tokens"] == 128
    # Context is untouched: max_seq_length still sizes both of these.
    assert policy["max_total_sequence_length"] == 512
    assert policy["generation"]["vllm_cfg"]["max_model_len"] == 512


def test_max_new_tokens_defaults_to_the_full_context(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset keeps NeMo-RL's own recipe convention: generate until the context runs out."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    policy = compile_grpo_config(step, job_ctx)["policy"]
    assert policy["generation"]["max_new_tokens"] == policy["max_total_sequence_length"]


def test_sandbox_resources_reach_the_sandbox_when_the_operator_sets_them(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sandbox runs a Gym server per config entry plus its own Ray instance.

    On the OpenSandbox default that is enough to be OOMKilled mid-rollout, which surfaces
    to the training pod as a proxy 502 rather than as a memory error, so the operator needs
    a way to size the pod.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None
    step.gym.sandbox_resources = {"cpu": "2", "memory": "8Gi"}

    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert sandbox["resources"] == {"cpu": "2", "memory": "8Gi"}
    # create.resource must match resources.
    assert sandbox["host_provider_options"]["create"] == {"resource": {"cpu": "2", "memory": "8Gi"}}


def test_memory_mib_is_converted_to_an_sdk_memory_limit(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None
    step.gym.sandbox_resources = {"cpu": "2", "memory_mib": "8192"}

    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]

    assert sandbox["resources"] == {"cpu": "2", "memory_mib": "8192"}
    assert sandbox["host_provider_options"]["create"] == {"resource": {"cpu": "2", "memory": "8192Mi"}}


def test_sandbox_resources_unset_leaves_the_provider_default(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset must not be emitted at all rather than this compiler asserting a size.

    The dump is exclude_none, so an unset value leaves the key off entirely and NeMo-RL's
    own default applies.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert "resources" not in sandbox


def test_sandbox_ttl_reaches_the_sandbox_when_the_operator_sets_it(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ttl_s reaps leaked sandboxes, so it has to outlast the longest accepted run.

    NeMo-RL defaults it to 4h. A GRPO job that runs longer loses its sandbox mid-rollout
    and dies with a proxy 502, which reads as a transport fault rather than an expiry.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None
    step.gym.sandbox_ttl_s = 86_400

    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert sandbox["ttl_s"] == 86_400


def test_sandbox_ttl_unset_keeps_the_nemo_rl_default(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert sandbox["ttl_s"] == 14_400


def test_lora_exclude_modules_turns_off_match_all_linear(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Automodel's ModuleMatcher rejects match_all_linear alongside exclude_modules, and it
    raises inside the policy worker -- after Ray, vLLM and the Gym sandbox are all up.

    Exclude-only is how NemotronH has to be configured: its Mamba mixer gives LoRA no
    gradient on out_proj under the CUDA-kernel path.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        finetuning_type=FinetuningType.LORA,
        lora=LoRAConfig(rank=128, alpha=512, exclude_modules=["*out_proj*"], use_triton=False),
    )
    lora_cfg = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]["lora_cfg"]

    assert lora_cfg["exclude_modules"] == ["*out_proj*"]
    assert lora_cfg["target_modules"] == []
    assert lora_cfg["match_all_linear"] is False


def test_lora_target_modules_turn_off_match_all_linear(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        finetuning_type=FinetuningType.LORA,
        lora=LoRAConfig(rank=16, target_modules=["*_proj"]),
    )
    lora_cfg = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]["lora_cfg"]

    assert lora_cfg["target_modules"] == ["*_proj"]
    assert lora_cfg["match_all_linear"] is False


def test_lora_without_module_lists_matches_all_linear(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No lists at all is the one case that should still adapt every linear layer."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        finetuning_type=FinetuningType.LORA,
        lora=LoRAConfig(rank=16),
    )
    lora_cfg = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]["lora_cfg"]

    assert lora_cfg["match_all_linear"] is True
    assert lora_cfg["target_modules"] == []
    assert lora_cfg["exclude_modules"] == []


def test_automodel_all_weights_requests_consolidated_safetensors(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    compiled = compile_grpo_config(step, job_ctx)
    checkpoint = compiled["policy"]["automodel_cfg"]["checkpoint"]

    assert "_v2" not in compiled["policy"]["automodel_cfg"]
    # No v4_compatible: the export writes the in-memory transformers v5 config.json.
    assert checkpoint == {"model_save_format": "safetensors", "save_consolidated": "every"}
    assert "model_save_format" not in compiled["checkpointing"]
    assert "save_consolidated" not in compiled["checkpointing"]


def test_automodel_lora_still_requests_consolidated_export(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        finetuning_type=FinetuningType.LORA,
        lora=LoRAConfig(rank=8, alpha=16),
    )
    checkpoint = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]["checkpoint"]

    assert checkpoint["save_consolidated"] == "every"
    assert checkpoint["model_save_format"] == "safetensors"


def test_expert_parallel_size_reaches_dtensor(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``automodel_cfg.expert_parallel_size`` is what Automodel shards experts with."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, expert_parallel_size=8)
    dtensor_cfg = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]

    assert dtensor_cfg["expert_parallel_size"] == 8
    assert "_v2" not in dtensor_cfg


def test_activation_checkpointing_on_moe_ignores_the_router(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recomputing the router is what makes AC crash on an MoE.

    The bf16 top-k is nondeterministic, so the recomputed forward can route a token to a
    different expert than the saved one did; the permutation buffers then differ by a row
    and backward raises CheckpointError out of a TE kernel. Automodel only saves the router
    output when this is set.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, expert_parallel_size=8, activation_checkpointing=True)
    dtensor_cfg = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]

    assert dtensor_cfg["activation_checkpointing"] is True
    assert dtensor_cfg["moe_parallelizer"] == {"ignore_router_for_ac": True}


@pytest.mark.parametrize(
    ("expert_parallel_size", "activation_checkpointing"),
    [(8, False), (1, True), (1, False)],
)
def test_moe_parallelizer_omitted_without_both_moe_and_checkpointing(
    tmp_path: Path,
    job_ctx: NHXJobContext,
    monkeypatch: pytest.MonkeyPatch,
    expert_parallel_size: int,
    activation_checkpointing: bool,
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        expert_parallel_size=expert_parallel_size,
        activation_checkpointing=activation_checkpointing,
    )
    dtensor_cfg = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]

    assert "moe_parallelizer" not in dtensor_cfg


def test_expert_parallel_size_omitted_when_unused(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    dtensor_cfg = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]

    assert "expert_parallel_size" not in dtensor_cfg


def test_automodel_kwargs_reach_dtensor(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """force_hf is what makes NemotronH loadable at all on the Automodel path."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, automodel_kwargs={"force_hf": True}),
    )
    dtensor_cfg = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]

    assert dtensor_cfg["automodel_kwargs"] == {"force_hf": True}
    assert "_v2" not in dtensor_cfg


def test_automodel_kwargs_omitted_when_unset(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    assert "automodel_kwargs" not in compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]


def test_router_aux_loss_coef_becomes_an_hf_config_override(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.0 is the value an MoE RL run wants, so the field is checked against None, not
    truthiness -- an ``if coef:`` guard would drop it."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, router_aux_loss_coef=0.0),
    )

    assert compile_grpo_config(step, job_ctx)["policy"]["hf_config_overrides"] == {"router_aux_loss_coef": 0.0}


# 0: Nemotron 3 Nano 4B records a depth of 0. Its remote NemotronHForCausalLM has no such
# kwarg, so sending num_nextn_predict_layers=0 failed GRPO model init with a TypeError.
@pytest.mark.parametrize("num_nextn_predict_layers", [None, 0])
def test_hf_config_overrides_omitted_when_router_coef_unset(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch, num_nextn_predict_layers: int | None
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, num_nextn_predict_layers=num_nextn_predict_layers)

    assert "hf_config_overrides" not in compile_grpo_config(step, job_ctx)["policy"]


def test_vllm_tensor_parallel_size_is_independent_of_training_tp(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 30B model needs several GPUs to hold inference weights while NeMo-RL's recipe for it
    keeps DTensor at tp=1, since tensor parallelism over hybrid Mamba layers is untested.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        tensor_parallel_size=1,
        grpo=GRPOConfig(num_generations_per_prompt=4, vllm_tensor_parallel_size=4),
    )
    policy = compile_grpo_config(step, job_ctx)["policy"]

    assert policy["generation"]["vllm_cfg"]["tensor_parallel_size"] == 4
    assert policy["automodel_cfg"]["tensor_parallel_size"] == 1


def test_vllm_tensor_parallel_size_falls_back_to_the_coupled_default(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset falls back to min(training tp, gpus per node)."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, tensor_parallel_size=2)

    vllm_cfg = compile_grpo_config(step, job_ctx)["policy"]["generation"]["vllm_cfg"]
    # _prepared_step pins num_gpus_per_node=1, so the min clamps to it.
    assert vllm_cfg["tensor_parallel_size"] == 1


def test_vllm_expert_parallel_size_defaults_to_one(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, expert_parallel_size=8)

    vllm_cfg = compile_grpo_config(step, job_ctx)["policy"]["generation"]["vllm_cfg"]
    assert vllm_cfg["expert_parallel_size"] == 1


def test_vllm_expert_parallel_size_is_independent_of_training_ep(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        expert_parallel_size=2,
        grpo=GRPOConfig(num_generations_per_prompt=4, vllm_expert_parallel_size=4),
    )
    policy = compile_grpo_config(step, job_ctx)["policy"]

    assert policy["generation"]["vllm_cfg"]["expert_parallel_size"] == 4
    assert policy["automodel_cfg"]["expert_parallel_size"] == 2


def test_vllm_gpu_memory_utilization_is_configurable(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, vllm_gpu_memory_utilization=0.7),
    )
    default_step, _ = _prepared_step(tmp_path)

    assert compile_grpo_config(step, job_ctx)["policy"]["generation"]["vllm_cfg"]["gpu_memory_utilization"] == 0.7
    assert (
        compile_grpo_config(default_step, job_ctx)["policy"]["generation"]["vllm_cfg"]["gpu_memory_utilization"] == 0.5
    )


def test_compiled_config_carries_the_progress_reporting_extras(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The compiled grpo block is the only channel to the driver's logger.

    ``grpo_driver`` builds NemoRLLogger via ``for_schedule``, reading these three with
    getattr. They are extras NeMo-RL never looks at, so nothing downstream fails loudly if
    the compiler stops emitting them -- progress reporting just silently reverts to
    defaults, and the job still succeeds.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    grpo = compile_grpo_config(step, job_ctx)["grpo"]

    assert grpo["steps_per_epoch"] >= 1
    assert "progress_time_series_metrics" in grpo
    assert "progress_min_report_interval_seconds" in grpo


def test_rollout_chunk_size_defaults_to_the_upstream_value(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset carries NeMo-RL's own default, so an undeclared knob changes no behaviour.

    Same shape as ttl_s: the mirror holds a non-null default, so the key is always emitted
    and only its value tracks whether the operator declared one.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None
    assert step.gym.sandbox_rollout_chunk_size is None

    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert sandbox["rollout_chunk_size"] == DEFAULT_ROLLOUT_CHUNK_SIZE


def test_operator_can_pin_the_rollout_chunk_size(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Long generations can make one chunk outlive the sandbox proxy's per-request cap.

    That cap is fixed by the OpenSandbox server build, not exposed in its config, so the
    workable chunk size is deployment-specific and has to be declarable.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None

    step.gym.sandbox_rollout_chunk_size = 2
    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert sandbox["rollout_chunk_size"] == 2


def test_rollout_max_in_flight_defaults_to_the_upstream_value(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset leaves NeMo-RL's default, so declaring the knob is never required."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None
    assert step.gym.sandbox_rollout_max_in_flight is None

    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert sandbox["rollout_max_in_flight"] == DEFAULT_ROLLOUT_MAX_IN_FLIGHT


def test_operator_can_pin_the_rollout_max_in_flight(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lowering chunk_size without raising this throttles the step.

    In-flight rollouts are chunk_size × max_in_flight, so a deployment that shrinks
    chunks to stay under the proxy cap has to raise concurrency if it wants the same
    throughput it had before chunking.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    assert step.gym is not None

    step.gym.sandbox_rollout_max_in_flight = 64
    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]
    assert sandbox["rollout_max_in_flight"] == 64


def test_dapo_components_default_off(tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unstated job must compile to the same NeMo-RL config as before these knobs existed."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    cfg = compile_grpo_config(step, job_ctx)
    assert cfg["grpo"]["use_dynamic_sampling"] is False
    assert cfg["grpo"]["batch_multiplier"] == 1.0
    assert cfg["grpo"]["reward_shaping"] == {"enabled": False}
    # ClippedPGLossFn gates the whole TIS block on the type being non-null.
    assert cfg["loss_fn"]["truncated_importance_sampling_type"] is None


def test_internal_grpo_config_rejects_batch_multiplier_below_one() -> None:
    """The step config is what the container deserializes; keep the DAPO floor here too."""
    with pytest.raises(ValueError, match="batch_multiplier"):
        GRPOConfig(batch_multiplier=0.5)


def test_truncated_importance_sampling_reaches_the_loss_fn(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TIS bounds the rollout-vs-training importance weights, which is what stops a run
    whose ``token_mult_prob_error`` is climbing from training against a policy that no
    longer generated its data. It only takes effect through ``loss_fn``.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(
            num_generations_per_prompt=4,
            truncated_importance_sampling_type="icepop",
            truncated_importance_sampling_ratio=5.0,
            truncated_importance_sampling_ratio_min=0.5,
        ),
    )

    loss_fn = compile_grpo_config(step, job_ctx)["loss_fn"]
    assert loss_fn["truncated_importance_sampling_type"] == "icepop"
    assert loss_fn["truncated_importance_sampling_ratio"] == 5.0
    assert loss_fn["truncated_importance_sampling_ratio_min"] == 0.5
    # seq-mask-tis asserts against this, and NeMo-RL reads it from the same block.
    assert loss_fn["sequence_level_importance_ratios"] is False
    assert loss_fn["use_importance_sampling_correction"] is True


def test_dynamic_sampling_and_reward_shaping_reach_grpo(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both live on the grpo block, and reward_shaping is gated on its own ``enabled``."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(
            num_generations_per_prompt=4,
            use_dynamic_sampling=True,
            batch_multiplier=4.0,
            dynamic_sampling_max_gen_batches=6,
            reward_shaping={"stop_properly_penalty_coef": 0.0},
        ),
    )

    grpo = compile_grpo_config(step, job_ctx)["grpo"]
    assert grpo["use_dynamic_sampling"] is True
    assert grpo["batch_multiplier"] == 4.0
    assert grpo["dynamic_sampling_max_gen_batches"] == 6
    assert grpo["reward_shaping"] == {"enabled": True, "stop_properly_penalty_coef": 0.0}


def test_reward_scaling_reaches_grpo(tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch) -> None:
    """The DAPO recipes map a binary verifier's [0,1] onto [-1,1] before advantages.

    Unlike shaping, every bound has a non-null default, so the block is always emitted and
    only ``enabled`` decides whether NeMo-RL applies it.
    """
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, grpo=GRPOConfig(num_generations_per_prompt=4))
    assert compile_grpo_config(step, job_ctx)["grpo"]["reward_scaling"] == {"enabled": False}

    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(
            num_generations_per_prompt=4,
            reward_scaling={"source_min": 0.0, "source_max": 1.0, "target_min": -1.0, "target_max": 1.0},
        ),
    )
    assert compile_grpo_config(step, job_ctx)["grpo"]["reward_scaling"] == {
        "enabled": True,
        "source_min": 0.0,
        "source_max": 1.0,
        "target_min": -1.0,
        "target_max": 1.0,
    }


def test_batching_defaults_to_dynamic_with_derived_budget(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default is dynamic, with a budget derived as max_seq_length * micro_batch_size."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, grpo=GRPOConfig(num_generations_per_prompt=4))
    policy = compile_grpo_config(step, job_ctx)["policy"]

    # max_seq_length=512, micro_batch_size=1 from the fixture.
    assert policy["dynamic_batching"] == {
        "enabled": True,
        "train_mb_tokens": 512,
        "logprob_mb_tokens": 512,
        "sequence_length_round": 64,
    }
    assert policy["sequence_packing"] == {"enabled": False}


def test_batching_static_disables_both(tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, batching_strategy=BatchingStrategy.STATIC),
    )
    policy = compile_grpo_config(step, job_ctx)["policy"]
    assert policy["dynamic_batching"] == {"enabled": False}
    assert policy["sequence_packing"] == {"enabled": False}


def test_batching_sequence_packing_carries_algorithm(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(
            num_generations_per_prompt=4,
            batching_strategy=BatchingStrategy.SEQUENCE_PACKING,
            train_mb_tokens=2048,
        ),
    )
    policy = compile_grpo_config(step, job_ctx)["policy"]
    assert policy["dynamic_batching"] == {"enabled": False}
    # No sequence_length_round: NeMo-RL only ever reads it off dynamic_batching, so
    # emitting it here would be a dead key that reads as if packing honoured it.
    assert policy["sequence_packing"] == {
        "enabled": True,
        "train_mb_tokens": 2048,
        "logprob_mb_tokens": 2048,
        "algorithm": "modified_first_fit_decreasing",
    }


@pytest.mark.parametrize("strategy", list(BatchingStrategy))
def test_batching_modes_are_never_both_enabled(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch, strategy: BatchingStrategy
) -> None:
    """NeMo-RL asserts the pair is mutually exclusive; violating it fails only after the
    model download and vLLM startup, so pin the invariant here."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, grpo=GRPOConfig(num_generations_per_prompt=4, batching_strategy=strategy))
    policy = compile_grpo_config(step, job_ctx)["policy"]
    assert not (policy["dynamic_batching"]["enabled"] and policy["sequence_packing"]["enabled"])


def test_batching_rejects_budget_below_max_seq_length(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A budget under max_seq_length leaves the longest rollout unable to fit anywhere."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, train_mb_tokens=256),  # fixture max_seq_length=512
    )
    with pytest.raises(ValueError, match="below max_seq_length"):
        compile_grpo_config(step, job_ctx)


def test_sequence_packing_rejected_under_context_parallel(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AutomodelPolicyWorker rejects packing under CP; catch it at compile time instead."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, batching_strategy=BatchingStrategy.SEQUENCE_PACKING),
    )
    step.parallelism.context_parallel_size = 2
    with pytest.raises(ValueError, match="not supported with context_parallel_size"):
        compile_grpo_config(step, job_ctx)

    # dynamic has no such restriction on the GRPO Automodel path.
    assert step.training.grpo is not None
    step.training.grpo.batching_strategy = BatchingStrategy.DYNAMIC
    assert compile_grpo_config(step, job_ctx)["policy"]["dynamic_batching"]["enabled"] is True


def test_hf_config_overrides_passthrough_preserves_nesting(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested keys must survive: Qwen3.5 reads router_aux_loss_coef under text_config."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    overrides = {"text_config": {"router_aux_loss_coef": 0.0}}
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, hf_config_overrides=overrides),
    )
    cfg = compile_grpo_config(step, job_ctx)
    assert cfg["policy"]["hf_config_overrides"] == {"text_config": {"router_aux_loss_coef": 0.0}}
    # Copied, not aliased: the caller's dict must not be mutated by compilation.
    assert overrides == {"text_config": {"router_aux_loss_coef": 0.0}}


def test_hf_config_overrides_absent_leaves_key_off(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, grpo=GRPOConfig(num_generations_per_prompt=4))
    assert "hf_config_overrides" not in compile_grpo_config(step, job_ctx)["policy"]


def test_router_aux_loss_coef_layers_onto_passthrough(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scalar shortcut still writes top-level, alongside unrelated nested overrides."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(
            num_generations_per_prompt=4,
            router_aux_loss_coef=0.0,
            hf_config_overrides={"text_config": {"rope_theta": 1000.0}},
        ),
    )
    assert compile_grpo_config(step, job_ctx)["policy"]["hf_config_overrides"] == {
        "text_config": {"rope_theta": 1000.0},
        "router_aux_loss_coef": 0.0,
    }


class TestGrpoPassthroughKnobs:
    """Fields that exist so a caller can reach NeMo-RL config the platform models partially."""

    @pytest.fixture(autouse=True)
    def _pvc_claim(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")

    def test_vllm_kwargs_sit_beside_vllm_cfg_not_inside_it(self, tmp_path: Path, job_ctx: NHXJobContext) -> None:
        """NeMo-RL reads policy.generation.vllm_kwargs as a sibling; nesting it would be ignored."""
        step, _ = _prepared_step(
            tmp_path, grpo=GRPOConfig(num_generations_per_prompt=4, vllm_kwargs={"moe_backend": "triton"})
        )

        cfg = compile_grpo_config(step, job_ctx)

        generation = cfg["policy"]["generation"]
        assert generation["vllm_kwargs"] == {"moe_backend": "triton"}
        assert "vllm_kwargs" not in generation["vllm_cfg"]

    def test_processor_kwargs_reach_the_policy_processor(self, tmp_path: Path, job_ctx: NHXJobContext) -> None:
        step, _ = _prepared_step(tmp_path, has_vision_tower=True)
        step.model.processor_kwargs = {"min_num_patches": 256, "max_num_patches": 2304}

        cfg = compile_grpo_config(step, job_ctx)

        assert cfg["policy"]["tokenizer"]["tokenizer_kwargs"] == {"min_num_patches": 256, "max_num_patches": 2304}
        assert "mm_processor_kwargs" not in cfg["policy"]["generation"]["vllm_kwargs"]

    @pytest.mark.parametrize("parser", ["hermes", None], ids=["model-declares-parser", "no-parser"])
    def test_rollout_chat_server_gets_the_model_tool_parser(
        self, tmp_path: Path, job_ctx: NHXJobContext, parser: str | None
    ) -> None:
        """vLLM rejects auto or named tool_choice when the rollout chat server has no tool parser."""
        step, _ = _prepared_step(tmp_path, has_vision_tower=True)
        step.model.tool_call_parser = parser

        vllm_cfg = compile_grpo_config(step, job_ctx)["policy"]["generation"]["vllm_cfg"]

        if parser is None:
            assert "http_server_serving_chat_kwargs" not in vllm_cfg
        else:
            assert vllm_cfg["http_server_serving_chat_kwargs"] == {"tool_parser": parser}

    def test_vllm_kwargs_absent_when_unset(self, tmp_path: Path, job_ctx: NHXJobContext) -> None:
        step, _ = _prepared_step(tmp_path)

        cfg = compile_grpo_config(step, job_ctx)

        assert "vllm_kwargs" not in cfg["policy"]["generation"]

    def test_logprob_chunk_size_overrides_the_platform_default(self, tmp_path: Path, job_ctx: NHXJobContext) -> None:
        step, _ = _prepared_step(tmp_path, grpo=GRPOConfig(num_generations_per_prompt=4, logprob_chunk_size=512))

        assert compile_grpo_config(step, job_ctx)["policy"]["logprob_chunk_size"] == 512

    def test_logprob_chunk_size_defaults_to_2048(self, tmp_path: Path, job_ctx: NHXJobContext) -> None:
        step, _ = _prepared_step(tmp_path)

        assert compile_grpo_config(step, job_ctx)["policy"]["logprob_chunk_size"] == 2048

    def test_env_vars_merge_over_the_platform_default(self, tmp_path: Path, job_ctx: NHXJobContext) -> None:
        step, _ = _prepared_step(tmp_path)
        step.parallelism.env_vars = {"PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True"}

        env = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]["env_vars"]

        assert env["PYTORCH_CUDA_ALLOC_CONF"] == "expandable_segments:True"

    def test_moe_parallelizer_merges_and_keeps_ignore_router_for_ac(
        self, tmp_path: Path, job_ctx: NHXJobContext
    ) -> None:
        """Replacing the block wholesale would drop the flag that prevents the AC recompute crash."""
        step, _ = _prepared_step(
            tmp_path,
            expert_parallel_size=2,
            activation_checkpointing=True,
            grpo=GRPOConfig(num_generations_per_prompt=4, moe_parallelizer={"some_other_knob": 7}),
        )
        step.parallelism.num_gpus_per_node = 2

        moe = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]["moe_parallelizer"]

        assert moe == {"ignore_router_for_ac": True, "some_other_knob": 7}


class TestGrpoOptimizerPassthrough:
    @pytest.fixture(autouse=True)
    def _pvc_claim(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")

    def test_optimizer_name_and_kwargs_reach_the_recipe(self, tmp_path: Path, job_ctx: NHXJobContext) -> None:
        step, _ = _prepared_step(tmp_path)
        step.optimizer.optimizer_name = "transformer_engine.pytorch.optimizers.fused_adam.FusedAdam"
        step.optimizer.optimizer_kwargs = {"master_weights": True, "exp_avg_dtype": "torch.bfloat16"}

        optimizer = compile_grpo_config(step, job_ctx)["policy"]["optimizer"]

        assert optimizer["name"] == "transformer_engine.pytorch.optimizers.fused_adam.FusedAdam"
        assert optimizer["kwargs"]["master_weights"] is True
        assert optimizer["kwargs"]["exp_avg_dtype"] == "torch.bfloat16"
        assert optimizer["kwargs"]["lr"] == step.optimizer.learning_rate
        # torch.optim-only flags: FusedAdam.__init__ takes neither and has no **kwargs.
        assert "foreach" not in optimizer["kwargs"]
        assert "fused" not in optimizer["kwargs"]

    def test_caller_kwargs_win_over_ours(self, tmp_path: Path, job_ctx: NHXJobContext) -> None:
        """A caller asking for torch's fused kernel gets it; our default would otherwise disable it."""
        step, _ = _prepared_step(tmp_path)
        step.optimizer.optimizer_kwargs = {"fused": True}

        assert compile_grpo_config(step, job_ctx)["policy"]["optimizer"]["kwargs"]["fused"] is True

    def test_stock_optimizer_is_unchanged_when_nothing_is_passed(self, tmp_path: Path, job_ctx: NHXJobContext) -> None:
        step, _ = _prepared_step(tmp_path)

        optimizer = compile_grpo_config(step, job_ctx)["policy"]["optimizer"]

        assert optimizer["name"] == "torch.optim.AdamW"
        assert optimizer["kwargs"]["fused"] is False


def test_full_result_tables_flag_absent_by_default(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off means the key is not written at all, matching NeMo-RL's own reference configs."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)
    wandb_cfg = compile_grpo_config(step, job_ctx)["logger"]["wandb"]

    assert "log_nemo_gym_full_result_tables" not in wandb_cfg


def test_full_result_tables_flag_reaches_logger_wandb(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NeMo-RL reads ``master_config.logger["wandb"]``; anywhere else and it silently
    never builds the Tables."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    monkeypatch.setenv("WANDB_API_KEY", "test-key")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, log_nemo_gym_full_result_tables=True),
        integrations=TrainingStepConfig.IntegrationsConfig(wandb=WandBConfig(project="p")),
    )
    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["logger"]["wandb_enabled"] is True
    assert cfg["logger"]["wandb"]["log_nemo_gym_full_result_tables"] is True
    # NeMo-RL pops it before wandb.init, so it must not leak into the policy block.
    assert "log_nemo_gym_full_result_tables" not in cfg["policy"]


def test_full_result_tables_flag_not_written_without_wandb(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With W&B off the flag cannot work, so the compiler must not write it.
    ``validate_for_training`` already rejects this pairing earlier."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    monkeypatch.delenv("WANDB_API_KEY", raising=False)
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, log_nemo_gym_full_result_tables=True),
    )
    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["logger"]["wandb_enabled"] is False
    assert "log_nemo_gym_full_result_tables" not in cfg["logger"]["wandb"]


def test_full_result_tables_warn_when_the_wandb_key_never_arrives(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The schema accepts integrations.wandb without api_key_secret (the key may come from the
    container env), so only the compiler knows W&B ended up off -- and it says so."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    monkeypatch.delenv("WANDB_API_KEY", raising=False)
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, log_nemo_gym_full_result_tables=True),
        integrations=TrainingStepConfig.IntegrationsConfig(wandb=WandBConfig(project="p")),
    )

    with caplog.at_level(logging.WARNING):
        cfg = compile_grpo_config(step, job_ctx)

    assert cfg["logger"]["wandb_enabled"] is False
    assert "log_nemo_gym_full_result_tables" not in cfg["logger"]["wandb"]
    assert "rollout Tables will not be written" in caplog.text


def test_grpo_vision_checkpoint_sets_is_vlm_and_leaves_image_urls(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset = _prepared_step(
        tmp_path, finetuning_type=FinetuningType.LORA, lora=LoRAConfig(), has_vision_tower=True
    )
    row = {
        "task_idx": 0,
        "vf_env_id": "ascii-tree",
        "responses_create_params": {
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "page.png"}},
                        {"type": "text", "text": "read"},
                    ],
                }
            ]
        },
        "agent_ref": {"name": "verifiers_agent"},
        "answer": "42",
        "example_id": "ex-0",
        "info": {},
    }
    (dataset / "training.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["policy"]["is_vlm"] is True
    freeze = cfg["policy"]["automodel_cfg"]["automodel_kwargs"]["freeze_config"]
    assert freeze["freeze_vision_tower"] is True
    assert freeze["freeze_language_model"] is False
    assert cfg["policy"]["generation"]["vllm_kwargs"]["limit_mm_per_prompt"] == {"image": 1}
    assert cfg["policy"]["generation"]["vllm_kwargs"]["skip_mm_profiling"] is True
    assert cfg["policy"]["automodel_cfg"]["lora_cfg"]["exclude_modules"] == [
        "*vision*",
        "*visual*",
        "*image_encoder*",
        "*multi_modal_projector*",
        "*audio*",
        "*sound*",
        "*mlp1*",
        "*lm_head*",
    ]
    assert "image_url" in (dataset / "training.jsonl").read_text(encoding="utf-8")


def test_grpo_vision_unions_a_caller_exclude_with_the_vision_patterns(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        finetuning_type=FinetuningType.LORA,
        lora=LoRAConfig(exclude_modules=["*.out_proj"]),
        has_vision_tower=True,
    )

    exclude = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]["lora_cfg"]["exclude_modules"]

    assert exclude[0] == "*vision*"
    assert exclude[-1] == "*.out_proj"


def test_grpo_nemotron_h_vision_excludes_mamba_out_proj_when_unset(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path, finetuning_type=FinetuningType.LORA, lora=LoRAConfig(), has_vision_tower=True)
    step.model.checkpoint_model_name = "NemotronH_Omni_Reasoning_V3"

    exclude = compile_grpo_config(step, job_ctx)["policy"]["automodel_cfg"]["lora_cfg"]["exclude_modules"]

    assert "*lm_head*" in exclude
    assert exclude[-1] == "*.out_proj"


def test_grpo_input_image_rows_count_as_images(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset = _prepared_step(tmp_path, has_vision_tower=True)
    row = {
        "responses_create_params": {
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_image", "image_url": "data:image/png;base64,aa", "detail": "auto"},
                        {"type": "input_text", "text": "how many cubes?"},
                    ],
                }
            ]
        },
        "agent_ref": {"type": "responses_api_agents", "name": "clevr_cogent_simple_agent"},
        "expected_answer": "3",
    }
    (dataset / "training.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["policy"]["generation"]["vllm_kwargs"]["limit_mm_per_prompt"] == {"image": 1}


def test_grpo_tool_images_raise_the_limit_above_the_prompt(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset = _prepared_step(tmp_path, has_vision_tower=True)
    row = {
        "responses_create_params": {
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_image", "image_url": "data:image/png;base64,aa", "detail": "auto"},
                        {"type": "input_text", "text": "how many cubes?"},
                    ],
                }
            ],
            "tools": [{"type": "function", "name": "inspect_scene"}],
        },
        "tool_images": 1,
        "agent_ref": {"type": "responses_api_agents", "name": "clevr_cogent_tool_agent"},
        "expected_answer": "3",
    }
    (dataset / "training.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["policy"]["generation"]["vllm_kwargs"]["limit_mm_per_prompt"] == {"image": 2}


def test_grpo_image_limit_is_the_widest_prompt(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset = _prepared_step(tmp_path, has_vision_tower=True)
    images = [{"type": "image_url", "image_url": {"url": f"page-{index}.png"}} for index in range(3)]
    row = {
        "responses_create_params": {
            "input": [{"role": "user", "content": [*images, {"type": "text", "text": "read"}]}]
        },
        "agent_ref": {"name": "verifiers_agent"},
        "answer": "42",
    }
    (dataset / "training.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["policy"]["generation"]["vllm_kwargs"]["limit_mm_per_prompt"] == {"image": 3}


@pytest.mark.parametrize(("max_rollout_turns", "expected"), [(1, 2), (2, 3)])
def test_grpo_image_limit_includes_the_validation_file(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch, max_rollout_turns: int, expected: int
) -> None:
    """Held-out inline images count, and each later turn can add a tool image on top."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, dataset = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, max_rollout_turns=max_rollout_turns),
        has_vision_tower=True,
    )
    images = [{"type": "image", "image": f"page-{index}.png"} for index in range(2)]
    row = {
        "responses_create_params": {
            "input": [{"role": "user", "content": [*images, {"type": "text", "text": "read"}]}]
        },
        "agent_ref": {"name": "verifiers_agent"},
        "answer": "42",
    }
    (dataset / "validation.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["policy"]["generation"]["vllm_kwargs"]["limit_mm_per_prompt"] == {"image": expected}


@pytest.mark.parametrize(("max_rollout_turns", "expected"), [(1, 1), (2, 1), (3, 2)])
def test_grpo_text_rows_on_a_vision_model_limit_images_to_the_tool_turns(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch, max_rollout_turns: int, expected: int
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, max_rollout_turns=max_rollout_turns),
        has_vision_tower=True,
    )

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["policy"]["generation"]["vllm_kwargs"]["limit_mm_per_prompt"] == {"image": expected}


def test_grpo_refuses_sequence_packing_for_a_vision_model(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        grpo=GRPOConfig(num_generations_per_prompt=4, batching_strategy=BatchingStrategy.SEQUENCE_PACKING),
        has_vision_tower=True,
    )

    with pytest.raises(ValueError, match="sequence_packing"):
        compile_grpo_config(step, job_ctx)


def test_caller_vllm_kwargs_and_lora_targets_are_kept(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(
        tmp_path,
        finetuning_type=FinetuningType.LORA,
        lora=LoRAConfig(target_modules=["*.q_proj"]),
        grpo=GRPOConfig(
            num_generations_per_prompt=4,
            max_rollout_turns=3,
            vllm_kwargs={"moe_backend": "triton", "limit_mm_per_prompt": {"image": 5}},
            automodel_kwargs={"freeze_config": {"freeze_vision_tower": False}},
        ),
        has_vision_tower=True,
        num_nextn_predict_layers=1,
    )

    cfg = compile_grpo_config(step, job_ctx)

    assert cfg["policy"]["generation"]["vllm_kwargs"]["moe_backend"] == "triton"
    assert cfg["policy"]["generation"]["vllm_kwargs"]["skip_mm_profiling"] is True
    # The caller's image limit beats the computed one (2 for three turns).
    assert cfg["policy"]["generation"]["vllm_kwargs"]["limit_mm_per_prompt"] == {"image": 5}
    assert cfg["policy"]["generation"]["vllm_kwargs"]["mm_processor_cache_gb"] == 0
    assert cfg["policy"]["automodel_cfg"]["automodel_kwargs"]["freeze_config"] == {"freeze_vision_tower": False}
    assert cfg["policy"]["automodel_cfg"]["lora_cfg"]["target_modules"] == ["*.q_proj"]
    assert cfg["policy"]["hf_config_overrides"]["num_nextn_predict_layers"] == 0


def test_sandboxed_grpo_needs_the_jobs_unique_id(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Labelling the sandboxes by name would let a same-named job in another workspace sweep or reach them."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    with pytest.raises(ValueError, match="NEMO_JOB_UID"):
        compile_grpo_config(step, replace(job_ctx, job_uid=None))


def test_sandboxed_grpo_mounts_the_jobs_storage_by_name(
    tmp_path: Path, job_ctx: NHXJobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the sandbox label moves to the unique id; the job's storage is still laid out by its name."""
    monkeypatch.setenv("NHX_JOB_STORAGE_PVC_CLAIM", "nhx-job-storage")
    step, _ = _prepared_step(tmp_path)

    sandbox = compile_grpo_config(step, job_ctx)["env"]["nemo_gym"]["sandbox"]

    assert "/job-123/" in f"/{sandbox['workspace_sub_path']}/"
    assert JOB_UID not in json.dumps(sandbox)
