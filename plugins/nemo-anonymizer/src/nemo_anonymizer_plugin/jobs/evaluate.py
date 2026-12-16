# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Anonymizer evaluate job — judges a completed run job's result in the cpu-tasks container."""

from __future__ import annotations

from typing import ClassVar, cast

from anonymizer.config.anonymizer_config import AnonymizerConfig, EvaluateConfig
from anonymizer.config.replace_strategies import Substitute
from anonymizer.engine.ndd.model_loader import parse_model_configs, validate_model_alias_references
from data_designer_nemo.errors import NDDInvalidConfigError
from nemo_anonymizer_plugin.app.context import create_anonymizer_context, require_model_configs_for_execution
from nemo_anonymizer_plugin.app.errors import AnonymizerInvalidConfigError
from nemo_anonymizer_plugin.app.gliner_detector import with_unserved_gliner_detector
from nemo_anonymizer_plugin.app.model_configs import SelectedModelsOverrides, build_model_configs_yaml
from nemo_anonymizer_plugin.app.task_config import (
    EVALUATE_TASK_COMMAND,
    AnonymizerStepConfig,
    EvaluateRequest,
    EvaluateStepConfig,
    resolve_evaluate_models,
)
from nemo_anonymizer_plugin.jobs.run import make_task_env_vars
from nemo_anonymizer_plugin.service import RUN_JOB_SOURCE
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.job import NemoJob
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    CPUExecutionProviderSpec,
    HelixJobSpec,
    HelixJobStep,
)
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.jobs.image import get_qualified_image
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from pydantic import BaseModel, ValidationError


class EvaluateJob(NemoJob):
    name: ClassVar[str] = "evaluate"
    description: ClassVar[str] = "Run LLM-as-judge evaluation on a completed anonymizer run"
    container: ClassVar[str] = "cpu-tasks"

    input_spec_schema = EvaluateRequest
    spec_schema = EvaluateStepConfig

    @classmethod
    async def to_spec(
        cls,
        input_spec: BaseModel,  # EvaluateRequest
        *,
        workspace: str,
        entity_client: object,
        async_sdk: AsyncNemoClient,
        is_local: bool,
    ) -> EvaluateStepConfig:
        del entity_client, is_local
        input_spec = cast(EvaluateRequest, input_spec)
        anon_ctx = create_anonymizer_context(async_sdk, workspace)

        try:
            source_job_id, source_step_config = await _load_run_step_config(async_sdk, workspace, input_spec.job)
            source_request = source_step_config.request
            requested_model_configs, selected_models = resolve_evaluate_models(input_spec, source_request)
            model_configs = require_model_configs_for_execution(requested_model_configs)
            yaml_body = build_model_configs_yaml(model_configs=model_configs, selected_models=selected_models)
            _validate_judge_models(
                yaml_body,
                selected_models=selected_models,
                evaluate_config=input_spec.config,
                source_config=source_request.config,
            )
            dd_providers = await anon_ctx.make_model_providers(model_configs)
        except (AnonymizerInvalidConfigError, NDDInvalidConfigError) as e:
            raise HelixJobCompilationError(str(e)) from e

        return EvaluateStepConfig(
            request=input_spec,
            source_job_id=source_job_id,
            source_request=source_request,
            model_configs_yaml=yaml_body,
            dd_model_providers=[p.model_dump(mode="json") for p in dd_providers or []],
        )

    @classmethod
    async def compile(
        cls,
        *,
        workspace: str,
        spec: BaseModel,  # EvaluateStepConfig
        entity_client: object,
        job_name: str | None,
        async_sdk: AsyncNemoClient,
        profile: str | None = None,
        options: dict | None = None,
    ) -> HelixJobSpec:
        return HelixJobSpec(
            steps=[
                HelixJobStep(
                    name="anonymizer-evaluate-job",
                    executor=CPUExecutionProviderSpec(
                        profile=profile or "default",
                        provider="cpu",
                        container=ContainerSpec(
                            image=get_qualified_image("nhx-tasks"),
                            entrypoint=["python", "-m"],
                            command=["nemo_anonymizer_plugin.tasks.anonymizer", EVALUATE_TASK_COMMAND],
                        ),
                    ),
                    config=spec.model_dump(),
                    environment=make_task_env_vars(),
                )
            ],
        )

    def run(
        self,
        config: dict,
        *,
        ctx: JobContext,
        sdk: NemoClient,
    ) -> dict:
        # Imported on use: the task module loads pandas and the Anonymizer runtime.
        from nemo_anonymizer_plugin.tasks.anonymizer.evaluate import evaluate_step_config

        step_config = EvaluateStepConfig.model_validate(config)
        return {"exit_code": evaluate_step_config(step_config, ctx=ctx, client=sdk)}


async def _load_run_step_config(
    async_client: AsyncNemoClient, workspace: str, job: str
) -> tuple[str, AnonymizerStepConfig]:
    try:
        source = (await AsyncJobsClient.from_client(async_client).get_job(workspace=workspace, name=job)).data()
    except NotFoundError as e:
        raise AnonymizerInvalidConfigError(f"Anonymizer run job {job!r} not found in workspace {workspace!r}.") from e
    if source.source != RUN_JOB_SOURCE:
        raise AnonymizerInvalidConfigError(f"Job {job!r} is not an anonymizer run job.")
    if source.status != HelixJobStatus.COMPLETED:
        raise AnonymizerInvalidConfigError(
            f"Anonymizer run job {job!r} is {source.status.value!r}; only completed runs can be evaluated."
        )
    try:
        return source.id, AnonymizerStepConfig.model_validate(source.spec)
    except ValidationError as e:
        raise AnonymizerInvalidConfigError(
            f"Anonymizer run job {job!r} has a spec this version cannot read: {e}"
        ) from e


def _validate_judge_models(
    yaml_body: str,
    *,
    selected_models: SelectedModelsOverrides | None,
    evaluate_config: EvaluateConfig,
    source_config: AnonymizerConfig,
) -> None:
    # Mirrors the alias check ``Anonymizer.evaluate`` runs, so a missing judge alias is a 422 at submit.
    try:
        evaluated_yaml, _ = with_unserved_gliner_detector(
            model_configs_yaml=yaml_body,
            dd_providers=None,
            selected_models=selected_models,
        )
        parsed = parse_model_configs(evaluated_yaml)
        validate_model_alias_references(
            parsed.model_configs,
            parsed.selected_models,
            check_substitute=isinstance(source_config.replace, Substitute),
            check_evaluate=True,
            check_rewrite_judge=source_config.rewrite is not None,
            check_detection_validity_judge=evaluate_config.compute_detection_validity,
        )
    except ValueError as e:
        raise AnonymizerInvalidConfigError(str(e)) from e
