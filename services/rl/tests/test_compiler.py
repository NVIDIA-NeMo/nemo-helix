# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compiler tests: public-spec → TrainingStepConfig mapping, executor selection,
and the 4-step HelixJobSpec shape."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.deployment import DeploymentParams, ToolCallParams
from nemo_helix_plugin.integrations import IntegrationsSpec, MlflowIntegration, WandbIntegration
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.models.types import ModelEntity
from nhx.common.entities.utils import get_random_id
from nhx.customization_common.schemas.file_io import model_upload_lifecycle
from nhx.customization_common.schemas.values import OutputNameType
from nhx.customization_common.service.platform_client import AsyncCustomizationHelixClients
from nhx.rl.app.constants import NHX_BROKER_PORT_ENVVAR, NHX_VLLM_PORT_ENVVAR
from nhx.rl.app.jobs.compiler import (
    _build_download_config,
    _build_model_entity_config,
    _build_training_step,
    _build_training_step_config,
    platform_job_config_compiler,
)
from nhx.rl.app.jobs.training.schemas import OptimizerType, TrainingType
from nhx.rl.entities.values import FinetuningType
from nhx.rl.schemas import (
    DPOTraining,
    GRPOTraining,
    GymEnvironmentImage,
    OutputResponse,
    ParallelismParams,
    RlJobOutput,
)
from sandboxed_gym.config import JOB_ID_METADATA_KEY


def _adapter_lookup(platform: AsyncCustomizationHelixClients) -> AsyncMock:
    """The mocked ``get_adapter`` on a test platform client."""
    return cast(AsyncMock, platform.models.get_adapter)


def _make_model_entity(fileset: str | None = "default/base-model") -> ModelEntity:
    return ModelEntity(
        id=get_random_id("model"),
        workspace="default",
        name="base-model",
        fileset=fileset,
        trust_remote_code=False,
        finetuning_type=None,
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )


