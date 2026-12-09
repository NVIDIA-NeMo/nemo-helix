# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Routes a build Job uses to read and record its own record, under /apis/evals/v2/workspaces/{workspace}/job-runtime.

Under workload token exchange a Job can't call the Entity Store, so Evals reads and writes the record for it, acting for
the Job's submitter: the Entity Store still checks the submitter's workspace access. Only the Job Evals created for a
record may use these routes, and only for that record (:func:`nemo_evals.job_grants.admit`). The write rules are in
:mod:`nemo_evals.job_records`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from functools import partial
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, status
from nemo_evals.agent_layers.models import AgentLayerEntity, layer_entity_name
from nemo_evals.agent_layers.runner import AgentLayerBuildSpec
from nemo_evals.agent_layers.runtime import JOB_LAYER_PATH, AgentLayerProgress, AgentLayerState
from nemo_evals.authz import scope
from nemo_evals.content_hash import DIGEST_LENGTH, DIGEST_PATTERN
from nemo_evals.entities import MAX_NAME_LENGTH, NAME_PATTERN, TaskEntity, TaskRevisionEntity
from nemo_evals.image_builds.models import TERMINAL_BUILD_STATUSES, TaskImageBuildEntity, build_entity_name
from nemo_evals.image_builds.runner import BINDING_PENDING_CODE, TaskImageBuildSpec
from nemo_evals.image_builds.runtime import JOB_BUILD_PATH, TaskImageBuildProgress, TaskImageBuildState
from nemo_evals.job_grants import AgentLayerBuildGrant, TaskImageBuildGrant, admit
from nemo_evals.job_records import RecordProgress
from nemo_evals.revisions import (
    RevisionNotFoundError,
    get_revision,
)
from nemo_helix_plugin.auth import RuntimeAuthClient, current_auth_client
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.entities import EntityConflictError, EntityNotFoundError
from nemo_helix_plugin.entity_client import NemoEntitiesClient, get_entity_client

router = APIRouter()

RecordT = TypeVar("RecordT", TaskImageBuildEntity, AgentLayerEntity)

TaskName = Annotated[str, Path(max_length=MAX_NAME_LENGTH, pattern=NAME_PATTERN)]
RevisionDigest = Annotated[str, Path(min_length=DIGEST_LENGTH, max_length=DIGEST_LENGTH, pattern=DIGEST_PATTERN)]
AgentKey = Annotated[str, Path(pattern=r"^[0-9a-f]{24}$")]
Attempt = Annotated[int, Path(ge=1)]


def _build_spec(
    workspace: str, task: TaskName, revision_digest: RevisionDigest, attempt: Attempt
) -> TaskImageBuildSpec:
    """The build the route names."""
    return TaskImageBuildSpec(workspace=workspace, task=task, revision_digest=revision_digest, attempt=attempt)


def _layer_spec(
    workspace: str, task: TaskName, revision_digest: RevisionDigest, agent_key: AgentKey, attempt: Attempt
) -> AgentLayerBuildSpec:
    """The layer the route names."""
    return AgentLayerBuildSpec(
        workspace=workspace, task=task, revision_digest=revision_digest, agent_key=agent_key, attempt=attempt
    )


BuildSpec = Annotated[TaskImageBuildSpec, Depends(_build_spec)]
LayerSpec = Annotated[AgentLayerBuildSpec, Depends(_layer_spec)]

# The exchange-off worker calls as service:evals; a Job's own token as its workload actor, such as nhx:jobs:runtime for
# a subprocess Job. No permissions: a grant exists only on a Job Evals created after checking the submitter.
_CALLERS = [CallerKind.PRINCIPAL, CallerKind.SERVICE_PRINCIPAL]

# A refused write stays refused: the Job's client must not resend it.
_NO_RETRY = {"x-should-retry": "false"}

