# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Routes evals Jobs use to read and write their own records, under /apis/evals/v2/workspaces/{workspace}/job-runtime.

Under workload token exchange a Job can't call the Entity Store, so Evals reads and writes the record for it, acting for
the Job's submitter: the Entity Store still checks the submitter's workspace access.

- Build records: only the Job Evals created for a record may use these routes, and only for that record
  (:func:`nemo_evals.job_grants.admit`). The write rules are in :mod:`nemo_evals.job_records`.
- Result records: a Job Evals submitted writes the record named after itself, once, from its current attempt
  (:func:`nemo_evals.job_grants.admit_job`, ``_own_job``, ``_save_result``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, status
from nemo_evals.agent_layers.models import AgentLayerEntity, layer_entity_name
from nemo_evals.agent_layers.runner import AgentLayerBuildSpec
from nemo_evals.agent_layers.runtime import JOB_LAYER_PATH, AgentLayerProgress, AgentLayerState
from nemo_evals.authz import scope
from nemo_evals.content_hash import DIGEST_LENGTH, DIGEST_PATTERN
from nemo_evals.entities import (
    MAX_NAME_LENGTH,
    NAME_PATTERN,
    AgentEvalResultEntity,
    EvaluateResultEntity,
    TaskEntity,
    TaskRevisionEntity,
)
from nemo_evals.image_builds.models import TERMINAL_BUILD_STATUSES, TaskImageBuildEntity, build_entity_name
from nemo_evals.image_builds.runner import BINDING_PENDING_CODE, TaskImageBuildSpec
from nemo_evals.image_builds.runtime import JOB_BUILD_PATH, TaskImageBuildProgress, TaskImageBuildState
from nemo_evals.job_grants import AgentLayerBuildGrant, ResultType, TaskImageBuildGrant, admit, admit_job
from nemo_evals.job_records import RecordProgress
from nemo_evals.job_sources import AGENT_EVAL_JOB_SOURCE, EVALUATE_JOB_SOURCE, TASK_JOB_SOURCE
from nemo_evals.jobs.agent_evaluate import DEFAULT_RESULT_NAME as AGENT_EVAL_RESULT_NAME
from nemo_evals.jobs.evaluate import DEFAULT_RESULT_NAME as EVALUATE_RESULT_NAME
from nemo_evals.result_refs import ref_refusal
from nemo_evals.result_reports import (
    JOB_AGENT_EVAL_RESULT_PATH,
    JOB_EVALUATE_RESULT_PATH,
    AgentEvalResultReport,
    EvaluateResultReport,
)
from nemo_evals.revisions import (
    RevisionNotFoundError,
    get_revision,
)
from nemo_evals.taskset_runs.identifiers import is_run_name
from nemo_helix_plugin.auth import RuntimeAuthClient, current_auth_client
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NemoTransportError, NotFoundError, PermissionDeniedError
from nemo_helix_plugin.client.types import PLATFORM_DEFAULT_RETRY_POLICY
from nemo_helix_plugin.dependencies import get_nemo_client
from nemo_helix_plugin.entities import EntityClient, EntityConflictError, EntityNotFoundError
from nemo_helix_plugin.entity_client import NemoEntitiesClient, get_entity_client
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nemo_helix_plugin.jobs.types import HelixJobResponse

router = APIRouter()

RecordT = TypeVar("RecordT", TaskImageBuildEntity, AgentLayerEntity)
ResultT = TypeVar("ResultT", AgentEvalResultEntity, EvaluateResultEntity)

TaskName = Annotated[str, Path(max_length=MAX_NAME_LENGTH, pattern=NAME_PATTERN)]
RevisionDigest = Annotated[str, Path(min_length=DIGEST_LENGTH, max_length=DIGEST_LENGTH, pattern=DIGEST_PATTERN)]
AgentKey = Annotated[str, Path(pattern=r"^[0-9a-f]{24}$")]
Attempt = Annotated[int, Path(ge=1)]
#: A Job's name or ID. No pattern: Jobs' own name pattern uses lookarounds the path validator can't compile, and
#: Evals' NAME_PATTERN refuses the ``@`` and ``+`` Jobs allows. Jobs' read answers 404 for anything that isn't a Job.
JobPathName = Annotated[str, Path(min_length=1, max_length=MAX_NAME_LENGTH)]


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
#: the Job client's 60 s read timeout, and any gateway route timeout in front of Evals, so a revision read that hangs,
#: even after slow task and layer reads, still answers the Job, with the layer to fail, before the Job gives up.
LAYER_LOAD_SECONDS = 45.0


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
        build = await _build(entities, head, spec, record_id, auth.workload_job_id)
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
    return await _save(entities, partial(_load_build, entities, spec, record_id, auth.workload_job_id), progress)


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
    job_id: str | None,
) -> TaskImageBuildEntity:
    name = build_entity_name(spec.revision_digest, spec.attempt)
    build = await entities.get(TaskImageBuildEntity, name=name, workspace=spec.workspace, parent=head.id)
    return _bound_to_job(_bound(build, record_id), job_id)


