# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Submit Harbor tasksets and read stored runs/members under agent-evaluate."""

import logging
import secrets

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from nemo_evals.api.dependencies import get_service_run_store, get_taskset_run_service
from nemo_evals.api.sandbox_profile_access import RestrictedSandboxProfileError
from nemo_evals.api.service.taskset_run_service import (
    IntakeUnavailableError,
    RunEvaluationDeniedError,
    RunEvaluationError,
    RunEvaluationMismatchError,
    TasksetRunResolutionError,
    TasksetRunService,
    utc_now,
)
from nemo_evals.api.taskset_run_schemas import (
    TasksetRunControllerStatus,
    TasksetRunDryRunResponse,
    TasksetRunInput,
    TasksetRunStatus,
    TasksetRunSubmitResponse,
    TasksetRunTask,
    TasksetRunTaskDetail,
    to_controller_status,
    to_status,
)
from nemo_evals.authz import scope
from nemo_evals.harbor.remote.preparation import ImagePreparationUnavailableError
from nemo_evals.taskset_runs.entities import MemberPhase
from nemo_evals.taskset_runs.plan_storage import PlanStoragePermissionDeniedError
from nemo_evals.taskset_runs.store import (
    CancelContended,
    RunAlreadyFinished,
    RunNotFound,
    RunRequestConflict,
    TasksetRunStore,
)
from nemo_evals.taskset_runs.submission import TimeoutAboveMaximumError
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.api.workspace_errors import raise_for_workspace_not_found
from nemo_helix_plugin.authz import CallerKind, PermissionSet, path_rule, perm
from nemo_helix_plugin.client.errors import AuthenticationError, PermissionDeniedError
from nemo_helix_plugin.dependencies import get_effective_principal_id
from nemo_helix_plugin.log_utils import sanitize_for_log
from nemo_helix_plugin.schema import Page

logger = logging.getLogger(__name__)


class TasksetRunPerms(PermissionSet, namespace="evaluator.taskset-runs"):
    """Permissions for run submission and the shared run lifecycle collection."""

    CREATE = perm("Submit a taskset run")
    LIST = perm("List taskset runs")
    READ = perm("Read a taskset run")
    CANCEL = perm("Request taskset run cancellation")


router = APIRouter()

ALL_WORKSPACES = "-"
"""The cross-workspace wildcard. The platform admits any authenticated GET on it and leaves the filtering to the
handler, so a handler that answers the same for every workspace must refuse it itself."""

_DRY_RUN_DESCRIPTION = (
    "Check the submission without accepting it. Every check submit runs is run, and nothing is written: no run, "
    "plan, Intake Evaluation, agent layer or copy of a registered agent's files. If every check passes, returns 200 "
    "with the taskset revision the run would pin, its task count and the warnings submitting would give. Otherwise "
    "returns the error submit would."
)