#: How long loading a layer may take, from the request's arrival to the revision read's end, retries included. Below
#: both limits on the Job's request, so a revision read that hangs, even after slow task and layer reads, still answers
#: the Job, with the layer to fail:
#: - the gateway's route timeout (Envoy's 15 s default) -> a 504 reaches the Job instead of the reason
#: - the Job client's 60 s read timeout -> the Job gives up on the request
LAYER_LOAD_SECONDS = 10.0


@router.get(JOB_BUILD_PATH, include_in_schema=False)
@scope.read
@path_rule(callers=_CALLERS, permissions=[])
async def load_job_image_build(
    spec: BuildSpec,
    auth: RuntimeAuthClient = Depends(current_auth_client),
    entities: NemoEntitiesClient = Depends(get_entity_client),
) -> TaskImageBuildState:
    """The Job's build record and the task revision it builds."""
    record_id = admit(auth, TaskImageBuildGrant, spec)
    with _http_errors():
        head = await _head(entities, spec)
        build = await _build(entities, head, spec, record_id, auth.workload_job_uid)
        revision = await get_revision(entities, TaskRevisionEntity, head, spec.revision_digest)
    return TaskImageBuildState(build=build, revision=revision)


@router.put(JOB_BUILD_PATH, include_in_schema=False)
@scope.write
@path_rule(callers=_CALLERS, permissions=[])
async def record_job_image_build(
    spec: BuildSpec,
    progress: TaskImageBuildProgress,
    auth: RuntimeAuthClient = Depends(current_auth_client),
    entities: NemoEntitiesClient = Depends(get_entity_client),
) -> TaskImageBuildEntity:
    """Record the Job's progress on its build record."""
    record_id = admit(auth, TaskImageBuildGrant, spec)
    return await _save(entities, partial(_load_build, entities, spec, record_id, auth.workload_job_uid), progress)


@router.get(JOB_LAYER_PATH, include_in_schema=False)
@scope.read
@path_rule(callers=_CALLERS, permissions=[])
async def load_job_agent_layer(
    spec: LayerSpec,
    auth: RuntimeAuthClient = Depends(current_auth_client),
    entities: NemoEntitiesClient = Depends(get_entity_client),
) -> AgentLayerState:
    """The Job's layer record and the task revision it builds on, or why that revision can't be read."""
    deadline = asyncio.get_running_loop().time() + LAYER_LOAD_SECONDS
    record_id = admit(auth, AgentLayerBuildGrant, spec)
    with _http_errors():
        head = await _head(entities, spec)
        layer = await _layer(entities, head, spec, record_id)
        try:
            async with asyncio.timeout_at(deadline):  # whatever the reads above took comes out of this one's time
                revision = await get_revision(entities, TaskRevisionEntity, head, spec.revision_digest)
        except TimeoutError:
            reason = f"the task revision wasn't read within {LAYER_LOAD_SECONDS:g} s of the request"
            return AgentLayerState(layer=layer, revision=reason)
        except Exception as e:
            # Missing, modified, refused, or an outage that outlasted the Entity Store client's own retries. The Job
            # fails the layer with this, so runs waiting for it run on the plain task image now, not at their deadline.
            return AgentLayerState(layer=layer, revision=str(e) or type(e).__name__)
    return AgentLayerState(layer=layer, revision=revision)


@router.put(JOB_LAYER_PATH, include_in_schema=False)
@scope.write
@path_rule(callers=_CALLERS, permissions=[])
async def record_job_agent_layer(
    spec: LayerSpec,
    progress: AgentLayerProgress,
    auth: RuntimeAuthClient = Depends(current_auth_client),
    entities: NemoEntitiesClient = Depends(get_entity_client),
) -> AgentLayerEntity:
    """Record the Job's progress on its layer record."""
    record_id = admit(auth, AgentLayerBuildGrant, spec)
    return await _save(entities, partial(_load_layer, entities, spec, record_id), progress)


async def _head(entities: NemoEntitiesClient, spec: TaskImageBuildSpec | AgentLayerBuildSpec) -> TaskEntity:
    return await entities.get(TaskEntity, name=spec.task, workspace=spec.workspace)


