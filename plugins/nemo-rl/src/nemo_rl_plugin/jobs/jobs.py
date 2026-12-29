# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeMo-RL remote-submit DPO training job (NemoJob).

Submit-only — executes as a 4-step ``HelixJobSpec`` (download → DPO train →
upload → model-entity) on the platform's Kubernetes GPU cluster, where the
training step provisions a Ray cluster.

The shared scaffold lives in
:class:`nhx.customization_common.contributor.jobs.BaseSubmitJob`. ``to_spec`` is
overridden to give the transform a builder client, which resolves a GRPO
``environment_image.container_image``. ``compile`` stays here: it gates on the
Kubernetes runtime (no local Docker fallback) and resolves the execution profile.
"""

from __future__ import annotations

from typing import ClassVar, Literal

from nemo_builder_plugin.client import AsyncBuilderClient
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.jobs.api_factory import BaseJobsListFilter, HelixJobSpec
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_rl_plugin.schema import RlJobInput
from nemo_rl_plugin.transform import transform_input_to_output
from nhx.customization_common.contributor.jobs import BaseSubmitJob, require_distributed_runtime
from nhx.customization_common.dry_run import DatasetRows
from nhx.customization_common.schemas.checkpoint import CheckpointTraits, traits_from_model_spec
from nhx.customization_common.service.platform_client import (
    async_customization_platform_clients_from_platform,
    fetch_model_entity,
)
from nhx.rl.compile import platform_job_config_compiler
from nhx.rl.entities.values import TrainingType
from nhx.rl.schemas import RlJobOutput
from nhx.rl.tasks.training.datasets.preparation import select_dataset_files
from nhx.rl.tasks.training.datasets.validation import DatasetValidator
from pydantic import BaseModel


class RlJobsListFilter(BaseJobsListFilter):
    """RL jobs only. ``backend`` is the literal stored on the job spec."""

    backend: Literal["rl"] = "rl"


class RlJob(BaseSubmitJob[RlJobInput, RlJobOutput]):
    """NeMo-RL DPO and GRPO training job under the customization router (Jobs-service-only)."""

    name: ClassVar[str] = "rl.jobs"
    description: ClassVar[str] = "NeMo-RL DPO and GRPO training jobs on the platform Kubernetes GPU cluster (Ray)."
    job_collection_path: ClassVar[str | None] = "/rl/jobs"
    input_spec_schema: ClassVar[type[RlJobInput] | None] = RlJobInput
    spec_schema: ClassVar[type[RlJobOutput] | None] = RlJobOutput
    jobs_list_filter: ClassVar[type[RlJobsListFilter]] = RlJobsListFilter
    runtime_label: ClassVar[str] = "NeMo-RL"

    @classmethod
    def _job_input_schema(cls) -> type[RlJobInput]:
        return RlJobInput

    @classmethod
    async def _dry_run_traits(
        cls, spec: RlJobOutput, workspace: str, async_client: AsyncNemoClient
    ) -> CheckpointTraits:
        platform = async_customization_platform_clients_from_platform(async_client)
        return traits_from_model_spec((await fetch_model_entity(spec.model, workspace, platform)).spec)

    @classmethod
    def _dry_run_datasets(cls, spec: RlJobOutput, workspace: str, traits: CheckpointTraits) -> list[DatasetRows]:
        del workspace
        # As in DPO training; GRPO training does not reject image rows.
        validator = DatasetValidator(
            training_type=TrainingType(spec.training.type),
            reject_multimodal=traits.has_vision_tower,
        )
        return [
            DatasetRows(
                name="training dataset",
                fileset=spec.dataset,
                select_files=lambda paths: [file for split in select_dataset_files(paths) for file in split],
                validate_lines=validator.validate_lines,
            )
        ]

    @classmethod
    async def to_spec(
        cls,
        input_spec: BaseModel,
        workspace: str,
        entity_client: object,
        async_sdk: AsyncNemoClient,
        is_local: bool,
    ) -> RlJobOutput:
        """As the shared scaffold, plus a builder client to resolve an environment_image.container_image."""
        del entity_client, is_local
        job_input = (
            input_spec if isinstance(input_spec, RlJobInput) else RlJobInput.model_validate(input_spec.model_dump())
        )
        platform = async_customization_platform_clients_from_platform(async_sdk)
        return await transform_input_to_output(
            job_input, workspace, platform, builder=AsyncBuilderClient.from_client(async_sdk)
        )

    @classmethod
    async def compile(
        cls,
        workspace: str,
        spec: BaseModel,
        entity_client: object,
        job_name: str | None,
        async_sdk: AsyncNemoClient,
        profile: str | None = None,
        options: dict | None = None,
    ) -> HelixJobSpec:
        """Compile a validated :class:`RlJobOutput` into a 4-step Ray DPO job.

        Gates on ``platform.runtime: kubernetes`` — NeMo-RL provisions a Ray
        cluster and has no local Docker fallback. An explicit
        ``training.execution_profile`` (or the ``profile`` arg) wins; when both
        are unset the compiler picks the topology-appropriate default
        (single-node ``gpu`` vs multi-node ``gpu_distributed``).
        """
        del entity_client, options
        platform = async_customization_platform_clients_from_platform(async_sdk)
        require_distributed_runtime(cls.runtime_label)
        canonical = spec if isinstance(spec, RlJobOutput) else RlJobOutput.model_validate(spec.model_dump())
        try:
            canonical.validate_for_training()
        except ValueError as e:
            raise HelixJobCompilationError(str(e)) from e

        # Leave ``None`` when unset so the compiler can default per topology.
        execution_profile = canonical.training.execution_profile or profile

        return await platform_job_config_compiler(
            workspace=workspace,
            spec=canonical,
            platform=platform,
            job_name=job_name,
            profile=execution_profile,
        )