@router.post(
    "/agent-evaluate/runs",
    summary="Submit Taskset Run",
    response_model=TasksetRunSubmitResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {
            "model": TasksetRunSubmitResponse | TasksetRunDryRunResponse,
            "description": "Replay an identical existing run, or, with dry_run=true, what submitting would run.",
        },
        201: {"description": "Accept a new run with frozen taskset and agent inputs."},
        403: {
            "description": (
                "Caller lacks permission to access a source or run resource, or the sandbox profile is restricted "
                "and the caller wasn't granted it (`restricted_sandbox_profile`)."
            )
        },
        409: {
            "description": (
                "The idempotency key already belongs to a different request, or the run's Intake Evaluation "
                "exists with different dataset metadata."
            )
        },
        422: {
            "description": "Invalid request, excessive timeout, missing or incompatible source, "
            "unconfigured execution, or a task without images."
        },
        503: {
            "description": "Reading image builds, or Intake, failed before the run was accepted; "
            "retry the same request."
        },
    },
)
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TasksetRunPerms.CREATE])
async def submit_taskset_run(
    workspace: str,
    req: TasksetRunInput,
    response: Response,
    dry_run: bool = Query(default=False, description=_DRY_RUN_DESCRIPTION),
    caller: str = Depends(get_effective_principal_id),
    service: TasksetRunService = Depends(get_taskset_run_service),
) -> TasksetRunSubmitResponse | JSONResponse:
    """Freeze and accept a Harbor run, returning its original status on a keyed retry.

    The caller must be able to read every source: the taskset, its member tasks, their metrics and
    metric models. Submission copies those definitions into a plan stored in this workspace, so
    anyone who can read this workspace's files or jobs can read the copy, even without access to
    the source workspaces.

    Args:
        workspace: Workspace that owns the run.
        req: Validated stored Harbor taskset and execution inputs.
        response: HTTP response whose status distinguishes acceptance from replay.
        dry_run: Check the submission as submit would, and accept and write nothing.
        caller: Effective authenticated principal, supplied by the platform dependency.
        service: Caller-delegated request-scoped acceptance service.

    Returns:
        Public run status with advisory notices; 201 for acceptance or 200 for replay. Submission starts
        no task Jobs (the run controller does) and no image builds: a task whose image isn't built yet is
        rejected (422). A keyed replay returns the stored status. With ``dry_run``, 200 with what submitting
        would run (:class:`TasksetRunDryRunResponse`).

    Raises:
        RequestValidationError: The execution budget exceeds the operator maximum.
        HTTPException: Source denial (403), a restricted sandbox profile the caller wasn't granted (403,
            ``restricted_sandbox_profile``, not retried), conflicting key or Evaluation dataset (409), resolution rejection
            (422), an unavailable image build service before acceptance (503, safe to resend), an Intake
            Evaluation that couldn't be created before acceptance (503), an Intake Evaluation refused
            before acceptance (403, not retried), or a sanitized unexpected failure (500).
            When the request omits idempotency_key, submit generates one. A 5xx then names it in the
            detail and the ``x-idempotency-key`` header and says not to retry automatically: the SDK
            would resend the keyless request and accept a second run. Resubmit with that key instead.
    """
    generated = req.idempotency_key is None
    key = req.idempotency_key or secrets.token_hex(16)
    req = req.model_copy(update={"idempotency_key": key})
    try:
        if dry_run:
            preview = await service.check(req, workspace=workspace, caller=caller)
            # Not the route's response model: a dry run accepts no run, so it has no run status to return.
            return JSONResponse(preview.model_dump(mode="json"), status_code=status.HTTP_200_OK)
        outcome = await service.submit(req, workspace=workspace, caller=caller)
    except TimeoutAboveMaximumError as exc:
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("body", "timeout_seconds"),
                    "msg": f"Value error, {exc}",
                    "input": req.timeout_seconds,
                    "ctx": {"error": str(exc)},
                },
            ]
        ) from exc
    except RunRequestConflict as exc:
        raise HTTPException(
            status_code=409,
            detail=f"run {exc.run_id} exists for this idempotency_key with a different request",
            headers={"x-should-retry": "false"},
        ) from exc
    except TasksetRunResolutionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RestrictedSandboxProfileError as exc:
        # Refused before the replay lookup, so nothing was accepted; a retry is refused until the role is granted.
        raise HTTPException(status_code=403, detail=str(exc), headers={"x-should-retry": "false"}) from exc
    except IntakeUnavailableError as exc:
        # Raised before acceptance: nothing exists yet, so a retry is safe with or without an idempotency_key.
        raise HTTPException(status_code=503, detail=str(exc), headers={"x-should-retry": "true"}) from exc
    except ImagePreparationUnavailableError as exc:
        # Raised before acceptance, so no run exists yet: resending the same request is safe, keyed or not.
        raise HTTPException(status_code=503, detail=str(exc), headers={"x-should-retry": "true"}) from exc
    except RunEvaluationDeniedError as exc:
        # Refused its Evaluation, so nothing was accepted; an automatic retry would be refused the same way.
        headers = {"x-should-retry": "false"} | ({"x-idempotency-key": key} if generated else {})
        detail = f"{exc}; once you may create Intake Evaluations, resubmit with idempotency_key={key}"
        raise HTTPException(status_code=403, detail=detail, headers=headers) from exc
    except RunEvaluationMismatchError as exc:
        # Nothing was accepted; the same key always resolves to this Evaluation, so a retry is refused the same way.
        raise HTTPException(status_code=409, detail=str(exc), headers={"x-should-retry": "false"}) from exc
    except RunEvaluationError as exc:
        # Nothing was accepted, but Intake may have created the Evaluation. The run ID is derived from
        # (workspace, caller, idempotency_key), so a retry with the same key adopts that Evaluation.
        raise _server_error(503, str(exc), key, generated=generated) from exc
    except PlanStoragePermissionDeniedError as exc:
        raise _submission_forbidden(exc.permission_error, workspace, key, generated=generated) from exc
    except PermissionDeniedError as exc:
        raise _submission_forbidden(exc, workspace, key, generated=generated) from exc
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to submit taskset run in workspace %s", sanitize_for_log(workspace))
        raise _server_error(500, "Internal server error", key, generated=generated) from None
    response.status_code = status.HTTP_201_CREATED if outcome.created else status.HTTP_200_OK
    return outcome.status


