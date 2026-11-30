# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Whether the models an agent deployment calls through the Inference Gateway can serve requests.

A deployment is ``running`` once its process answers health checks, which says nothing about its
models. The gateway knows how it routes each model, so this asks it about every gateway model in
the deployment's config.
"""

from __future__ import annotations

import asyncio
from typing import Any

from nemo_agents_plugin.fabric.gateway_models import GatewayModel, gateway_models
from nemo_agents_plugin.schema import DeploymentModelStatus, DeploymentModelStatusList
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.models.refs import parse_workspace_name_ref
from nemo_helix_plugin.virtual_models.client import AsyncVirtualModelsClient


async def resolve_model_status(client: AsyncNemoClient, config: dict[str, Any]) -> DeploymentModelStatusList:
    """Resolve every gateway model in a deployment's ``config``, in config order and without duplicates."""
    models = list({model.virtual_model or model.base_url: model for model in gateway_models(config)}.values())
    gateway = AsyncVirtualModelsClient.from_client(client)
    statuses = await asyncio.gather(*(_model_status(gateway, model) for model in models))
    return DeploymentModelStatusList(
        ready=all(status.status != "unavailable" for status in statuses),
        data=list(statuses),
    )


async def _model_status(gateway: AsyncVirtualModelsClient, model: GatewayModel) -> DeploymentModelStatus:
    ref = model.virtual_model
    if ref is None:
        return DeploymentModelStatus(model=model.base_url, status="unknown", message="Its route names no model.")
    workspace, name = parse_workspace_name_ref(ref, label="Model reference")
    try:
        status = (await gateway.get_virtual_model_status(name=name, workspace=workspace)).data()
    except NotFoundError:
        return DeploymentModelStatus(model=ref, status="unavailable", message=f"Model '{ref}' does not exist.")
    except PermissionDeniedError:
        return DeploymentModelStatus(model=ref, status="unknown", message=f"You can't read model '{ref}'.")
    return DeploymentModelStatus(
        model=ref,
        model_entity=status.model_entity,
        provider=status.model_provider,
        status=status.status,
        message=status.message or "",
    )
