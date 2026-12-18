# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve a signed OpenShell binding using the workload's recorded creator."""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from nemo_helix_plugin.auth import is_service_principal_id
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nemo_helix_plugin.entities.base import parse_qualified_name
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.spec import HelixJobSpec
from nemo_helix_plugin.jobs.types import HelixJobStatus
from nemo_helix_plugin.openshell.registration import RegistrationClaims, RegistrationDenied, RegistrationTickets
from nemo_helix_plugin.openshell.types import GatewayProviderBinding, GatewayWorkload
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nemo_helix_plugin.secrets.grants import SECRETS_SERVICE, ReadableSecretsGrant
from nemo_helix_plugin.secrets.owned import BINDING_ACCESS_PATH, DRIVER_PRINCIPAL, OpenShellBindingRead
from nemo_helix_plugin.secrets.types import HelixSecretAccessResponse
from nhx.common.auth.models import AuthContext, Principal
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import get_service_config
from nhx.common.entities import EntityBase, EntityNotFoundError
from nhx.common.service.dependencies import get_nemo_client
from nhx.core.secrets.api.v2.secrets.owned import Auth, Store, parse_request, require_driver
from nhx.core.secrets.config import SecretsServiceConfig
from pydantic import PrivateAttr

router = APIRouter(include_in_schema=False)
ACTIVE_JOB_STATES = {"created", "pending", "active"}
ACTIVE_DEPLOYMENT_STATES = {"PENDING", "STARTING", "READY", "LOST"}


class _JobAuthRecord(EntityBase):
    __entity_type__ = "platform_job"

    _auth_context: AuthContext | None = PrivateAttr(default=None)


class _JobAttemptRecord(EntityBase):
    __entity_type__ = "platform_job_attempt"

    job: str
    status: HelixJobStatus
    platform_spec: HelixJobSpec
    _auth_context: AuthContext | None = PrivateAttr(default=None)


def _read_key(path: Path) -> bytes:
    with path.open("rb") as stream:
        key = stream.read(65_537)
    if not 32 <= len(key) <= 65_536:
        raise ValueError("Invalid OpenShell registration key size")
    return key


@dataclass(frozen=True)
class _WorkloadBinding:
    creator: Principal
    providers: dict[str, GatewayProviderBinding]
    sandbox_scope: str
    grant: ReadableSecretsGrant | None


def _owner(creator: AuthContext | None, created_by: str | None) -> tuple[Principal, ReadableSecretsGrant | None]:
    if creator is None:
        if created_by is None:
            raise RegistrationDenied("Workload creator is unavailable")
        return Principal(id=created_by), None
    attributes = creator.service_attributes
    needs_grant = creator.principal_on_behalf_of is not None and not is_service_principal_id(creator.principal_id)
    grant = (
        ReadableSecretsGrant.from_service_attributes(attributes.get(SECRETS_SERVICE))
        if (needs_grant or SECRETS_SERVICE in attributes)
        else None
    )
    return creator.to_principal().effective_principal, grant


async def _job_binding(
    workload: GatewayWorkload, client: AsyncNemoClient, store: Store, target: str
) -> _WorkloadBinding:
    if workload.attempt_id is None or workload.step_name is None:
        raise RegistrationDenied("Missing Job attempt or step")
    jobs = AsyncJobsClient.from_client(client)
    job = (await jobs.get_job(workspace=workload.workspace, name=workload.name)).data()
    step = (await jobs.get_job_step(workspace=workload.workspace, job=job.id, name=workload.step_name)).data()
    if (
        job.attempt_id != workload.attempt_id
        or step.attempt_id != workload.attempt_id
        or step.id != workload.id
        or job.status not in ACTIVE_JOB_STATES
        or step.status not in ACTIVE_JOB_STATES
    ):
        raise RegistrationDenied("Job step is no longer active")
    attempt = await store.get_by_id(_JobAttemptRecord, workload.attempt_id)
    if attempt.workspace != workload.workspace or attempt.job != job.id or attempt.status not in ACTIVE_JOB_STATES:
        raise RegistrationDenied("Job attempt does not own this binding")
    definition = next((item for item in attempt.platform_spec.steps if item.name == workload.step_name), None)
    if definition is None:
        raise RegistrationDenied("Job attempt does not declare this step")
    creator = attempt._auth_context
    if creator is None:
        creator = (await store.get_by_id(_JobAuthRecord, job.id))._auth_context
    scope = f"{workload.workspace}/{workload.name}/{workload.attempt_id}/{workload.step_name}"
    principal, grant = _owner(creator, job.created_by)
    bound = definition.bound_secrets(workload.workspace)
    if target in bound:
        # A slot explicitly declared in the step's runtime grants keeps its recorded ID.
        if grant is None or grant.readable.get(target) == bound[target] and target in grant.readable:
            grant = ReadableSecretsGrant(readable={target: bound[target]})
        else:
            grant = ReadableSecretsGrant()
    return _WorkloadBinding(principal, definition.gateway_providers, scope, grant)