def _submission_forbidden(exc: PermissionDeniedError, workspace: str, key: str, *, generated: bool) -> HTTPException:
    """Sanitize a downstream denial while retaining the key needed to replay a possibly accepted run."""
    logger.warning(
        "Downstream permission denied while attempting to submit taskset run in workspace %s (status=%s, request_id=%s)",
        sanitize_for_log(workspace),
        exc.status_code,
        sanitize_for_log(exc.http_response.headers.get("x-request-id", "unknown")),
    )
    headers = {"x-should-retry": "false"}
    detail = "Forbidden"
    if generated:
        headers["x-idempotency-key"] = key
        detail += f"; once access is restored, resubmit the same request with idempotency_key={key}"
    return HTTPException(status_code=403, detail=detail, headers=headers)


def _server_error(status_code: int, detail: str, key: str, *, generated: bool) -> HTTPException:
    """A submit 5xx that tells the caller how to finish the run it may have accepted.

    With the caller's key, the SDK's automatic retry resends it and replays the run. A generated key isn't
    in the request the SDK would resend, so that retry would accept a second run: name the key instead.
    """
    if generated:
        headers = {"x-should-retry": "false", "x-idempotency-key": key}
        return HTTPException(status_code, f"{detail}; retry with idempotency_key={key}", headers=headers)
    if status_code == 503:
        detail = f"{detail}; retry the same submit with its idempotency_key"
        return HTTPException(status_code, detail, headers={"x-should-retry": "true"})
    return HTTPException(status_code, detail)