@pytest.fixture
def sandbox_capable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cluster that can run sandboxed Gym, which GRPO compilation requires.

    `_build_grpo_training_step_config` refuses to compile without these, so any
    test that reaches the GRPO branch for some *other* reason has to set them.
    Collected here so that setup is stated once. The negative tests override the
    single value they are about and keep the rest.

    `raising=False` on RL `config` fields: those are read off the module-level
    object, and a test run without the RL service settings loaded may not have
    every attribute present. Platform fields always exist on `NemoHelixConfig`.
    """
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.sandboxed_gym_default", True, raising=False)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.platform_config.sandbox_cluster_capable", True)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.job_storage_pvc_claim", "nhx-job-storage", raising=False)


def _make_job_output(
    training: DPOTraining | GRPOTraining | None = None,
    integrations: IntegrationsSpec | None = None,
    *,
    environment: str | None = None,
    environment_image: GymEnvironmentImage | None = None,
) -> RlJobOutput:
    training = training or DPOTraining(type="dpo")
    return RlJobOutput(
        model="default/base-model",
        dataset="default/prefs",
        environment=environment,
        environment_image=environment_image,
        training=training,
        integrations=integrations,
        output=OutputResponse(name="my-dpo", type=OutputNameType.MODEL, fileset="my-dpo-fs"),
    )


# Job specs/steps/executors/containers are all TypedDicts (plain dicts at runtime), so
# these take Any rather than a specific TypedDict: the compiler returns them typed as
# HelixJobStepSpecParam, which is not assignable to dict[str, Any].
def _container(step: Any) -> dict[str, Any]:
    return step["executor"]["container"]


def _provider(step: Any) -> str:
    return step["executor"]["provider"]


def _steps(spec: Any) -> list[Any]:
    """spec["steps"] is typed as an Iterable, so index through a concrete list."""
    return list(spec["steps"])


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


# --------------------------------------------------------------------------- #
# _build_training_step_config: public DPOTraining → internal TrainingStepConfig
# --------------------------------------------------------------------------- #


def test_training_step_config_maps_exposed_knobs() -> None:
    t = DPOTraining(
        type="dpo",
        optimizer_type=OptimizerType.ADAM_WITH_FLAT_LR,
        adam_eps=3e-7,
        activation_checkpointing=True,
        keep_top_k=5,
        val_at_end=True,
        ref_policy_kl_penalty=0.2,
        max_grad_norm=2.0,
        parallelism=ParallelismParams(expert_parallel_size=4),
    )
    sc = _build_training_step_config(_make_job_output(t), trust_remote_code=True)

    # Optimizer knobs.
    assert sc.optimizer.optimizer_type is OptimizerType.ADAM_WITH_FLAT_LR
    assert sc.optimizer.eps == 3e-7
    # Memory / checkpoint / validation knobs.
    assert sc.parallelism.activation_checkpointing is True
    assert sc.parallelism.expert_parallel_size == 4
    assert sc.schedule.keep_top_k == 5
    assert sc.schedule.val_at_end is True
    # DPO hyperparameters + passthrough.
    assert sc.training.training_type is TrainingType.DPO
    assert sc.training.finetuning_type is FinetuningType.ALL_WEIGHTS
    assert sc.training.dpo is not None
    assert sc.training.dpo.ref_policy_kl_penalty == 0.2
    assert sc.training.dpo.max_grad_norm == 2.0
    assert sc.model.trust_remote_code is True


def test_the_reporting_budget_reaches_the_training_step_config() -> None:
    """From the public DPOTraining to the config the training container reads.

    Every link in the chain defaults, so a dropped one reports at 200 rather than
    failing -- which is exactly the kind of regression nothing else here notices.
    """
    from nhx.customization_common.training.reporting import ProgressReportingConfig

    t = DPOTraining(
        type="dpo", progress_reporting=ProgressReportingConfig(time_series_metrics=["*_loss", "*_accuracy"])
    )
    sc = _build_training_step_config(_make_job_output(t), trust_remote_code=False)

    assert sc.schedule.progress_reporting.time_series_metrics == ["*_loss", "*_accuracy"]


def test_the_reporting_budget_reaches_the_training_step_config_for_grpo(sandbox_capable: None) -> None:
    """The same chain from GRPOTraining, which is a separate branch of the compiler.

    Written because it was broken: ``_build_grpo_training_step_config`` built its
    ``ScheduleConfig`` without ``progress_reporting`` while the DPO branch passed it,
    so the field was accepted and validated on the public spec and then dropped. The
    only symptom was a GRPO run reporting under the backend defaults no matter what
    was asked for -- nothing raised, and the two knobs still reached the compiled
    config because ``ProgressReportingConfig()`` supplies them.

    So this asserts the *value*, not the presence of the key: presence is what
    test_grpo_config's equivalent checks, and presence is exactly what stayed true
    while the wiring was gone.
    """
    from nhx.customization_common.training.reporting import ProgressReportingConfig

    t = GRPOTraining(
        type="grpo",
        progress_reporting=ProgressReportingConfig(
            time_series_metrics=["train_reward"],
            min_report_interval_seconds=30.0,
        ),
    )
    # environment is required for GRPO -- validate_for_training rejects None -- so
    # compiling without it would exercise a spec the service cannot produce, even
    # though _build_training_step_config is reached directly here and would not care.
    sc = _build_training_step_config(_make_job_output(t, environment="default/env"), trust_remote_code=False)

    assert sc.schedule.progress_reporting.time_series_metrics == ["train_reward"]
    assert sc.schedule.progress_reporting.min_report_interval_seconds == 30.0


def test_the_reporting_budget_defaults_when_unstated() -> None:
    sc = _build_training_step_config(_make_job_output(), trust_remote_code=False)

    assert sc.schedule.progress_reporting.time_series_metrics is None


def test_training_step_config_maps_integrations() -> None:
    """job_spec.integrations must reach the step config; otherwise W&B/MLflow are
    silently disabled because the driver's builders read customizer_config.integrations."""
    integrations = IntegrationsSpec(
        wandb=WandbIntegration(
            project="proj", name="run", entity="team", tags=["t1"], notes="n", base_url="https://wandb.example"
        ),
        mlflow=MlflowIntegration(
            experiment_name="exp", name="mlrun", tags={"k": "v"}, description="d", tracking_uri="http://mlflow:5000"
        ),
    )
    sc = _build_training_step_config(_make_job_output(integrations=integrations), trust_remote_code=False)

    assert sc.integrations.wandb is not None
    assert sc.integrations.wandb.project == "proj"
    assert sc.integrations.wandb.name == "run"
    assert sc.integrations.wandb.entity == "team"
    assert sc.integrations.wandb.base_url == "https://wandb.example"

    assert sc.integrations.mlflow is not None
    assert sc.integrations.mlflow.experiment_name == "exp"
    # public MLflow `name` maps to the step config's `run_name`
    assert sc.integrations.mlflow.run_name == "mlrun"
    assert sc.integrations.mlflow.tracking_uri == "http://mlflow:5000"
    assert sc.integrations.mlflow.tags == {"k": "v"}


def test_training_step_config_no_integrations_is_empty() -> None:
    sc = _build_training_step_config(_make_job_output(), trust_remote_code=False)
    assert sc.integrations.wandb is None
    assert sc.integrations.mlflow is None


def test_training_step_config_defaults_match_prior_hardcodes() -> None:
    sc = _build_training_step_config(_make_job_output(), trust_remote_code=False)
    assert sc.optimizer.optimizer_type is None
    assert sc.optimizer.eps == 1e-5
    assert sc.parallelism.activation_checkpointing is False
    assert sc.schedule.keep_top_k == 1
    # val_at_end defaults True → final checkpoint carries val metrics for best-checkpoint selection.
    assert sc.schedule.val_at_end is True


# --------------------------------------------------------------------------- #
# _build_training_step: executor selection by topology
# --------------------------------------------------------------------------- #


def test_single_node_uses_gpu_executor() -> None:
    job = _make_job_output(DPOTraining(type="dpo", parallelism=ParallelismParams(num_nodes=1, num_gpus_per_node=1)))
    step = _build_training_step(job, [], trust_remote_code=False, profile=None)
    assert step["name"] == "dpo-training"
    assert _provider(step) == "gpu"
    assert _container(step)["command"] == ["-m", "nhx.rl.tasks.training"]
    resources = step["executor"]["resources"]
    actual = resources.shm_size if hasattr(resources, "shm_size") else resources["shm_size"]
    assert actual == "64Gi"


def test_multi_node_gpu_shm_is_flat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.multinode_shared_storage_path", "/shared", raising=False)
    job = _make_job_output(DPOTraining(type="dpo", parallelism=ParallelismParams(num_nodes=2, num_gpus_per_node=2)))
    step = _build_training_step(job, [], trust_remote_code=False, profile=None)
    resources = step["executor"]["resources"]
    actual = resources.shm_size if hasattr(resources, "shm_size") else resources["shm_size"]
    assert actual == "64Gi"