async def _build(
    entities: NemoEntitiesClient,
    head: TaskEntity,
    spec: TaskImageBuildSpec,
    record_id: str | None,
    job_uid: str | None,
) -> TaskImageBuildEntity:
    name = build_entity_name(spec.revision_digest, spec.attempt)
    build = await entities.get(TaskImageBuildEntity, name=name, workspace=spec.workspace, parent=head.id)
    return _bound_to_job(_bound(build, record_id), job_uid)


async def _layer(
    entities: NemoEntitiesClient, head: TaskEntity, spec: AgentLayerBuildSpec, record_id: str | None
) -> AgentLayerEntity:
    name = layer_entity_name(spec.revision_digest, spec.agent_key, spec.attempt)
    return _bound(await entities.get(AgentLayerEntity, name=name, workspace=spec.workspace, parent=head.id), record_id)


async def _load_build(
    entities: NemoEntitiesClient, spec: TaskImageBuildSpec, record_id: str | None, job_uid: str | None
) -> TaskImageBuildEntity:
    return await _build(entities, await _head(entities, spec), spec, record_id, job_uid)


async def _load_layer(
    entities: NemoEntitiesClient, spec: AgentLayerBuildSpec, record_id: str | None
) -> AgentLayerEntity:
    return await _layer(entities, await _head(entities, spec), spec, record_id)


def _bound(record: RecordT, record_id: str | None) -> RecordT:
    """``record``, unless the caller's grant binds another one: a task deleted and created again since."""
    if record_id is not None and record.id != record_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The Job's grant names another record")
    return record


def _bound_to_job(build: TaskImageBuildEntity, job_uid: str | None) -> TaskImageBuildEntity:
    """``build``, if Evals bound it to the calling Job, the one ``job_uid`` names.

    The same check the Entity Store makes on a task-image build Job's direct reads and writes. Only a token exchanged
    for a Job names it; without one, such as a subprocess Job's token, the grant's ``record_id`` alone binds the record.
    """
    if job_uid is None:
        return build
    if build.job_id is None:
        # Evals binds the build just after creating its Job: the Job retries until it can see the binding.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": BINDING_PENDING_CODE, "message": "Task image build binding pending"},
            headers={"Retry-After": "1"},
        )
    if build.job_id != job_uid:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The build is bound to another Job")
    return build


async def _save(
    entities: NemoEntitiesClient, load: Callable[[], Awaitable[RecordT]], progress: RecordProgress
) -> RecordT:
    """Write ``progress`` on the record ``load`` reads, under the rules in :mod:`nemo_evals.job_records`.

    A write already committed returns the record first, even a final one: its response was lost and it was sent
    again, by the Job or by Evals' own Entity Store client. ``load`` repeats the workspace, name and parent lookup; it
    never reads by ID alone.
    """
    with _http_errors():
        record = await load()
        if progress.replays(record):
            return record
        if record.id != progress.id or record.db_version != progress.db_version:
            raise HTTPException(status.HTTP_409_CONFLICT, "The record changed since the Job read it", headers=_NO_RETRY)
        if record.status in TERMINAL_BUILD_STATUSES:
            raise HTTPException(
                status.HTTP_409_CONFLICT, f"The record already ended {record.status}", headers=_NO_RETRY
            )
        progress.apply(record)
        try:
            return await entities.update(record)
        except EntityConflictError:
            record = await load()
            if progress.replays(record):
                return record
            raise HTTPException(
                status.HTTP_409_CONFLICT, "The record changed since the Job read it", headers=_NO_RETRY
            ) from None


@contextmanager
def _http_errors() -> Generator[None]:
    try:
        yield
    except (EntityNotFoundError, RevisionNotFoundError) as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Not found: {e}") from e
    except PermissionDeniedError as e:
        # The Entity Store refused the submitter, the principal Evals acts for.
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e)) from e