@router.get(
    "/agent-evaluate/runs",
    summary="List Taskset Runs",
    responses={403: {"description": "Caller lacks permission to read run resources."}},
    response_model=Page[TasksetRunStatus],
    response_model_exclude_none=True,
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TasksetRunPerms.LIST])
async def list_taskset_runs(
    workspace: str,
    active: bool = Query(default=False, description="Include only accepted and running runs."),
    mine: bool = Query(default=False, description="Include only runs created by the effective caller."),
    page_params: PageParams = Depends(make_page_dep()),
    progress: bool = Query(
        default=False,
        description=(
            "Include each run's progress (task and trial counts), the same as getting a single run does. "
            "It is the snapshot stored on each run, so it adds no reads to the request."
        ),
    ),
    caller: str = Depends(get_effective_principal_id),
    service: TasksetRunService = Depends(get_taskset_run_service),
) -> Page[TasksetRunStatus]:
    """Read a newest-first workspace run page with independent active/mine filters.

    Args:
        workspace: Workspace containing the records.
        active: Restrict to accepted and running phases when True.
        mine: Restrict to the effective caller's records when True.
        page: One-based page number, validated by FastAPI.
        page_size: Maximum page size, from 1 to 1000.
        progress: Include each run's progress when True.
        caller: Effective principal supplied by the platform dependency.
        service: Shared request-scoped run service.

    Returns:
        Stored statuses and filtered pagination counts, excluding null optionals; each status includes its
        progress when ``progress`` is True.

    Raises:
        HTTPException: Permission denied (403), or unexpected storage or projection failure (500).
    """
    try:
        return await service.list_runs(
            workspace,
            caller=caller,
            active=active,
            mine=mine,
            page=page_params.page,
            page_size=page_params.page_size,
            progress=progress,
        )
    except PermissionDeniedError as exc:
        logger.warning(
            "Downstream permission denied while attempting to list taskset runs in workspace %s (status=%s, request_id=%s)",
            sanitize_for_log(workspace),
            exc.status_code,
            sanitize_for_log(exc.http_response.headers.get("x-request-id", "unknown")),
        )
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    except Exception as exc:
        raise_for_workspace_not_found(exc, workspace)
        logger.exception("Failed to list taskset runs in workspace %s", sanitize_for_log(workspace))
        raise HTTPException(status_code=500, detail="Internal server error") from None


@router.get(
    "/agent-evaluate/runs/{run_id}",
    summary="Get Taskset Run",
    response_model=TasksetRunStatus,
    response_model_exclude_none=True,
    responses={
        403: {"description": "Caller lacks permission to read run resources."},
        404: {"description": "Run not found in this workspace."},
    },
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TasksetRunPerms.READ])
async def get_taskset_run(
    workspace: str,
    run_id: str,
    service: TasksetRunService = Depends(get_taskset_run_service),
) -> TasksetRunStatus:
    """Read one stored run and its stored progress snapshot, without reading its members, its plan or Jobs.

    Args:
        workspace: Workspace that scopes the record lookup.
        run_id: Public run name in that workspace.
        service: Shared request-scoped run service.

    Returns:
        Current stored status with ``progress`` (omitted while the run has no snapshot), excluding null
        optionals and internal metadata.

    Raises:
        HTTPException: Permission denied (403), the record is absent (404), or an unexpected
            storage or projection failure occurs (sanitized 500).
    """
    try:
        result = await service.get(workspace, run_id)
    except PermissionDeniedError as exc:
        logger.warning(
            "Downstream permission denied while attempting to get taskset run %s/%s (status=%s, request_id=%s)",
            sanitize_for_log(workspace),
            sanitize_for_log(run_id),
            exc.status_code,
            sanitize_for_log(exc.http_response.headers.get("x-request-id", "unknown")),
        )
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    except Exception:
        logger.exception("Failed to get taskset run %s/%s", sanitize_for_log(workspace), sanitize_for_log(run_id))
        raise HTTPException(status_code=500, detail="Internal server error") from None
    if result is None:
        raise HTTPException(status_code=404, detail="Taskset run not found")
    return result


@router.get(
    "/agent-evaluate/run-controller",
    summary="Get Taskset Run Controller Status",
    response_model=TasksetRunControllerStatus,
    response_model_exclude_none=True,
    responses={
        403: {
            "description": (
                "Caller lacks permission to list runs in this workspace, or asked for the all-workspaces wildcard."
            )
        }
    },
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TasksetRunPerms.LIST])
async def get_taskset_run_controller(
    workspace: str,
    store: TasksetRunStore = Depends(get_service_run_store),
) -> TasksetRunControllerStatus:
    """Say whether the run controller is keeping run progress current, so a client can tell when it may be stale.

    A run's ``progress`` is rewritten only when one of its counts changes, so it can't show a controller that
    stopped, or one that can no longer store that run's snapshot. Poll this beside the run list: an open run's
    progress may be behind its tasks when ``stale`` is true or the run is in ``stale_runs``. One record read;
    it lists no run and no task.

    Args:
        workspace: A workspace whose runs the caller may list. The cycle fields and ``stale`` are the same for
            every workspace; ``stale_runs`` names this workspace's runs only. The all-workspaces wildcard is
            refused: no permission is checked for it, and it names no workspace whose runs could be returned.
        store: Run store acting as the evals service, which owns the controller's record.

    Returns:
        The controller's last finished cycle, whether it is recent enough, and this workspace's runs whose
        progress it could not keep current, excluding null optionals.

    Raises:
        HTTPException: Permission denied or the wildcard workspace (403), or an unexpected storage failure
            (sanitized 500).
    """
    if workspace == ALL_WORKSPACES:
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        record = await store.find_controller()
        return to_controller_status(record, workspace=workspace, now=utc_now())
    except Exception:
        logger.exception("Failed to read the taskset run controller's status for %s", sanitize_for_log(workspace))
        raise HTTPException(status_code=500, detail="Internal server error") from None