def test_grpo_lora_uses_adapter_shm(sandbox_capable: None) -> None:
    job = RlJobOutput(
        model="default/base-model",
        dataset="default/prefs",
        environment="default/env",
        training=GRPOTraining(
            type="grpo",
            finetuning_type="lora",
            parallelism=ParallelismParams(num_nodes=1, num_gpus_per_node=1),
        ),
        output=OutputResponse(name="my-lora", type=OutputNameType.ADAPTER, fileset="my-lora-fs"),
    )
    step = _build_training_step(job, [], trust_remote_code=False, profile=None)
    resources = step["executor"]["resources"]
    actual = resources.shm_size if hasattr(resources, "shm_size") else resources["shm_size"]
    assert actual == "8Gi"


def test_grpo_lora_merged_uses_adapter_shm(sandbox_capable: None) -> None:
    job = RlJobOutput(
        model="default/base-model",
        dataset="default/prefs",
        environment="default/env",
        training=GRPOTraining(
            type="grpo",
            finetuning_type="lora_merged",
            parallelism=ParallelismParams(num_nodes=1, num_gpus_per_node=1),
        ),
        output=OutputResponse(name="my-merged", type=OutputNameType.MODEL, fileset="my-merged-fs"),
    )
    step = _build_training_step(job, [], trust_remote_code=False, profile=None)
    resources = step["executor"]["resources"]
    actual = resources.shm_size if hasattr(resources, "shm_size") else resources["shm_size"]
    assert actual == "8Gi"


def test_multi_node_requires_shared_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.multinode_shared_storage_path", None, raising=False)
    job = _make_job_output(DPOTraining(type="dpo", parallelism=ParallelismParams(num_nodes=2, num_gpus_per_node=2)))
    with pytest.raises(HelixJobCompilationError, match="shared filesystem"):
        _build_training_step(job, [], trust_remote_code=False, profile=None)


def test_multi_node_uses_distributed_executor_with_shared_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.multinode_shared_storage_path", "/shared", raising=False)
    job = _make_job_output(DPOTraining(type="dpo", parallelism=ParallelismParams(num_nodes=2, num_gpus_per_node=2)))
    step = _build_training_step(job, [], trust_remote_code=False, profile=None)
    assert _provider(step) == "gpu_distributed"

    # BASE_LOG_DIR is injected so Ray can coordinate the cross-node barrier.
    def _env_value(env: Any) -> Any:
        return env["value"] if isinstance(env, dict) else getattr(env, "value", None)

    assert any(_env_value(env) == "/shared" for env in step["environment"])