async def _layer(
    entities: NemoEntitiesClient, head: TaskEntity, spec: AgentLayerBuildSpec, record_id: str | None
) -> AgentLayerEntity:
    name = layer_entity_name(spec.revision_digest, spec.agent_key, spec.attempt)
    return _bound(await entities.get(AgentLayerEntity, name=name, workspace=spec.workspace, parent=head.id), record_id)


async def _load_build(
    entities: NemoEntitiesClient, spec: TaskImageBuildSpec, record_id: str | None, job_id: str | None
) -> TaskImageBuildEntity:
    return await _build(entities, await _head(entities, spec), spec, record_id, job_id)


async def _load_layer(
    entities: NemoEntitiesClient, spec: AgentLayerBuildSpec, record_id: str | None
) -> AgentLayerEntity:
    return await _layer(entities, await _head(entities, spec), spec, record_id)


def _bound(record: RecordT, record_id: str | None) -> RecordT:
    """``record``, unless the caller's grant binds another one: a task deleted and created again since."""
    if record_id is not None and record.id != record_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The Job's grant names another record")
    return record


def _bound_to_job(build: TaskImageBuildEntity, job_id: str | None) -> TaskImageBuildEntity:
    """``build``, if Evals bound it to the calling Job, the one ``job_id`` names.

    The same check the Entity Store makes on a task-image build Job's direct reads and writes. Only a Job's token
    names it, exchanged or signed by the subprocess backend; without one, the grant's ``record_id`` alone binds the
    record.
    """
    if job_id is None:
        return build
    if build.job_id is None:
        # Evals binds the build just after creating its Job: the Job retries until it can see the binding.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": BINDING_PENDING_CODE, "message": "Task image build binding pending"},
            headers={"Retry-After": "1"},
        )
    if build.job_id != job_id:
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


# --- result records --------------------------------------------------------------------------------------------------

AGENT_EVAL_SOURCES = frozenset({AGENT_EVAL_JOB_SOURCE, TASK_JOB_SOURCE})
EVALUATE_SOURCES = frozenset({EVALUATE_JOB_SOURCE})

#: Evals' Entity Store policy for result records: the platform default without 409, so a taken name reaches
#: ``_save_result`` after one create, not three.
_NO_CONFLICT_RETRY = replace(
    PLATFORM_DEFAULT_RETRY_POLICY,
    retryable_status_codes=tuple(code for code in PLATFORM_DEFAULT_RETRY_POLICY.retryable_status_codes if code != 409),
)


def _without_conflict_retries(entities: NemoEntitiesClient) -> NemoEntitiesClient:
    """``entities`` with the platform's retry policy minus 409, so a taken name reaches ``_save_result`` after one
    create, not three. ``EntityClient`` has no ``with_options``: the policy goes on the typed client it wraps."""
    return EntityClient(entities._client.with_retry(_NO_CONFLICT_RETRY))


def get_result_entities(entities: NemoEntitiesClient = Depends(get_entity_client)) -> NemoEntitiesClient:
    """The Entity Store as ``service:evals`` acting for the caller's effective principal, as the build routes use it:
    ``entities.*`` is service-only, and the record's ``created_by`` is the submitter."""
    return _without_conflict_retries(entities)


@router.put(JOB_AGENT_EVAL_RESULT_PATH, include_in_schema=False)
@scope.write
@path_rule(callers=_CALLERS, permissions=[])  # publication rests on the Job's identity, not a permission
async def record_job_agent_eval_result(
    workspace: str,
    job: JobPathName,
    report: AgentEvalResultReport,
    auth: RuntimeAuthClient = Depends(current_auth_client),
    client: AsyncNemoClient = Depends(get_nemo_client),
    entities: NemoEntitiesClient = Depends(get_result_entities),
) -> AgentEvalResultEntity:
    """Write the calling Job's own agent-eval record, as Evals acting for the Job's submitter."""
    own = await _own_job(
        auth,
        client,
        workspace,
        job,
        result_type=ResultType.AGENT_EVAL,
        sources=AGENT_EVAL_SOURCES,
        result_name=AGENT_EVAL_RESULT_NAME,
        report=report,
    )
    if is_run_name(own.name):  # the resolved name: the path may give the name or the ID
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"{own.name} is reserved for a taskset run", headers=_NO_RETRY
        )
    return await _save_result(entities, report.entity(name=own.name, workspace=workspace))


