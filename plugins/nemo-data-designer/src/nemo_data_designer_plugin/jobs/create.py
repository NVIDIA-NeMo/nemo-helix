# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Data Designer create job."""

from __future__ import annotations

from typing import Any, ClassVar, cast

from data_designer_nemo.context.validation import create_validation_context
from data_designer_nemo.errors import raise_if_errors
from data_designer_nemo.runnable import resolve_runnable_config
from data_designer_nemo.seed import seed_secret_refs
from nemo_data_designer_plugin.jobs.run import run_step_config_result
from nemo_data_designer_plugin.jobs.spec import DataDesignerJobConfig, DataDesignerStepConfig
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.job import NemoJob
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    CPUExecutionProviderSpec,
    HelixJobSpec,
    HelixJobStep,
)
from nemo_helix_plugin.jobs.image import get_qualified_image
from pydantic import BaseModel


class CreateJob(NemoJob):
    name: ClassVar[str] = "create"
    description: ClassVar[str] = "Generate a synthetic dataset"
    container: ClassVar[str] = "cpu-tasks"

    input_spec_schema = DataDesignerJobConfig
    spec_schema = DataDesignerStepConfig

    # TODO: Use stronger types once available (also in `compile`)
    @classmethod
    async def to_spec(
        cls,
        input_spec: BaseModel,  # DataDesignerJobConfig
        *,
        workspace: str,
        entity_client: object,
        async_sdk: AsyncNemoClient,
        is_local: bool,
    ) -> BaseModel:  # DataDesignerStepConfig
        del entity_client, is_local
        input_spec = cast(DataDesignerJobConfig, input_spec)

        dd_ctx = create_validation_context(async_sdk, workspace)
        errors, model_configs, model_providers = await resolve_runnable_config(dd_ctx, input_spec.config)
        raise_if_errors(errors)

        return DataDesignerStepConfig(
            job_config=input_spec,
            model_providers=model_providers,
            model_configs=model_configs,
        )

    @classmethod
    async def compile(
        cls,
        *,
        workspace: str,
        spec: BaseModel,  # DataDesignerStepConfig
        entity_client: object,
        job_name: str | None,
        async_sdk: AsyncNemoClient,
        profile: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> HelixJobSpec:
        del workspace, entity_client, job_name, async_sdk, options
        step_config = cast(DataDesignerStepConfig, spec)

        return HelixJobSpec(
            steps=[
                HelixJobStep(
                    name="data-designer-job",
                    executor=CPUExecutionProviderSpec(
                        profile=profile or "default",
                        provider="cpu",
                        container=ContainerSpec(
                            image=get_qualified_image("nhx-tasks"),
                            entrypoint=["python", "-m"],
                            command=["nemo_data_designer_plugin.jobs.bridge"],
                        ),
                    ),
                    config=spec.model_dump(),
                    environment=[],
                    secret_refs=seed_secret_refs(step_config.job_config.config),
                )
            ],
        )

    def run(self, config: dict, *, ctx: JobContext, sdk: NemoClient) -> dict:
        step_config = DataDesignerStepConfig.model_validate(config)
        return run_step_config_result(step_config, ctx, sdk)