async def _deployment_binding(workload: GatewayWorkload, client: AsyncNemoClient) -> _WorkloadBinding:
    deployments = AsyncDeploymentsClient.from_client(client)
    deployment = (await deployments.get_deployment(workspace=workload.workspace, name=workload.name)).data()
    if (
        deployment.id != workload.id
        or deployment.desired_state != "READY"
        or deployment.status not in ACTIVE_DEPLOYMENT_STATES
    ):
        raise RegistrationDenied("Deployment is no longer active")
    config = (
        await deployments.get_deployment_config(workspace=workload.workspace, name=deployment.deployment_config)
    ).data()
    creator = AuthContext.model_validate(deployment.auth_context) if deployment.auth_context else None
    principal, grant = _owner(creator, deployment.created_by)
    return _WorkloadBinding(principal, config.gateway_providers, f"{workload.workspace}/{workload.name}", grant)


def _digest(value: list[str | None]) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:63]


def _matches(
    claims: RegistrationClaims,
    workload: GatewayWorkload,
    bindings: dict[str, GatewayProviderBinding],
    workload_scope: str,
) -> bool:
    sandbox = "nhx-" + hashlib.sha256(workload_scope.encode()).hexdigest()[:14]
    if claims.job_id != sandbox:
        return False
    owner = _digest([claims.gateway_id, workload.workspace, sandbox])
    for alias, binding in bindings.items():
        if claims.provider != "nhx-" + _digest([owner, alias, workload.id, workload.attempt_id])[:40]:
            continue
        ref = binding.credentials.get(claims.credential_key)
        return ref is not None and parse_qualified_name(ref, workload.workspace) == (
            claims.secret_workspace,
            claims.secret_name,
        )
    return False


@router.post(BINDING_ACCESS_PATH)
async def access_bound_secret(
    request: Request, auth: Auth, store: Store, client: Annotated[AsyncNemoClient, Depends(get_nemo_client)]
) -> HelixSecretAccessResponse:
    require_driver(auth)
    body = await parse_request(request, OpenShellBindingRead)
    path = get_service_config(SecretsServiceConfig).openshell_registration_key_files.get(body.gateway)
    if path is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Unknown OpenShell gateway")
    try:
        tickets = RegistrationTickets(await asyncio.to_thread(_read_key, path), body.gateway)
    except (OSError, ValueError):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "OpenShell registration verification is unavailable"
        ) from None
    try:
        claims = tickets.verify_binding(body.ticket)
        workload = claims.workload
        workspace, name = claims.secret_workspace, claims.secret_name
        if workload is None or workspace is None or name is None:
            raise RegistrationDenied("An active workload and Secret reference are required")
        if workload.kind == "job":
            binding = await _job_binding(workload, client, store, f"{workspace}/{name}")
        else:
            binding = await _deployment_binding(workload, client)
        creator = binding.creator
        if (
            creator.id != claims.principal_id
            or creator.caller_kind == "service_principal"
            or not _matches(claims, workload, binding.providers, binding.sandbox_scope)
        ):
            raise RegistrationDenied("Workload does not authorize this Secret binding")
    except (RegistrationDenied, NotFoundError, EntityNotFoundError):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "OpenShell Secret binding is not authorized") from None

    async with get_async_nemo_client(
        as_service=DRIVER_PRINCIPAL.removeprefix("service:"),
        on_behalf_of=creator,
        internal=True,
        retry=RetryPolicy(max_retries=0),
    ) as delegated:
        secrets = AsyncSecretsClient.from_client(delegated)
        try:
            grant = binding.grant
            if grant is not None:
                metadata = (await secrets.get_secret(workspace=workspace, name=name)).data()
                if not grant.allows(workspace, name, metadata.id):
                    raise HTTPException(status.HTTP_403_FORBIDDEN, "OpenShell Secret binding is not authorized")
            secret = (await secrets.access_secret(workspace=workspace, name=name)).data()
            if grant is not None and not grant.allows(workspace, name, secret.id):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "OpenShell Secret binding is not authorized")
            return secret
        except PermissionDeniedError:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "OpenShell Secret binding is not authorized") from None
        except NotFoundError:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "OpenShell bound Secret not found") from None