@router.put(JOB_EVALUATE_RESULT_PATH, include_in_schema=False)
@scope.write
@path_rule(callers=_CALLERS, permissions=[])  # publication rests on the Job's identity, not a permission
async def record_job_evaluate_result(
    workspace: str,
    job: JobPathName,
    report: EvaluateResultReport,
    auth: RuntimeAuthClient = Depends(current_auth_client),
    client: AsyncNemoClient = Depends(get_nemo_client),
    entities: NemoEntitiesClient = Depends(get_result_entities),
) -> EvaluateResultEntity:
    """Write the calling Job's own evaluate record, as Evals acting for the Job's submitter.

    No run-name check: run names key agent-eval records only, and this is another entity type.
    """
    own = await _own_job(
        auth,
        client,
        workspace,
        job,
        result_type=ResultType.EVALUATE,
        sources=EVALUATE_SOURCES,
        result_name=EVALUATE_RESULT_NAME,
        report=report,
    )
    return await _save_result(entities, report.entity(name=own.name, workspace=workspace))


async def _own_job(
    auth: RuntimeAuthClient,
    client: AsyncNemoClient,
    workspace: str,
    name: str,
    *,
    result_type: ResultType,
    sources: frozenset[str],
    result_name: str,
    report: AgentEvalResultReport | EvaluateResultReport,
) -> HelixJobResponse:
    """The Job the path names, once it's shown to be the caller's own, current and holding ``report``'s result.

    Reads the Job and its result as the caller (``jobs.read`` as the submitter), in parallel: both take the path's
    name. The token's grant for ``result_type`` is the authorization: only a Job Evals created carries one
    (:func:`nemo_evals.job_grants.admit_job`). ``source`` stays as a guard: the creator sets it, so it keeps a Job of
    another kind out without proving Evals created the Job. Only ended Jobs are refused: Jobs' status lags the pod, and the attempt claim,
    not the status, proves the writer is the current attempt's. The status is checked once, at admission.
    """
    identity = admit_job(auth, result_type)
    jobs = AsyncJobsClient.from_client(client)
    job_read, result_read = await asyncio.gather(
        jobs.get_job(workspace=workspace, name=name),  # Jobs resolves a name or an ID
        jobs.get_job_result(workspace=workspace, job=name, name=result_name),
        return_exceptions=True,
    )
    if isinstance(job_read, NotFoundError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Job {name} not found") from None
    job = _jobs_read(job_read).data()
    if identity is not None and (job.id != identity.job_id or job.attempt_id != identity.attempt_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the Job's own current attempt may write its record")
    if job.status.is_terminal() or job.status == HelixJobStatus.DELETION_PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Job {name} has ended ({job.status})", headers=_NO_RETRY)
    if job.source not in sources:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"A {job.source} Job doesn't write this record")
    if (refusal := ref_refusal(job, report.bundle_ref, result_name, workspace)) is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, refusal, headers=_NO_RETRY)
    # Jobs holds a result for this attempt at this ref, so a stalled write from an attempt that never registered
    # one can't take the name from a rerun that can publish. It doesn't prove who uploaded the artifact.
    result = None if isinstance(result_read, NotFoundError) else _jobs_read(result_read).data()
    if (
        result is None
        or result.job != job.id  # both reads saw the same Job, even if the name changed hands between them
        or result.attempt_id != job.attempt_id
        or result.artifact_url != report.bundle_ref
    ):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "unregistered_result", headers=_NO_RETRY)
    return job


def _jobs_read[T](read: T | BaseException) -> T:
    """``read``'s value; its error, with a refusal of the submitter as a 403 and an unreachable Jobs as a 503.

    Other Jobs HTTP errors keep their status (``register_sdk_exception_handlers``), so the worker retries a 5xx.
    """
    if isinstance(read, PermissionDeniedError):
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(read)) from read
    if isinstance(read, NemoTransportError):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"Jobs unreachable: {read}") from read
    if isinstance(read, BaseException):
        raise read
    return read


async def _save_result(entities: NemoEntitiesClient, record: ResultT) -> ResultT:
    """Create the Job's record once; a repeat of the same write returns it.

    Never replaces: a Job reusing a deleted Job's name would otherwise overwrite that Job's scores under its
    ``created_by``. Another record under the name is kept, and the write answers 409. An Entity Store that stays
    unreachable through the client's retries answers 503, which the worker retries.
    """
    try:
        with _http_errors():
            try:
                return await entities.create(record)
            except EntityConflictError:
                existing = await entities.get(type(record), name=record.name, workspace=record.workspace)
                if existing.bundle_ref == record.bundle_ref:
                    return existing  # a replay: the response to the create was lost
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "Another record holds the Job's name", headers=_NO_RETRY
                ) from None
    except NemoTransportError as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"Entity Store unreachable: {e}") from e