@pytest.mark.parametrize("num_nodes", [1, 2])
def test_the_training_step_can_pause_within_the_configured_deadline(
    num_nodes: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pause is rejected for a step without a deadline, so training declares one, on one node or several."""
    from nhx.rl.config import config

    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.multinode_shared_storage_path", "/shared", raising=False)
    job = _make_job_output(
        DPOTraining(type="dpo", parallelism=ParallelismParams(num_nodes=num_nodes, num_gpus_per_node=1))
    )
    step = _build_training_step(job, [], trust_remote_code=False, profile=None)

    assert step.lifecycle is not None
    assert step.lifecycle.pause_deadline_seconds == config.training_pause_deadline_seconds > 0


def test_explicit_profile_overrides_default() -> None:
    job = _make_job_output()
    step = _build_training_step(job, [], trust_remote_code=False, profile="custom-gpu")
    assert step["executor"]["profile"] == "custom-gpu"


def test_grpo_training_step_admits_sandboxes_only_on_vllm_and_broker(sandbox_capable: None) -> None:
    job = _make_job_output(GRPOTraining(type="grpo"), environment="default/env")
    step = _build_training_step(job, [], trust_remote_code=False, profile=None)

    assert step.network is not None
    (rule,) = step.network.ingress
    assert rule.job_id_label == JOB_ID_METADATA_KEY
    assert rule.tcp_ports == [51234]
    assert [(span.low, span.high) for span in rule.tcp_port_ranges] == [(3000, 4998)]
    env = {e.name: e.value for e in step.environment or []}
    assert env[NHX_VLLM_PORT_ENVVAR] == "8000"
    assert env[NHX_BROKER_PORT_ENVVAR] == "51234"


def test_dpo_training_step_declares_no_network() -> None:
    step = _build_training_step(_make_job_output(), [], trust_remote_code=False, profile=None)
    assert step.network is None


# --------------------------------------------------------------------------- #
# platform_job_config_compiler: full 4-step spec
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_compiler_emits_four_steps(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    spec = await platform_job_config_compiler("default", _make_job_output(), platform_clients)

    steps = _steps(spec)
    names = [s["name"] for s in steps]
    assert names == ["model-and-dataset-download", "dpo-training", "model-upload", "model-entity-creation"]
    assert steps[2]["lifecycle"] == model_upload_lifecycle()

    # CPU task steps share the lighter customizer-tasks image; the GPU step uses the training image.
    assert "nhx-customizer-tasks" in _container(steps[0])["image"]
    assert "nhx-rl-training" in _container(steps[1])["image"]
    assert "nhx-customizer-tasks" in _container(steps[2])["image"]
    assert _container(steps[0])["command"] == [
        "-m",
        "nhx.customization_common.tasks.file_io",
        "--service-source",
        "rl",
        "--service-name",
        "rl",
    ]
    assert _container(steps[3])["command"] == [
        "-m",
        "nhx.customization_common.tasks.model_entity",
        "--service-name",
        "rl",
    ]

    upload_meta = steps[2]["config"]["upload"][0]["metadata"]
    assert upload_meta is None


@pytest.mark.asyncio
async def test_dpo_text_moe_compiles_with_the_default_expert_parallel(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
) -> None:
    from nemo_helix_plugin.models.types import ModelSpec

    entity = _make_model_entity()
    entity.spec = ModelSpec.model_construct(num_experts=8, has_vision_tower=False)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.fetch_model_entity", AsyncMock(return_value=entity))
    job = _make_job_output(DPOTraining(type="dpo", parallelism=ParallelismParams(num_gpus_per_node=4)))

    spec = await platform_job_config_compiler("default", job, platform_clients)

    assert _steps(spec)[1]["name"] == "dpo-training"


@pytest.mark.asyncio
async def test_grpo_text_moe_keeps_the_default_expert_parallel(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    sandbox_capable: None,
) -> None:
    from nemo_helix_plugin.models.types import ModelSpec

    entity = _make_model_entity()
    entity.spec = ModelSpec.model_construct(num_experts=8, has_vision_tower=False)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.fetch_model_entity", AsyncMock(return_value=entity))
    job = _make_job_output(
        GRPOTraining(type="grpo", parallelism=ParallelismParams(num_gpus_per_node=4)),
        environment="default/env",
    )

    spec = await platform_job_config_compiler("default", job, platform_clients)

    assert _steps(spec)[1]["name"] == "grpo-training"


@pytest.mark.asyncio
async def test_compiler_rejects_model_without_fileset(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity(fileset=None)),
    )
    with pytest.raises(HelixJobCompilationError, match="has no fileset"):
        await platform_job_config_compiler("default", _make_job_output(), platform_clients)


IMAGE_ENV = GymEnvironmentImage(
    image="registry.example.com/envs/math@sha256:" + "a" * 64,
    config_paths=["resources_servers/math/configs/math.yaml"],
)


@pytest.mark.parametrize(
    ("environment", "environment_image", "downloads_environment"),
    [("default/my-env", None, True), (None, IMAGE_ENV, False)],
    ids=["fileset", "image"],
)
def test_grpo_download_includes_environment(
    environment: str | None, environment_image: GymEnvironmentImage | None, downloads_environment: bool
) -> None:
    job = _make_job_output(GRPOTraining(type="grpo"), environment=environment, environment_image=environment_image)
    cfg = _build_download_config(job, _make_model_entity(), workspace="default")
    dests = [item.dest for item in cfg.download]
    assert ("/var/run/scratch/job/environment" in dests) is downloads_environment
    assert len(cfg.download) == (3 if downloads_environment else 2)


def test_grpo_training_step_copies_recorded_vision_traits(sandbox_capable: None) -> None:
    from nemo_helix_plugin.models.types import ModelSpec
    from nhx.customization_common.schemas.checkpoint import traits_from_model_spec

    spec = ModelSpec.model_construct(
        has_vision_tower=True,
        has_audio_tower=True,
        num_experts=16,
        num_nextn_predict_layers=1,
        checkpoint_model_name="NemotronH_Omni",
        head_type="causal_lm",
    )
    sc = _build_training_step_config(
        _make_job_output(GRPOTraining(type="grpo"), environment="default/env"),
        trust_remote_code=False,
        traits=traits_from_model_spec(spec),
    )

    assert sc.model.has_vision_tower is True
    assert sc.model.has_audio_tower is True
    assert sc.model.num_experts == 16
    assert sc.model.num_nextn_predict_layers == 1
    assert sc.model.checkpoint_model_name == "NemotronH_Omni"

    # NeMo-RL rejects context parallelism for a VLM policy at startup; fail at submit instead.
    cp2 = GRPOTraining(type="grpo", parallelism=ParallelismParams(num_gpus_per_node=2, context_parallel_size=2))
    with pytest.raises(HelixJobCompilationError, match=r"context_parallel_size \(2\) > 1 is not supported"):
        _build_training_step_config(
            _make_job_output(cp2, environment="default/env"),
            trust_remote_code=False,
            traits=traits_from_model_spec(spec),
        )


@pytest.mark.parametrize(
    ("tool_call_config", "expected"),
    [
        ({"tool_call_parser": "hermes"}, "hermes"),
        ({"tool_call_parser": "my_parser", "tool_call_plugin": "default/my-plugin"}, None),
        ({"auto_tool_choice": True}, None),
        (None, None),
    ],
    ids=["declared-parser", "plugin-parser", "no-parser", "no-tool-config"],
)
@pytest.mark.asyncio
async def test_grpo_rollouts_use_the_model_tool_parser(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    sandbox_capable: None,
    tool_call_config: dict[str, Any] | None,
    expected: str | None,
) -> None:
    """Rollouts use the parser the model declares for serving, except one a plugin registers."""
    from nemo_helix_plugin.models.types import ModelSpec, ToolCallConfig

    entity = _make_model_entity()
    entity.spec = ModelSpec.model_construct(
        tool_call_config=ToolCallConfig(**tool_call_config) if tool_call_config is not None else None
    )
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.fetch_model_entity", AsyncMock(return_value=entity))
    job = _make_job_output(GRPOTraining(type="grpo"), environment="default/env")

    spec = await platform_job_config_compiler("default", job, platform_clients)

    training = _steps(spec)[1]
    assert training["name"] == "grpo-training"
    assert training["config"]["model"]["tool_call_parser"] == expected


def test_grpo_training_step_config_sandboxed(sandbox_capable: None) -> None:
    sc = _build_training_step_config(
        _make_job_output(GRPOTraining(type="grpo"), environment="default/env"),
        trust_remote_code=False,
    )
    assert sc.training.training_type is TrainingType.GRPO
    assert sc.gym is not None
    assert sc.gym.sandboxed is True
    assert sc.gym.sandbox_environment_path == "/job/environment"
    # FileSet environments run on the platform's own Gym host image.
    assert sc.gym.gym_runtime_image is not None
    assert "/nhx-gym-host-rl:" in sc.gym.gym_runtime_image
    assert sc.gym.config_paths is None
    assert sc.training.grpo is not None
    assert sc.training.grpo.num_generations_per_prompt == 8
    assert sc.training.finetuning_type is FinetuningType.ALL_WEIGHTS
    assert sc.training.lora is None


BUILT_ENV = IMAGE_ENV.model_copy(update={"container_image": "default/math-env-1"})
UNRESOLVED_ENV = GymEnvironmentImage(container_image="math-env-1", config_paths=IMAGE_ENV.config_paths)


@pytest.mark.parametrize(
    ("environment_image", "approved", "sandboxed", "error"),
    [
        (IMAGE_ENV, [IMAGE_ENV.image], True, None),
        (IMAGE_ENV, ["registry.example.com/envs/other@sha256:" + "b" * 64], True, "not approved"),
        (IMAGE_ENV, [IMAGE_ENV.image], False, "runs in the Gym sandbox"),
        # Submit pinned it from the builder's record: no operator entry needed.
        (BUILT_ENV, [], True, None),
        (UNRESOLVED_ENV, [], True, "not resolved"),
    ],
    ids=["approved", "unapproved", "unsandboxed", "builder", "builder-unresolved"],
)
def test_grpo_environment_image_training_step_config(
    sandbox_capable: None,
    monkeypatch: pytest.MonkeyPatch,
    environment_image: GymEnvironmentImage,
    approved: list[str],
    sandboxed: bool,
    error: str | None,
) -> None:
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.gym_environment_images", approved, raising=False)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.sandboxed_gym_default", sandboxed, raising=False)
    job = _make_job_output(GRPOTraining(type="grpo"), environment_image=environment_image)
    if error is not None:
        with pytest.raises(HelixJobCompilationError, match=error):
            _build_training_step_config(job, trust_remote_code=False)
        return
    sc = _build_training_step_config(job, trust_remote_code=False)
    assert sc.gym is not None
    assert sc.gym.gym_runtime_image == IMAGE_ENV.image
    assert sc.gym.config_paths == IMAGE_ENV.config_paths
    assert sc.gym.environment_path is None
    assert sc.gym.sandbox_environment_path is None


def test_gym_environment_images_must_be_pinned() -> None:
    from nhx.rl.config import RlConfig

    assert RlConfig(gym_environment_images=[IMAGE_ENV.image]).gym_environment_images == [IMAGE_ENV.image]
    with pytest.raises(ValueError, match="pinned by digest"):
        RlConfig(gym_environment_images=["registry.example.com/envs/math:latest"])


def test_grpo_lora_training_step_config(sandbox_capable: None) -> None:
    from nhx.rl.schemas import LoRAParams

    job = RlJobOutput(
        model="default/base-model",
        dataset="default/prefs",
        environment="default/env",
        training=GRPOTraining(
            type="grpo",
            finetuning_type="lora",
            lora=LoRAParams(rank=32, alpha=64, use_triton=True),
            parallelism=ParallelismParams(num_nodes=1, num_gpus_per_node=1),
        ),
        output=OutputResponse(name="my-lora", type=OutputNameType.ADAPTER, fileset="my-lora-fs"),
    )
    sc = _build_training_step_config(job, trust_remote_code=False)
    assert sc.training.finetuning_type is FinetuningType.LORA
    assert sc.training.lora is not None
    assert sc.training.lora.rank == 32
    assert sc.training.lora.alpha == 64


def test_grpo_lora_model_entity_peft(sandbox_capable: None) -> None:
    from nhx.rl.app.jobs.compiler import _build_model_entity_config
    from nhx.rl.schemas import LoRAParams

    job = RlJobOutput(
        model="default/base-model",
        dataset="default/prefs",
        environment="default/env",
        training=GRPOTraining(type="grpo", finetuning_type="lora", lora=LoRAParams(rank=8, alpha=16)),
        output=OutputResponse(name="my-lora", type=OutputNameType.ADAPTER, fileset="my-lora-fs"),
    )
    cfg = _build_model_entity_config("default", job, trust_remote_code=False)
    assert cfg.peft is not None
    assert cfg.peft.rank == 8
    assert cfg.peft.alpha == 16
    assert cfg.peft.type is FinetuningType.LORA


def test_grpo_lora_merged_model_entity_is_a_full_model(sandbox_capable: None) -> None:
    from nhx.rl.app.jobs.compiler import _build_model_entity_config
    from nhx.rl.schemas import LoRAParams

    job = RlJobOutput(
        model="default/base-model",
        dataset="default/prefs",
        environment="default/env",
        training=GRPOTraining(type="grpo", finetuning_type="lora_merged", lora=LoRAParams(rank=8, alpha=16)),
        output=OutputResponse(name="my-merged", type=OutputNameType.MODEL, fileset="my-merged-fs"),
    )
    cfg = _build_model_entity_config("default", job, trust_remote_code=False)
    assert cfg.peft is not None
    assert cfg.peft.type is FinetuningType.LORA_MERGED
    assert job.trains_lora_adapter is False


def test_grpo_compile_succeeds_when_platform_sandbox_capable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.sandboxed_gym_default", True, raising=False)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.platform_config.sandbox_cluster_capable", True)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.job_storage_pvc_claim", "nhx-job-storage", raising=False)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.platform_config.sandbox_server_protocol", "http")

    sc = _build_training_step_config(
        _make_job_output(GRPOTraining(type="grpo"), environment="default/env"),
        trust_remote_code=False,
    )
    assert sc.gym is not None
    assert sc.gym.sandboxed is True
    assert sc.gym.sandbox_server_protocol == "http"


def test_grpo_compile_fails_closed_without_sandbox_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.sandboxed_gym_default", True, raising=False)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.platform_config.sandbox_cluster_capable", False)
    with pytest.raises(HelixJobCompilationError, match="sandbox_cluster_capable"):
        _build_training_step_config(
            _make_job_output(GRPOTraining(type="grpo"), environment="default/env"),
            trust_remote_code=False,
        )


def test_dpo_compiles_without_sandbox_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sandbox capability gates GRPO only; DPO must compile on a cluster without OpenSandbox.

    DPO runs no Gym environment, so the fail-closed check above must not reach it. If the
    gate ever moves somewhere shared, every DPO job on a sandbox-less cluster stops
    compiling -- and DPO is the path that has no need of a sandbox at all.
    """
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.sandboxed_gym_default", True, raising=False)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.platform_config.sandbox_cluster_capable", False)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.job_storage_pvc_claim", None, raising=False)

    sc = _build_training_step_config(_make_job_output(), trust_remote_code=False)

    assert sc.training.training_type is TrainingType.DPO
    assert sc.gym is None