@router.post(
    "/agent-evaluate/runs/{run_id}/cancel",
    summary="Cancel Taskset Run",
    response_model=TasksetRunStatus,
    response_model_exclude_none=True,
    responses={
        200: {"description": "Cancel requested now or earlier; the run controller stops the run on its next pass."},
        404: {"description": "Run not found in this workspace."},
        409: {"description": "The run already finished; there is nothing to cancel."},
        503: {"description": "The run kept changing while the cancel was recorded; retry."},
    },
)
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TasksetRunPerms.CANCEL])
async def cancel_taskset_run(
    workspace: str,
    run_id: str,
    store: TasksetRunStore = Depends(get_service_run_store),
) -> TasksetRunStatus:
    """Record the intent to cancel a run and return its status; the phase changes on the controller's next pass.

    Writes only ``cancel_requested_at``: never the phase, members, Jobs or the Intake Evaluation. A repeat keeps the
    first request's time. The write goes through the evals service, after the caller's permission check, so it never
    erases a field only the service reads back.

    Args:
        workspace: Workspace that scopes the record lookup.
        run_id: Public run name in that workspace.
        store: Run store acting as the evals service.

    Returns:
        The stored status with ``cancel_requested_at`` set, excluding null optionals.

    Raises:
        HTTPException: The record is absent (404), the run already finished (409), every write lost to a concurrent
            one (503, safe to retry), or an unexpected failure (sanitized 500).
    """
    try:
        run = await store.request_cancel(workspace, run_id, now=utc_now())
    except RunNotFound as exc:
        raise HTTPException(status_code=404, detail="Taskset run not found") from exc
    except RunAlreadyFinished as exc:
        raise HTTPException(status_code=409, detail=str(exc), headers={"x-should-retry": "false"}) from exc
    except CancelContended as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"x-should-retry": "true"}) from exc
    except (AuthenticationError, PermissionDeniedError) as exc:
        raise HTTPException(status_code=exc.status_code, detail="Fileset lookup access denied") from exc
    except Exception:
        logger.exception("Failed to cancel taskset run %s/%s", sanitize_for_log(workspace), sanitize_for_log(run_id))
        raise HTTPException(status_code=500, detail="Internal server error") from None
    return to_status(run)


