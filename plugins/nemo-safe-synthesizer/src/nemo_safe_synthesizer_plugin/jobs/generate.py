# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Safe Synthesizer generate job."""

from __future__ import annotations

import logging
from typing import Any, ClassVar
from urllib.parse import urlparse

from filesets import FilesetPathError, parse_fileset_ref
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError as ClientNotFoundError
from nemo_helix_plugin.client.errors import PermissionDeniedError as ClientPermissionDeniedError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.job import NemoJob
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    EnvironmentVariable,
    EnvironmentVariableFromSecret,
    FileResultSerializer,
    GPUExecutionProviderSpec,
    HelixJobResultRoute,
    HelixJobSpec,
    HelixJobStep,
    PydanticResultSerializer,
    ResourcesLimitsSpec,
    ResourcesRequestsSpec,
    ResourcesSpec,
)
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.jobs.image import get_qualified_image
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_safe_synthesizer.config.replace_pii import AUTO_DISCOVERY
from nemo_safe_synthesizer_plugin.config import config as plugin_config
from nemo_safe_synthesizer_plugin.job_config import (
    PII_INFERENCE_ENDPOINT_PATH_ENVVAR,
    SafeSynthesizerJobConfig,
    parse_pretrained_model_job_ref,
)
from nemo_safe_synthesizer_plugin.jobs.result_schemas import EvaluationReportData, SafeSynthesizerSummary
from pydantic import BaseModel

logger = logging.getLogger(__name__)

RESULT_ROUTES: list[HelixJobResultRoute] = [
    HelixJobResultRoute(
        name="summary",
        serializer=PydanticResultSerializer(model=SafeSynthesizerSummary),
    ),
    HelixJobResultRoute(
        name="synthetic-data",
        serializer=FileResultSerializer(),
    ),
    HelixJobResultRoute(
        name="evaluation-report",
        serializer=FileResultSerializer(),
    ),
    HelixJobResultRoute(
        name="evaluation-report-data",
        serializer=PydanticResultSerializer(model=EvaluationReportData),
    ),
    HelixJobResultRoute(
        name="adapter",
        serializer=FileResultSerializer(),
    ),
]


class GenerateJob(NemoJob):
    """Submit a Safe Synthesizer generation job to the platform."""

    name: ClassVar[str] = "generate"
    description: ClassVar[str] = "Generate synthetic data using Safe Synthesizer."
    spec_schema: ClassVar[type[BaseModel] | None] = SafeSynthesizerJobConfig
    # Preserve the existing /jobs URL instead of /jobs/generate.
    job_collection_path: ClassVar[str | None] = "/jobs"

    @classmethod
    async def compile(
        cls,
        *,
        workspace: str,
        spec: BaseModel,
        entity_client: object,
        job_name: str | None,
        async_sdk: AsyncNemoClient,
        profile: str | None = None,
        options: dict | None = None,
    ) -> HelixJobSpec:
        assert isinstance(spec, SafeSynthesizerJobConfig)
        if options:
            raise HelixJobCompilationError("Safe Synthesizer does not support submit options.")

        steps = []

        try:
            ds_workspace, fileset_name, _ = parse_fileset_ref(spec.data_source, workspace_fallback=workspace)
        except FilesetPathError as e:
            raise HelixJobCompilationError(f"Invalid data_source format: {spec.data_source!r}") from e
        files = AsyncFilesClient.from_client(async_sdk)
        try:
            await files.get_fileset(name=fileset_name, workspace=ds_workspace)
        except ClientNotFoundError as e:
            raise HelixJobCompilationError(
                f"Could not find fileset {fileset_name!r} in workspace {ds_workspace!r}"
            ) from e
        except ClientPermissionDeniedError as e:
            raise PermissionError(f"Access denied to fileset {fileset_name!r} in workspace {ds_workspace!r}") from e

        environment: list[EnvironmentVariable] = [
            EnvironmentVariable(name="DATA_SOURCE", value=spec.data_source),
        ]

        _check_pii_discovery_model(spec)
        pii_model_provider = spec.pii_model_provider
        if pii_model_provider:
            parts = pii_model_provider.split("/", 1)
            if len(parts) != 2:
                raise HelixJobCompilationError(
                    f"Invalid pii_model_provider format: '{pii_model_provider}'. "
                    "Expected 'workspace/provider_name' format."
                )
            provider_workspace, provider_name = parts
            models = AsyncModelsClient.from_client(async_sdk)
            try:
                provider = (await models.get_provider(name=provider_name, workspace=provider_workspace)).data()
            except ClientNotFoundError as e:
                raise HelixJobCompilationError(
                    f"Could not find model provider {provider_name!r} in workspace {provider_workspace!r}"
                ) from e
            except ClientPermissionDeniedError as e:
                raise HelixJobCompilationError(
                    f"Failed to retrieve model provider {pii_model_provider!r}: Access denied to workspace {provider_workspace!r}"
                ) from e
            nim_endpoint_url = models.get_provider_route_openai_url(provider)
            parsed_url = urlparse(nim_endpoint_url)
            environment.append(EnvironmentVariable(name=PII_INFERENCE_ENDPOINT_PATH_ENVVAR, value=parsed_url.path))
            logger.info("Configured NIM endpoint URL: %s (provider: %s)", nim_endpoint_url, pii_model_provider)

        if spec.hf_token_secret:
            environment.append(
                EnvironmentVariable(
                    name="HF_TOKEN", from_secret=EnvironmentVariableFromSecret(name=spec.hf_token_secret)
                )
            )

        if spec.pretrained_model_job:
            model_workspace, model_job = parse_pretrained_model_job_ref(
                spec.pretrained_model_job, workspace_fallback=workspace
            )
            try:
                jobs_client = AsyncJobsClient.from_client(async_sdk)
                await jobs_client.get_job_result(
                    name="adapter",
                    job=model_job,
                    workspace=model_workspace,
                )
            except ClientNotFoundError as e:
                raise HelixJobCompilationError(
                    f"Could not find adapter result for NSS job {model_workspace}/{model_job!r}"
                ) from e
            except ClientPermissionDeniedError as e:
                raise HelixJobCompilationError(
                    f"Failed to retrieve adapter result for NSS job {model_workspace}/{model_job!r}: "
                    f"access denied to workspace {model_workspace!r}"
                ) from e

        if spec.config:
            steps.append(_create_job_step(spec, environment, profile=profile))

        if not steps:
            raise HelixJobCompilationError("No steps to run")
        return HelixJobSpec(steps=steps)

    def run(self, config: dict) -> dict:
        del config
        raise NotImplementedError("Safe Synthesizer does not support local execution.")