def test_grpo_training_step_injects_egress_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.platform_config.sandbox_cluster_capable", True)
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.config.job_storage_pvc_claim", "nhx-job-storage", raising=False)
    job = _make_job_output(GRPOTraining(type="grpo"), environment="default/env")
    step = _build_training_step(job, [], trust_remote_code=False, profile=None)
    assert step["name"] == "grpo-training"
    env_names = {env["name"] for env in step["environment"]}
    assert "NHX_VLLM_SERVICE_HOST" in env_names
    assert "NHX_BROKER_SERVICE_PORT" in env_names


# --------------------------------------------------------------------------- #
# deployment_config: auto-deploy after training
# --------------------------------------------------------------------------- #


def test_model_entity_config_omits_deployment_config_by_default() -> None:
    config = _build_model_entity_config("default", _make_job_output(), trust_remote_code=False)

    assert config.deployment_config is None


def test_model_entity_config_forwards_inline_deployment_config() -> None:
    job = _make_job_output().model_copy(
        update={"deployment_config": DeploymentParams(gpu=2, image_name="img", lora_enabled=True)}
    )
    config = _build_model_entity_config("default", job, trust_remote_code=False)

    assert isinstance(config.deployment_config, DeploymentParams)
    assert config.deployment_config.gpu == 2
    assert config.deployment_config.image_name == "img"
    assert config.deployment_config.lora_enabled is True