@router.get(
    "/agent-evaluate/runs/{run_id}/tasks",
    summary="List Taskset Run Tasks",
    response_model=Page[TasksetRunTask],
    response_model_exclude_none=True,
    responses={
        403: {"description": "Caller lacks permission to read run resources."},
        404: {"description": "Run not found in this workspace."},
    },
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TasksetRunPerms.READ])
async def list_taskset_run_tasks(
    workspace: str,
    run_id: str,
    phase: MemberPhase | None = Query(default=None, description="Include only members in this stored phase."),
    include_model_usage: bool = Query(
        default=False, description="Read saved per-model gateway usage after bundle finalization."
    ),
    page_params: PageParams = Depends(make_page_dep()),
    service: TasksetRunService = Depends(get_taskset_run_service),
) -> Page[TasksetRunTask]:
    """Read stored run members in numeric task-index order without inspecting Jobs.

    Args:
        workspace: Workspace containing the run and its children.
        run_id: Public run name whose persisted entity ID scopes the members.
        phase: Optional stored member phase filter.
        include_model_usage: Read saved gateway counts and routing decisions once the merged bundle is ready.
        page: One-based page number, validated by FastAPI.
        page_size: Maximum page size, from 1 to 1000.
        service: Shared request-scoped run service.

    Returns:
        Stored task page and filtered counts; existing runs with no members return
        an empty page. Null Job, Job status and error details are omitted.

    Raises:
        HTTPException: Permission denied (403), the parent run is absent (404), or an unexpected
            storage or projection failure occurs (sanitized 500).
    """
    try:
        result = await service.list_tasks(
            workspace,
            run_id,
            phase=phase,
            page=page_params.page,
            page_size=page_params.page_size,
            include_model_usage=include_model_usage,
        )
    except PermissionDeniedError as exc:
        logger.warning(
            "Downstream permission denied while attempting to list taskset run tasks %s/%s (status=%s, request_id=%s)",
            sanitize_for_log(workspace),
            sanitize_for_log(run_id),
            exc.status_code,
            sanitize_for_log(exc.http_response.headers.get("x-request-id", "unknown")),
        )
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    except Exception:
        logger.exception(
            "Failed to list taskset run tasks %s/%s", sanitize_for_log(workspace), sanitize_for_log(run_id)
        )
        raise HTTPException(status_code=500, detail="Internal server error") from None
    if result is None:
        raise HTTPException(status_code=404, detail="Taskset run not found")
    return result


@router.get(
    "/agent-evaluate/runs/{run_id}/tasks/{task_index}",
    summary="Get Taskset Run Task",
    response_model=TasksetRunTaskDetail,
    response_model_exclude_none=True,
    responses={
        403: {"description": "Caller lacks permission to read run resources."},
        404: {"description": "Run, or that task of it, not found in this workspace."},
    },
)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[TasksetRunPerms.READ])
async def get_taskset_run_task(
    workspace: str,
    run_id: str,
    task_index: int = Path(ge=0, description="Zero-based index of the task in the run's resolved task list."),
    include_model_usage: bool = Query(
        default=False, description="Read saved per-model gateway usage after bundle finalization."
    ),
    service: TasksetRunService = Depends(get_taskset_run_service),
) -> TasksetRunTaskDetail:
    """Read one task of a run with each of its trials, as its task Job reports them while it runs.

    Args:
        workspace: Workspace containing the run and its children.
        run_id: Public run name.
        task_index: Zero-based task index, as the run's task list gives it.
        include_model_usage: Read saved gateway counts and routing decisions once the merged bundle is ready.
        service: Shared request-scoped run service.

    Returns:
        The stored task with ``trials`` read from its task Job now; omitted before the task has a Job,
        when the Job reported no trials, or when the caller can't read it.

    Raises:
        HTTPException: Permission denied (403), the run or task is absent (404), or an unexpected failure (500).
    """
    try:
        result = await service.get_task(workspace, run_id, task_index, include_model_usage=include_model_usage)
    except PermissionDeniedError as exc:
        logger.warning(
            "Downstream permission denied while attempting to get taskset run task %s/%s/%s (status=%s, request_id=%s)",
            sanitize_for_log(workspace),
            sanitize_for_log(run_id),
            sanitize_for_log(str(task_index)),
            exc.status_code,
            sanitize_for_log(exc.http_response.headers.get("x-request-id", "unknown")),
        )
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    except Exception:
        logger.exception(
            "Failed to get taskset run task %s/%s/%s",
            sanitize_for_log(workspace),
            sanitize_for_log(run_id),
            sanitize_for_log(str(task_index)),
        )
        raise HTTPException(status_code=500, detail="Internal server error") from None
    if result is None:
        raise HTTPException(status_code=404, detail="Taskset run task not found")
    return result
