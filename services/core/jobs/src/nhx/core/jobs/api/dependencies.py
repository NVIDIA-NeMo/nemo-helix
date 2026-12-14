# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""FastAPI dependencies for the Jobs API."""

from fastapi import Depends, HTTPException, Request, status
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.common.auth import AuthClient, get_auth_client
from nhx.common.entities.client import EntityClient
from nhx.common.service.dependencies import get_entity_client, get_nemo_client
from nhx.core.jobs.app.dispatcher import JobDispatcher
from nhx.core.jobs.entities import HelixJob


def require_jobs_service(auth: AuthClient = Depends(get_auth_client)) -> None:
    """Controller operations require an authenticated service actor, even for HelixAdmin."""
    if auth.auth_enabled and auth.caller_service_name is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="This operation requires a service principal.")


def dep_files_client(client: AsyncNemoClient = Depends(get_nemo_client)) -> AsyncFilesClient:
    """Dependency to get a request-scoped Files service client."""
    return AsyncFilesClient.from_client(client)


def dep_system_entity_client(entity_client: EntityClient = Depends(get_entity_client)) -> EntityClient:
    """Entity client acting as the jobs service, for records kept in the system workspace.

    The request-scoped client acts for the caller. Derive a service-principal
    handle without changing its pooled HTTP transport.
    """
    return entity_client.as_service("jobs", internal=True)


async def dep_dispatcher(
    entity_client: EntityClient = Depends(get_entity_client),
    client: AsyncNemoClient = Depends(get_nemo_client),
    system_entity_client: EntityClient = Depends(dep_system_entity_client),
) -> JobDispatcher:
    """Dependency to get the job dispatcher with EntityClient and request-scoped typed clients."""
    return JobDispatcher(
        store=entity_client,
        files=AsyncFilesClient.from_client(client),
        secrets=AsyncSecretsClient.from_client(client),
        system_store=system_entity_client,
    )


async def require_member_lifecycle_service(
    request: Request,
    auth: AuthClient = Depends(get_auth_client),
    dispatcher: JobDispatcher = Depends(dep_dispatcher),
) -> HelixJob | None:
    """Public lifecycle mutations of group members are reserved for services.

    Standalone Jobs keep their existing authorization. Runtime task/result
    reporting has its own authorization and does not use this dependency.
    """
    identifier = request.path_params.get("job") or request.path_params["name"]
    job = await dispatcher.resolve_job(identifier, request.path_params["workspace"])
    if job is not None and job.parent is not None:
        require_jobs_service(auth)
    return job
