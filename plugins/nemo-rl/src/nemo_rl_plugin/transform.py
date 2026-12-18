# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate the platform refs (model entity + dataset/environment filesets)
against the live SDK, resolve output naming, and return the
canonical :class:`~nhx.rl.schemas.RlJobOutput`. Only platform refs are
accepted — the container pipeline expects a real fileset to download from.
"""

from __future__ import annotations

import re

from nemo_builder_plugin.client import AsyncBuilderClient
from nhx.customization_common.contributor.transform import generated_output_name, require_output_fileset_name
from nhx.customization_common.schemas.values import OutputNameType
from nhx.customization_common.service.platform_client import (
    AsyncCustomizationHelixClients,
    check_dataset_access,
    check_environment_access,
    check_gym_dataset_layout,
    fetch_model_entity,
)
from nhx.rl.entities.values import TrainingType
from nhx.rl.schemas import OutputResponse, RlJobOutput

from nemo_rl_plugin.environment import check_environment_package, resolve_environment_image
from nemo_rl_plugin.schema import OutputRequest, RlJobInput


def _resolved_output_name(requested: str | None, model: str, dataset: str, workspace: str) -> str:
    """Use the requested name, or a generated fileset name with repeated hyphens collapsed.

    An explicit name is validated as given. Only the generated path is normalized, because
    joining two slugified names can produce ``--`` when one of them contains a character
    slugify turns into a hyphen.
    """
    if requested is None:
        requested = re.sub(r"-{2,}", "-", generated_output_name(model, dataset, workspace))
    return require_output_fileset_name(requested)


def _infer_output_type(input_spec: RlJobInput) -> OutputNameType:
    if input_spec.trains_lora_adapter:
        return OutputNameType.ADAPTER
    return OutputNameType.MODEL


async def transform_input_to_output(
    input_spec: RlJobInput,
    workspace: str,
    platform: AsyncCustomizationHelixClients,
    builder: AsyncBuilderClient | None = None,
) -> RlJobOutput:
    """Enrich submitter input into a canonical :class:`RlJobOutput`.

    ``builder`` resolves an ``environment_image.container_image``; a job that names one needs it.

    Raises:
        ValueError: When the model entity or dataset fileset cannot be resolved.
        PermissionError: When access to the model or dataset is denied.
    """
    training_type = TrainingType(input_spec.training.type)

    model_entity = await fetch_model_entity(input_spec.model, workspace, platform)
    await check_dataset_access(platform, input_spec.dataset, workspace)

    if training_type == TrainingType.GRPO:
        if bool(input_spec.environment) == (input_spec.environment_image is not None):
            raise ValueError("GRPO jobs take exactly one of environment (a fileset reference) and environment_image.")
        if input_spec.environment:
            await check_environment_access(platform, input_spec.environment, workspace)
            await check_environment_package(platform, input_spec.environment, workspace)
        await check_gym_dataset_layout(platform, input_spec.dataset, workspace)
    elif input_spec.environment_image is not None:
        raise ValueError("environment_image applies only to GRPO jobs.")

    environment_image = input_spec.environment_image
    if environment_image is not None and environment_image.container_image is not None:
        if builder is None:
            raise ValueError("environment_image.container_image needs the platform's image builder.")
        environment_image = await resolve_environment_image(builder, environment_image, workspace)

    model_spec = model_entity.spec
    head_type = getattr(model_spec, "head_type", None) if model_spec else None
    is_encoder = head_type in {"embedding", "cross_encoder"} or bool(
        model_spec and getattr(model_spec, "is_embedding_model", False)
    )
    if is_encoder:
        raise ValueError(
            f"{training_type.value.upper()} is not supported for encoder models. Use a causal LM model entity instead.",
        )

    output_request = input_spec.output or OutputRequest()
    out_name = _resolved_output_name(output_request.name, input_spec.model, input_spec.dataset, workspace)

    output = OutputResponse(
        name=out_name,
        type=_infer_output_type(input_spec),
        fileset=out_name,
    )

    return RlJobOutput(
        name=input_spec.name,
        model=input_spec.model,
        dataset=input_spec.dataset,
        environment=input_spec.environment,
        environment_image=environment_image,
        training=input_spec.training,
        integrations=input_spec.integrations,
        output=output,
        deployment_config=input_spec.deployment_config,
    )