def test_model_entity_config_forwards_deployment_config_string_ref() -> None:
    job = _make_job_output().model_copy(update={"deployment_config": "shared/existing-cfg"})
    config = _build_model_entity_config("default", job, trust_remote_code=False)

    assert config.deployment_config == "shared/existing-cfg"


def _make_deployment_config(
    *,
    lora_enabled: bool = True,
    model_entity_id: str | None = "default/my-dpo",
    model_name: str | None = "my-dpo",
    model_namespace: str | None = "default",
) -> Any:
    return SimpleNamespace(
        workspace="default",
        name="existing-cfg",
        model_entity_id=model_entity_id,
        model_spec=SimpleNamespace(
            lora_enabled=lora_enabled,
            model_name=model_name,
            model_namespace=model_namespace,
        ),
    )


def _grpo_lora_job() -> RlJobOutput:
    return RlJobOutput(
        model="default/base-model",
        dataset="default/prefs",
        environment="default/my-env",
        training=GRPOTraining(type="grpo", finetuning_type=FinetuningType.LORA.value),
        output=OutputResponse(name="my-lora", type=OutputNameType.ADAPTER, fileset="my-lora-fs"),
    )


def _not_found() -> NotFoundError:
    return NotFoundError(httpx.Response(status_code=404, request=httpx.Request("GET", "http://test")))