def _check_pii_discovery_model(spec: SafeSynthesizerJobConfig) -> None:
    """Reject a job whose PII replacement would discover its plan without a model provider."""
    if spec.uses_removed_pii_v2_config:
        raise HelixJobCompilationError(
            "config.replace_pii.globals and config.replace_pii.steps were removed in PII replacement v3. "
            "Configure config.replace_pii.replacement_plan instead."
        )
    replace_pii = spec.config.replace_pii
    if spec.pretrained_model_job or replace_pii is None or replace_pii.replacement_plan != AUTO_DISCOVERY:
        return
    if not spec.pii_model_provider:
        raise HelixJobCompilationError(
            "PII replacement finds PII with an LLM. Set pii_model_provider to '<workspace>/<provider>', give an "
            "inline plan in config.replace_pii.replacement_plan, or set config.enable_replace_pii to false."
        )
    if not replace_pii.llm.model_id:
        raise HelixJobCompilationError(
            f"Set config.replace_pii.llm.model_id to the model that {spec.pii_model_provider!r} serves."
        )


def _create_job_step(
    spec: SafeSynthesizerJobConfig,
    environment: list[EnvironmentVariable],
    *,
    profile: str | None = None,
) -> HelixJobStep:
    resources = ResourcesSpec(
        limits=ResourcesLimitsSpec(
            memory=plugin_config.default_job_resource_memory_limit,
            cpu=plugin_config.default_job_resource_cpu_limit,
        ),
        requests=ResourcesRequestsSpec(
            memory=plugin_config.default_job_resource_memory_request,
            cpu=plugin_config.default_job_resource_cpu_request,
        ),
    )
    return HelixJobStep(
        name="safe-synthesizer",
        executor=GPUExecutionProviderSpec(
            provider="gpu",
            profile=profile or plugin_config.job_executor_profile,
            container=ContainerSpec(
                image=plugin_config.container_image_ref or get_qualified_image(plugin_config.container_image),
                entrypoint=plugin_config.entrypoint,
            ),
            resources=resources,
        ),
        config=_task_job_config(spec),
        environment=environment,
    )


def _task_job_config(spec: SafeSynthesizerJobConfig) -> dict[str, Any]:
    dumped = spec.model_dump()
    if spec.pretrained_model_job:
        training = dumped.get("config", {}).get("training")
        if isinstance(training, dict):
            training.pop("pretrained_model", None)
    return dumped
