# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Whether a VirtualModel's requests would reach a working provider.

Reads the same caches the proxy routes from, and picks the provider the proxy would pick
(the entity's first), so this answers for the route requests actually take.
"""

from __future__ import annotations

from functools import partial

from nemo_helix_plugin.inference_middleware_models import VirtualModel
from nemo_helix_plugin.models.types import ModelProviderStatus
from nemo_helix_plugin.virtual_models.types import VirtualModelStatus
from nhx.common.entities import EntityClient, EntityNotFoundError
from nhx.common.entities.utils import parse_model_entity_ref
from nhx.core.inference_gateway.api.authz import can_run_inference_in, model_ref_workspaces
from nhx.core.inference_gateway.api.errors import raise_virtual_model_not_found
from nhx.core.inference_gateway.api.model_cache import ModelCache

_FAILED = {
    ModelProviderStatus.ERROR,
    ModelProviderStatus.LOST,
    ModelProviderStatus.DELETING,
    ModelProviderStatus.DELETED,
}


async def virtual_model_status(virtual_model: VirtualModel, model_cache: ModelCache) -> VirtualModelStatus:
    workspace = virtual_model.workspace
    result = partial(VirtualModelStatus, virtual_model=f"{workspace}/{virtual_model.name}")
    entity = virtual_model.default_model_entity
    if virtual_model.request_middleware or not entity:
        return result(status="unknown", message="Its request middleware decides which model serves it.")
    result = partial(result, model_entity=entity)
    ref = parse_model_entity_ref(entity)
    for ref_workspace in model_ref_workspaces(ref):
        if not await can_run_inference_in(workspace, ref_workspace):
            return result(status="unknown", message=f"You can't run models in workspace '{ref_workspace}'.")
    entity_info = model_cache.get_from_model_entity(ref.workspace, ref.name)
    if entity_info is None or not entity_info.model_providers:
        return result(status="unavailable", message=f"No provider serves '{entity}'.")
    _, provider_info = entity_info.model_providers[0]
    provider = provider_info.model_provider
    provider_ref = f"{provider.workspace}/{provider.name}"
    result = partial(result, model_provider=provider_ref)
    if provider.api_key_secret_name and not provider_info.secret_value:
        return result(status="unavailable", message=f"Provider '{provider_ref}' has no readable API key.")
    if provider.status == ModelProviderStatus.READY:
        return result(status="ready")
    detail = f": {provider.status_message}" if provider.status_message else "."
    status = "unavailable" if provider.status in _FAILED else "unknown"
    return result(status=status, message=f"Provider '{provider_ref}' is {provider.status.value}{detail}")


async def uncached_virtual_model_status(workspace: str, name: str, entity_client: EntityClient) -> VirtualModelStatus:
    try:
        await entity_client.get(VirtualModel, name=name, workspace=workspace)
    except EntityNotFoundError:
        raise_virtual_model_not_found(workspace, name)
    return VirtualModelStatus(
        virtual_model=f"{workspace}/{name}", status="unknown", message="The gateway hasn't loaded it yet."
    )