@pytest.fixture
def authorized(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Install an auth client that grants everything, as a live request would."""
    auth_client = AsyncMock()
    auth_client.has_permissions = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.auth_client_context",
        SimpleNamespace(get=lambda: auth_client),
    )
    return auth_client


@pytest.mark.asyncio
async def test_inline_deployment_config_compiles_without_an_auth_context(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
) -> None:
    """Only tool_call_plugin is permission-gated; plain params must not demand auth."""
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.auth_client_context", SimpleNamespace(get=lambda: None))
    job = _make_job_output().model_copy(update={"deployment_config": DeploymentParams(gpu=2)})

    spec = await platform_job_config_compiler("default", job, platform_clients)

    assert _steps(spec)[3]["config"]["deployment_config"]["gpu"] == 2


@pytest.mark.asyncio
async def test_string_deployment_config_compiles_without_an_auth_context(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.auth_client_context", SimpleNamespace(get=lambda: None))
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(data=lambda: _make_deployment_config())
    )
    platform_clients.models.get_model = AsyncMock(
        return_value=SimpleNamespace(data=lambda: SimpleNamespace(workspace="default", name="my-dpo"))
    )
    job = _make_job_output().model_copy(update={"deployment_config": "shared/some-cfg"})

    spec = await platform_job_config_compiler("default", job, platform_clients)

    assert _steps(spec)[3]["config"]["deployment_config"] == "shared/some-cfg"


@pytest.mark.asyncio
async def test_tool_call_plugin_without_an_auth_context_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    monkeypatch.setattr("nhx.rl.app.jobs.compiler.auth_client_context", SimpleNamespace(get=lambda: None))
    job = _make_job_output().model_copy(
        update={
            "deployment_config": DeploymentParams(tool_call_config=ToolCallParams(tool_call_plugin="default/my-plugin"))
        }
    )

    with pytest.raises(HelixJobCompilationError, match="No auth context available"):
        await platform_job_config_compiler("default", job, platform_clients)


@pytest.mark.asyncio
async def test_inline_tool_call_plugin_requires_permission(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    authorized.has_permissions = AsyncMock(return_value=False)
    job = _make_job_output().model_copy(
        update={
            "deployment_config": DeploymentParams(tool_call_config=ToolCallParams(tool_call_plugin="default/my-plugin"))
        }
    )

    with pytest.raises(HelixJobCompilationError, match="models.tool-call-plugin.set"):
        await platform_job_config_compiler("default", job, platform_clients)


@pytest.mark.asyncio
async def test_lora_job_rejects_string_ref_without_lora_enabled(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(data=lambda: _make_deployment_config(lora_enabled=False))
    )
    job = _grpo_lora_job().model_copy(update={"deployment_config": "shared/base-cfg"})

    with pytest.raises(HelixJobCompilationError, match="lora_enabled=false"):
        await platform_job_config_compiler("default", job, platform_clients)


@pytest.mark.asyncio
async def test_lora_job_accepts_string_ref_with_lora_enabled(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
    sandbox_capable: None,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _make_deployment_config(
                lora_enabled=True,
                model_entity_id="default/base-model",
                model_name="base-model",
            )
        )
    )
    job = _grpo_lora_job().model_copy(update={"deployment_config": "shared/base-cfg"})

    spec = await platform_job_config_compiler("default", job, platform_clients)

    assert _steps(spec)[3]["config"]["deployment_config"] == "shared/base-cfg"


@pytest.mark.asyncio
async def test_full_weight_job_accepts_a_config_pointing_at_the_unborn_output_model(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    """A config created before the run, naming forward at the model it will produce."""
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(data=lambda: _make_deployment_config())
    )
    platform_clients.models.get_model = AsyncMock(side_effect=_not_found())
    job = _make_job_output().model_copy(update={"deployment_config": "shared/some-cfg"})

    spec = await platform_job_config_compiler("default", job, platform_clients)

    assert _steps(spec)[3]["config"]["deployment_config"] == "shared/some-cfg"
    # The entity's existence is never consulted -- only the config's target.
    platform_clients.models.get_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_weight_job_accepts_an_unbound_config_for_a_new_model_entity(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    """A config naming no model is a template, so the output entity need not exist."""
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _make_deployment_config(model_entity_id=None, model_name=None, model_namespace=None)
        )
    )
    platform_clients.models.get_model = AsyncMock(side_effect=_not_found())
    job = _make_job_output().model_copy(update={"deployment_config": "shared/template-cfg"})

    spec = await platform_job_config_compiler("default", job, platform_clients)

    assert _steps(spec)[3]["config"]["deployment_config"] == "shared/template-cfg"
    platform_clients.models.get_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_lora_job_accepts_an_unbound_config(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
    sandbox_capable: None,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _make_deployment_config(
                lora_enabled=True, model_entity_id=None, model_name=None, model_namespace=None
            )
        )
    )
    job = _grpo_lora_job().model_copy(update={"deployment_config": "shared/template-cfg"})

    spec = await platform_job_config_compiler("default", job, platform_clients)

    assert _steps(spec)[3]["config"]["deployment_config"] == "shared/template-cfg"


@pytest.mark.asyncio
async def test_lora_job_rejects_an_unbound_config_without_lora_enabled(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    """Unbound-ness excuses the model link, not a deployment that cannot load adapters."""
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _make_deployment_config(
                lora_enabled=False, model_entity_id=None, model_name=None, model_namespace=None
            )
        )
    )
    job = _grpo_lora_job().model_copy(update={"deployment_config": "shared/template-cfg"})

    with pytest.raises(HelixJobCompilationError, match="lora_enabled=false"):
        await platform_job_config_compiler("default", job, platform_clients)


@pytest.mark.asyncio
async def test_full_weight_job_rejects_a_config_naming_another_model_for_a_new_entity(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    """Pointing forward is fine; pointing at an unrelated model is not."""
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _make_deployment_config(
                model_entity_id="default/other", model_name="other", model_namespace="default"
            )
        )
    )
    platform_clients.models.get_model = AsyncMock(side_effect=_not_found())
    job = _make_job_output().model_copy(update={"deployment_config": "shared/some-cfg"})

    with pytest.raises(HelixJobCompilationError, match="targets a different model entity"):
        await platform_job_config_compiler("default", job, platform_clients)


@pytest.mark.asyncio
async def test_full_weight_retrain_rejects_a_config_for_a_different_model(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _make_deployment_config(
                model_entity_id="default/other", model_name="other", model_namespace="default"
            )
        )
    )
    platform_clients.models.get_model = AsyncMock(
        return_value=SimpleNamespace(data=lambda: SimpleNamespace(workspace="default", name="my-dpo"))
    )
    job = _make_job_output().model_copy(update={"deployment_config": "shared/some-cfg"})

    with pytest.raises(HelixJobCompilationError, match="targets a different model entity"):
        await platform_job_config_compiler("default", job, platform_clients)


@pytest.mark.asyncio
async def test_full_weight_retrain_accepts_a_config_targeting_the_output_model(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(data=lambda: _make_deployment_config())
    )
    platform_clients.models.get_model = AsyncMock(
        return_value=SimpleNamespace(data=lambda: SimpleNamespace(workspace="default", name="my-dpo"))
    )
    job = _make_job_output().model_copy(update={"deployment_config": "shared/some-cfg"})

    spec = await platform_job_config_compiler("default", job, platform_clients)

    assert _steps(spec)[3]["config"]["deployment_config"] == "shared/some-cfg"


@pytest.mark.asyncio
async def test_inline_deployment_config_reaches_the_model_entity_step(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    job = _make_job_output().model_copy(update={"deployment_config": DeploymentParams(gpu=4)})

    spec = await platform_job_config_compiler("default", job, platform_clients)

    assert _steps(spec)[3]["config"]["deployment_config"]["gpu"] == 4


@pytest.mark.asyncio
async def test_lora_job_rejects_a_config_for_a_different_base_model(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    """The adapter is served from its base model's deployment, so the config must target it."""
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    platform_clients.models.get_deployment_config = AsyncMock(
        return_value=SimpleNamespace(
            data=lambda: _make_deployment_config(
                lora_enabled=True, model_entity_id="default/unrelated", model_name="unrelated"
            )
        )
    )
    job = _grpo_lora_job().model_copy(update={"deployment_config": "shared/other-cfg"})

    with pytest.raises(HelixJobCompilationError, match="different model entity than the base model"):
        await platform_job_config_compiler("default", job, platform_clients)


@pytest.mark.asyncio
async def test_inline_lora_enabled_false_is_rejected_at_compile(
    monkeypatch: pytest.MonkeyPatch,
    platform_clients: AsyncCustomizationHelixClients,
    authorized: AsyncMock,
) -> None:
    """RlJobInput rejects this at submit; the compiler takes RlJobOutput, so re-assert it."""
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    job = _grpo_lora_job().model_copy(update={"deployment_config": DeploymentParams(lora_enabled=False)})

    with pytest.raises(HelixJobCompilationError, match="lora_enabled must be true"):
        await platform_job_config_compiler("default", job, platform_clients)


@pytest.mark.asyncio
async def test_grpo_lora_rejects_an_output_name_owned_by_a_different_base_model(
    platform_clients: AsyncCustomizationHelixClients,
    sandbox_capable: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adapter names are workspace-unique, so this can never succeed -- fail before training."""
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )
    adapter = MagicMock()
    adapter.model = "default/some-other-model"
    response = MagicMock()
    response.data.return_value = adapter
    lookup = _adapter_lookup(platform_clients)
    lookup.side_effect = None
    lookup.return_value = response

    with pytest.raises(HelixJobCompilationError, match="default/some-other-model"):
        await platform_job_config_compiler("default", _grpo_lora_job(), platform_clients)
    lookup.assert_awaited_once_with(name="my-lora", workspace="default")


@pytest.mark.asyncio
async def test_dpo_does_not_look_up_an_adapter(
    platform_clients: AsyncCustomizationHelixClients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only GRPO LoRA writes an adapter, so no other job is checked against existing adapters."""
    monkeypatch.setattr(
        "nhx.rl.app.jobs.compiler.fetch_model_entity",
        AsyncMock(return_value=_make_model_entity()),
    )

    await platform_job_config_compiler("default", _make_job_output(), platform_clients)

    _adapter_lookup(platform_clients).assert_not_awaited()


def test_grpo_rejects_a_processor_argument_the_processor_does_not_read(sandbox_capable: None) -> None:
    from nemo_helix_plugin.models.types import ModelSpec
    from nhx.customization_common.schemas.checkpoint import traits_from_model_spec

    spec = ModelSpec.model_construct(
        has_vision_tower=True,
        vision_processor_keys=["patch_size", "min_num_patches", "max_num_patches"],
        head_type="causal_lm",
    )
    job = _make_job_output(
        GRPOTraining(type="grpo", processor_arguments={"size": {"longest_edge": 1}}), environment="default/env"
    )

    with pytest.raises(HelixJobCompilationError, match="not read by this model's processor"):
        _build_training_step_config(job, trust_remote_code=False, traits=traits_from_model_spec(spec))
