# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Caller-scoped run acceptance, stored-record reads and optional task telemetry."""

import asyncio
import logging
from collections.abc import Callable, Coroutine, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any
from urllib.parse import quote

from fastapi import HTTPException
from nemo_evals.agent_layers.models import AgentLayer
from nemo_evals.agent_layers.run_agents import agent_layer_request, setup_network_is_public
from nemo_evals.agent_layers.service import AgentLayerService, AgentNotLayerableError, agent_layer_key
from nemo_evals.api.fields import TasksetRef, parse_subentity_ref
from nemo_evals.api.sandbox_profile_access import RestrictedProfileAccess
from nemo_evals.api.task_definitions.harbor import ResolvedHarborTaskDefinition
from nemo_evals.api.taskset_run_schemas import (
    TasksetRunDryRunResponse,
    TasksetRunInput,
    TasksetRunStatus,
    TasksetRunSubmitResponse,
    TasksetRunTask,
    TasksetRunTaskDetail,
    request_digest,
    to_status,
    to_task,
)
from nemo_evals.config import EvaluatorConfig, HarborTaskJobsConfig, platform_config
from nemo_evals.entities import AgentEvalResultEntity, TasksetEntity, TasksetRevisionEntity
from nemo_evals.harbor.remote.images import PreparedImage
from nemo_evals.harbor.remote.preparation import (
    ImagePreparer,
    PreparationCheck,
    PreparationClients,
    TaskPreparation,
    prepare_task_images,
)
from nemo_evals.harbor.remote.profile import ResolvedHarborSandboxPolicy
from nemo_evals.harbor.remote.resources import defaulted_resources_notice
from nemo_evals.harbor.remote.sandbox_policy import SandboxPolicyError, resolve_sandbox_policy
from nemo_evals.image_builds.planning import ImagePlanError
from nemo_evals.image_builds.service import (
    ImageBuildForbiddenError,
    ImageBuildService,
    JobsServiceBuildJobs,
    builder_authorizer,
)
from nemo_evals.jobs.agent_evaluate import AgentEvalJob
from nemo_evals.jobs.agent_spec import (
    AgentEvalSpec,
    ResolvedTask,
    agent_files_receipt,
    registered_agent_source,
    target_agent_identity,
)
from nemo_evals.jobs.attempt_tasks import snapshot_bytes
from nemo_evals.jobs.gateway_models import open_book_notice, platform_gateway_url_override, require_closed_book_route
from nemo_evals.jobs.harbor_task_spec import PreparedHarborEnvironment
from nemo_evals.revisions import RevisionNotFoundError, get_revision
from nemo_evals.source_authorization import remember_allowed
from nemo_evals.task_identity import UnsupportedTaskKindError
from nemo_evals.taskset_runs.entities import MemberPhase, ResultState, TasksetRunEntity
from nemo_evals.taskset_runs.identifiers import derive_run_id
from nemo_evals.taskset_runs.model_usage import TaskModelUsage, load_model_usage
from nemo_evals.taskset_runs.plan_storage import delete_fileset_ref
from nemo_evals.taskset_runs.run_evaluation import (
    EvaluationDatasetMismatchError,
    ForeignEvaluationError,
    IntakeRunEvaluations,
    RunEvaluations,
    check_run_evaluation,
    ensure_run_evaluation,
)
from nemo_evals.taskset_runs.specs import PlannedAgentLayers, RunIntakePublication, TasksetRunPlan
from nemo_evals.taskset_runs.store import PlanStorageError, RunAcceptance, RunRequestConflict, TasksetRunStore
from nemo_evals.taskset_runs.submission import check_timeout, resolve_deadlines
from nemo_evals.taskset_runs.task_jobs import JobsServiceTaskJobs, TaskJobs
from nemo_evals.taskset_runs.trials import count_trials, reported_trials
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import AuthenticationError, NemoClientError, PermissionDeniedError
from nemo_helix_plugin.config import NemoHelixConfig
from nemo_helix_plugin.dependencies import RequestAuthorizer
from nemo_helix_plugin.entities import EntityClient
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.image import get_qualified_image
from nemo_helix_plugin.schema import Page

DEVELOPMENT_CALLER = "user:development"
"""Stable creator identity for headerless requests when authentication is disabled."""

logger = logging.getLogger(__name__)

MAX_CONCURRENT_IMAGE_PREPARATIONS = 10
"""Image checks or preparations one submit runs at once (each reads a task archive or an image build)."""


@dataclass(frozen=True)
class SubmitOutcome:
    """Report the authoritative status and whether this request created the run.

    Attributes:
        status: Public run status with submission-only warnings.
        created: True for a new acceptance, including recovery of its lost create reply.
    """

    status: TasksetRunSubmitResponse
    created: bool


def normalize_run_caller(caller: str) -> str:
    """Keep delegation and run identity consistent for an empty development caller.

    Args:
        caller: Effective request principal ID; empty in headerless development requests.

    Returns:
        The supplied ID, or a stable non-empty development identity.
    """
    return caller or DEVELOPMENT_CALLER


async def _all[T](calls: Iterable[Coroutine[Any, Any, T]]) -> list[T]:
    """Run every call at once and return their results in order; the first failure cancels the rest."""
    try:
        async with asyncio.TaskGroup() as group:
            running = [group.create_task(call) for call in calls]
    except ExceptionGroup as failed:
        raise failed.exceptions[0]  # the error itself, so submit maps it as before
    return [task.result() for task in running]


def _unprepared(task: ResolvedTask, preparation: TaskPreparation) -> str:
    if preparation.error is not None:
        return f"{task.id}: {preparation.error.code}: {preparation.error.detail}"
    return f"{task.id}: image preparation is still pending"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp for acceptance budgets."""
    return datetime.now(timezone.utc)


class TasksetRunResolutionError(ValueError):
    """Represent an expected missing or incompatible request input during resolution."""


class IntakeUnavailableError(RuntimeError):
    """Intake failed while submit looked up the Experiment; nothing was accepted, so a retry is safe."""


class RunEvaluationError(RuntimeError):
    """The run's Intake Evaluation couldn't be created; the run wasn't accepted."""

    def __init__(self, run_id: str, reason: str) -> None:
        super().__init__(f"run {run_id}: {reason}")
        self.run_id = run_id


class RunEvaluationDeniedError(RunEvaluationError):
    """Intake refused the caller the run's Evaluation; a retry fails the same way until the caller may create it."""


class RunEvaluationMismatchError(RunEvaluationError):
    """The run's Evaluation exists with another dataset; a retry of this request fails the same way."""


async def pin_taskset_ref(entity_client: EntityClient, ref: TasksetRef, workspace: str) -> TasksetRef:
    """Resolve a taskset selector to its verified, fully qualified content digest.

    Args:
        entity_client: Caller-delegated client for stored heads and revisions.
        ref: Bare, qualified, tagged or content-pinned taskset reference.
        workspace: Submission workspace used for an unqualified reference.

    Returns:
        An immutable workspace/name#64-hex-content-digest reference.

    Raises:
        TasksetRunResolutionError: The taskset or selected revision is missing.
        RevisionContentMismatchError: Stored content fails its integrity check.
    """
    source_workspace, name, fragment = parse_subentity_ref(ref.root, workspace)
    try:
        head = await entity_client.get(TasksetEntity, name=name, workspace=source_workspace)
        revision = await get_revision(entity_client, TasksetRevisionEntity, head, fragment)
    except (NemoEntityNotFoundError, RevisionNotFoundError) as exc:
        raise TasksetRunResolutionError(str(exc)) from exc
    return TasksetRef(f"{source_workspace}/{name}#{revision.content_hash}")


@contextmanager
def _run_evaluation_errors(run_id: str, verb: str, doing: str) -> Generator[None]:
    """Map what Intake answers about run ``run_id``'s Evaluation to submit's errors; ``verb`` and ``doing`` name the call."""
    try:
        yield
    except ForeignEvaluationError as exc:
        raise RunEvaluationError(run_id, str(exc)) from exc
    except EvaluationDatasetMismatchError as exc:
        raise RunEvaluationMismatchError(run_id, str(exc)) from exc
    except PermissionDeniedError as exc:
        # Submit checked the permission just before, so it was revoked since; retrying can't help.
        raise RunEvaluationDeniedError(run_id, f"Intake refused to {verb} its Evaluation") from exc
    except NemoClientError as exc:
        raise RunEvaluationError(run_id, f"{doing} its Intake Evaluation failed: {exc}") from exc


def _never_run(write: object) -> None:
    """Take a deferred write and drop it: a dry run writes nothing."""
    del write


def _spec_notices(spec: AgentEvalSpec, policy: ResolvedHarborSandboxPolicy) -> list[str]:
    """What the resolved tasks ask for that the run does differently, as submit reports it."""
    configs = [(t.id, t.spec.config) for t in spec.tasks if isinstance(t.spec, ResolvedHarborTaskDefinition)]
    notices = [defaulted_resources_notice(configs, policy), open_book_notice(spec.target, configs)]
    return [notice for notice in notices if notice is not None]


class TasksetRunService:
    """Accept Harbor submissions and project stored runs/members into public DTOs.

    The shared request-scoped clients supply acceptance and read storage. Reads
    return persisted state without resolving sources, loading plans or inspecting Jobs.
    """

    def __init__(
        self,
        store: TasksetRunStore,
        entity_client: EntityClient,
        async_client: AsyncNemoClient,
        authorize: RequestAuthorizer,
        config: EvaluatorConfig,
        clock: Callable[[], datetime] = utc_now,
        *,
        platform: NemoHelixConfig = platform_config,
        preparer: ImagePreparer = prepare_task_images,
        task_jobs: TaskJobs | None = None,
        evaluations: RunEvaluations | None = None,
        auth_context: AuthContext | None = None,
        restricted_profiles: RestrictedProfileAccess | None = None,
    ) -> None:
        """Bind request-scoped storage, identity and budget dependencies.

        Args:
            store: Run acceptance and replay boundary.
            entity_client: Caller-delegated entity resolver.
            async_client: Caller-delegated platform client for spec resolution, image reads and Jobs checks.
            authorize: Caller-scoped source read authorizer, independent of service privileges.
            config: Operator configuration including run budgets and ``runs.harbor``.
            clock: Aware acceptance clock, invoked after resolution.
            platform: Platform configuration naming the OpenSandbox server and the default dispatcher image.
            preparer: Checks every task, then reads each one's images, before acceptance.
            task_jobs: Jobs reads for submit's checks and task trials; defaults to the Jobs service as the caller.
            evaluations: Intake operations for a run's Evaluation; defaults to Intake as the caller.
            auth_context: The caller's full principal, stored on each new run for the run controller to
                create on the caller's behalf; None with auth off.
            restricted_profiles: Whether the caller may use a sandbox profile marked restricted; the default
                refuses every restricted profile.
        """
        self._store = store
        self._entities = entity_client
        self._async_client = async_client
        self._authorizer = authorize
        self._config = config
        self._clock = clock
        self._platform = platform
        self._preparer = preparer
        self._task_jobs = task_jobs or JobsServiceTaskJobs(AsyncJobsClient.from_client(async_client))
        self._evaluations = evaluations or IntakeRunEvaluations(AsyncIntakeClient.from_client(async_client))
        self._auth_context = auth_context
        self._restricted_profiles = restricted_profiles or RestrictedProfileAccess()

    async def get(self, workspace: str, run_id: str) -> TasksetRunStatus | None:
        """Read one stored run with the progress snapshot the controller stored on it: one record read, and no
        member, plan or Jobs reads.

        Args:
            workspace: Workspace that scopes the record lookup.
            run_id: Public run name in that workspace.

        Returns:
            Stored public status with ``progress`` (None while the run has no snapshot), or None only
            when the record is absent. Storage and projection failures propagate for the route to report as errors.
        """
        run = await self._store.find(workspace, run_id)
        return to_status(run, progress=True) if run is not None else None

    async def list_runs(
        self,
        workspace: str,
        *,
        caller: str,
        active: bool = False,
        mine: bool = False,
        page: int = 1,
        page_size: int = 100,
        progress: bool = False,
    ) -> Page[TasksetRunStatus]:
        """Project one independently filtered workspace run page into public statuses.

        Args:
            workspace: Workspace containing the records.
            caller: Effective request principal, normalized as for submit.
            active: Restrict to accepted/running runs when True.
            mine: Restrict to the effective caller's runs when True.
            page: One-based page number.
            page_size: Maximum records on the requested page.
            progress: Include each run's stored progress snapshot, as getting a single run does. The page is
                still one run-list read: no members are read.

        Returns:
            Newest-first status page preserving the store's pagination and sort.
            Storage and projection failures propagate rather than producing an empty page.
        """
        result = await self._store.list_runs(
            workspace,
            caller=normalize_run_caller(caller) if mine else None,
            active=active,
            page=page,
            page_size=page_size,
        )

        return Page(
            data=[to_status(run, progress=progress) for run in result.data],
            pagination=result.pagination,
            sort=result.sort,
            filter=result.filter,
        )

    async def list_tasks(
        self,
        workspace: str,
        run_id: str,
        *,
        phase: MemberPhase | None,
        page: int,
        page_size: int,
        include_model_usage: bool = False,
    ) -> Page[TasksetRunTask] | None:
        """Project one member page only after verifying its workspace-scoped parent.

        Args:
            workspace: Workspace containing the run and its children.
            run_id: Public run name whose persisted entity ID scopes the members.
            phase: Optional member phase filter; None includes every phase.
            include_model_usage: Read the merged bundle's saved model usage as the caller.
            page: One-based page number.
            page_size: Maximum records on the requested page.

        Returns:
            Public task page preserving pagination/sort, including an empty page
            when the run has no members; None only for an absent parent. Storage
            and projection failures propagate to the route.
        """
        run = await self._store.find(workspace, run_id)
        if run is None:
            return None
        result = await self._store.list_members(run, phase=phase, page=page, page_size=page_size)
        tasks = [to_task(member) for member in result.data]
        if include_model_usage:
            await self._add_model_usage(run, tasks)
        return Page(
            data=tasks,
            pagination=result.pagination,
            sort=result.sort,
            filter=result.filter,
        )

    async def _start_agent_layers(
        self,
        spec: AgentEvalSpec,
        harbor: HarborTaskJobsConfig,
        prepared: list[PreparedHarborEnvironment],
        *,
        timeout: int,
    ) -> PlannedAgentLayers | None:
        """Start each task's agent layer for the run's agent, as the caller; None when no task can get one.

        A layer saves the run's trials their install, so nothing here fails the submit: a task that can't be given a
        layer, or a caller who may not build, leaves its trials installing the agent in setup. A new layer lives as
        long as the run may: ``timeout`` seconds.
        """
        agent = agent_layer_request(spec.target) if harbor.agent_layers else None
        if agent is None:
            return None
        # Keyed by name and digest: provenance models don't hash, and two members may name one revision. Each maps to
        # the environment image the run prepared for it (in task order): a prebuilt image's tag may have moved since.
        revisions = {
            (task.spec.provenance.entity_name, task.spec.provenance.revision_digest): environment.agent
            for task, environment in zip(spec.tasks, prepared, strict=True)
            if isinstance(task.spec, ResolvedHarborTaskDefinition) and setup_network_is_public(task.spec.config)
        }
        if restricted := sorted(
            {
                task.spec.provenance.entity_name
                for task in spec.tasks
                if isinstance(task.spec, ResolvedHarborTaskDefinition) and not setup_network_is_public(task.spec.config)
            }
        ):
            logger.info(
                "Tasks %s get no agent layer: their setup network isn't public; their trials install the agent",
                ", ".join(restricted),
            )
        limit = asyncio.Semaphore(MAX_CONCURRENT_IMAGE_PREPARATIONS)
        now = self._clock()

        async def start(revision: tuple[str, str], environment: PreparedImage) -> AgentLayer | None:
            entity_name, digest = revision
            task_workspace, _, name = entity_name.partition("/")
            jobs = JobsServiceBuildJobs(AsyncJobsClient.from_client(self._async_client), workspace=task_workspace)
            service = AgentLayerService(self._entities, jobs, builder_authorizer(self._authorizer))
            async with limit:
                try:
                    return await service.request_layer(
                        task_workspace,
                        name,
                        digest,
                        agent,
                        environment=environment,
                        ttl=timedelta(seconds=timeout),
                        now=now,
                    )
                except (
                    ImagePlanError,
                    UnsupportedTaskKindError,
                    ImageBuildForbiddenError,
                    AgentNotLayerableError,
                ) as exc:
                    logger.info("Task %s gets no agent layer; its trials install the agent: %s", entity_name, exc)
                    return None
                except Exception:
                    logger.warning(
                        "Starting task %s's agent layer failed; its trials install the agent",
                        entity_name,
                        exc_info=True,
                    )
                    return None

        layers = await _all(start(revision, environment) for revision, environment in revisions.items())
        if all(layer is None for layer in layers):
            return None
        wait = timedelta(seconds=harbor.agent_layer_wait_seconds)
        return PlannedAgentLayers(key=agent_layer_key(agent), wait_until=self._clock() + wait)

    async def _add_model_usage(self, run: TasksetRunEntity, tasks: list[TasksetRunTask]) -> None:
        accepted = [task for task in tasks if task.phase == MemberPhase.SUCCEEDED and task.bundle_ref]
        if not accepted or run.result_state != ResultState.READY:
            return
        try:
            # One record and one snapshot read per page, independent of its number of tasks.
            async with asyncio.timeout(10):
                record = await self._entities.get(AgentEvalResultEntity, name=run.name, workspace=run.workspace)
                snapshots = await load_model_usage(
                    files=AsyncFilesClient.from_client(self._async_client),
                    workspace=run.workspace,
                    bundle_ref=record.bundle_ref,
                )
            for task in accepted:
                task.model_usage = snapshots.get(str(task.task_index)) or TaskModelUsage(
                    collection_error="snapshot_unavailable"
                )
        except Exception as exc:
            logger.info("Cannot read run %s usage snapshot (%s)", run.name, type(exc).__name__)
            for task in accepted:
                task.model_usage = TaskModelUsage(
                    collection_error="timeout" if isinstance(exc, TimeoutError) else "snapshot_unavailable"
                )

    async def get_task(
        self, workspace: str, run_id: str, task_index: int, *, include_model_usage: bool = False
    ) -> TasksetRunTaskDetail | None:
        """Read one task of a run, with its trials read from its task Job on this request.

        The Job is read as the caller. If the caller can't read it, the Job no longer exists or can't be reached,
        it isn't the Job the run registered for this task, or it reported no trials, the task is returned without
        ``trials``.

        Returns:
            The task with its trials, or None when the run or that task's member doesn't exist.
        """
        run = await self._store.find(workspace, run_id)
        if run is None:
            return None

        member = await self._store.find_member(run, task_index)
        if member is None:
            return None

        task = TasksetRunTaskDetail.model_validate(to_task(member).model_dump())
        if include_model_usage:
            await self._add_model_usage(run, [task])
        if member.task_job is None:
            return task

        try:
            job = await self._task_jobs.job_details(workspace, member.task_job)
        except NemoClientError as exc:
            # Trials are display-only: a Jobs read that fails mustn't fail a read of the stored task.
            logger.info("Can't read the trials of task Job %s: %s", member.task_job, type(exc).__name__)
            return task

        # Only the Job the member registered speaks for it. The name outlives that Job once it ends and is deleted,
        # and a foreign Job may hold the name from before registration; either would show another Job's trials as
        # this task's. A member with no job_id never registered one, so no Job under its name is its own.
        if job is None or member.job_id is None or job.job_id != member.job_id:
            return task

        trials = reported_trials(job.status_details)
        if not trials:
            return task

        # Count from the list just read, so the counts agree with it instead of the controller's last copy.
        return task.model_copy(update={"trials": trials, "trial_counts": count_trials(trials)})

    async def submit(self, req: TasksetRunInput, *, workspace: str, caller: str) -> SubmitOutcome:
        """Authorize, freeze and atomically accept a run, or replay its stored status.

        Submit starts no task Jobs and no image builds: the controller starts the task Jobs, and every task's
        image must be built already. It does start the tasks' agent layers, which the tasks wait for.

        Args:
            req: Validated Kubernetes Harbor taskset submission, with its idempotency_key set (the route
                generates one when the caller omits it).
            workspace: Workspace that owns the new run and plan.
            caller: Effective principal ID used for delegation and idempotency scope.

        Returns:
            The authoritative run status and whether this request created it.

        Raises:
            TimeoutAboveMaximumError: The current operator maximum is exceeded.
            HTTPException: The caller cannot read a source.
            RestrictedSandboxProfileError: The sandbox profile is restricted and the caller wasn't granted it.
            TasksetRunResolutionError: A source is missing or incompatible.
            RunRequestConflict: The key already belongs to another logical request.
            RunEvaluationError: The run's Intake Evaluation couldn't be created; nothing was accepted.
            ValueError: ``req`` has no idempotency_key.
            Exception: Unexpected storage and integrity failures propagate.
        """
        outcome = await self._submit(req, workspace=workspace, caller=caller, dry_run=False)
        assert isinstance(outcome, SubmitOutcome)
        return outcome

    async def check(self, req: TasksetRunInput, *, workspace: str, caller: str) -> TasksetRunDryRunResponse:
        """Check a submission as submit does, and stop before each of its writes: a dry run.

        Nothing is written: no agent files snapshot, agent layer, Intake Evaluation, plan or run. Where a write
        would be refused as the caller, its permission is checked instead. Agent layers can't refuse a submit,
        so a dry run loses nothing by skipping them. A request this ``idempotency_key`` already accepted isn't
        returned, as submit would; it's checked again, with a warning that submitting returns that run.

        Args:
            req: As for :meth:`submit`.
            workspace: Workspace the run would belong to.
            caller: Effective principal ID, as for :meth:`submit`.

        Returns:
            The pinned taskset revision, the task count, and the warnings submitting would give.

        Raises:
            Exception: Whatever :meth:`submit` raises for the same request, before it would accept the run.
        """
        preview = await self._submit(req, workspace=workspace, caller=caller, dry_run=True)
        assert isinstance(preview, TasksetRunDryRunResponse)
        return preview

    async def _submit(
        self, req: TasksetRunInput, *, workspace: str, caller: str, dry_run: bool
    ) -> SubmitOutcome | TasksetRunDryRunResponse:
        """Submit, or with ``dry_run`` check: one path, so a dry run checks whatever submit checks."""
        caller = normalize_run_caller(caller)
        # These checks run before the replay lookup on purpose: a lowered timeout maximum, a removed dispatcher
        # or sandbox profile, disabled runs or revoked access refuse a retry as they would a new request.
        # How the Jobs run (images, TTL, egress, deadlines) stays frozen in the accepted plan. Run status stays
        # readable via GET.
        timeout = check_timeout(req.timeout_seconds, self._config.runs)
        harbor, policy, dispatcher_profile = await self._check_execution(req, workspace)
        await self._authorize(req, workspace)
        if req.publication is not None:
            await self._authorize_publication(workspace)
        digest = request_digest(req)
        if req.idempotency_key is None:
            raise ValueError("submit needs an idempotency_key; the route generates one when the caller omits it")
        run_id = derive_run_id(workspace, caller, req.idempotency_key)
        replay = await self._store.replay(workspace, run_id, digest)
        notices: list[str] = []
        if replay is not None:
            if not dry_run:
                return SubmitOutcome(TasksetRunSubmitResponse(**to_status(replay).model_dump()), created=False)
            notices.append(f"submitting returns run {replay.name}, which this idempotency_key already accepted")

        pinned, spec = await self._resolve(req, workspace, dry_run=dry_run)
        snapshot = agent_files_receipt(spec.target)
        acceptance_started = False
        try:
            try:
                await require_closed_book_route(spec.target, async_sdk=self._async_client, authorize=self._authorizer)
            except ValueError as exc:
                raise TasksetRunResolutionError(str(exc)) from exc
            intake = await self._resolve_publication(req, workspace, spec, taskset_ref=pinned.root)
            prepared, task_notices = await self._prepare_images(spec.tasks, policy, caller=caller)
            if dry_run:
                # Below, only the Evaluation's create-or-adopt checks more than a write would, so a dry run reads
                # what it would find and stops here. A replay returns the accepted run before any of it.
                await self._authorize_plan(workspace, run_id)
                if intake is not None and replay is None:
                    await self._check_run_evaluation(workspace, run_id, intake)
                active = await self._duplicate_warnings(workspace, pinned.root, run_id, caller)
                return TasksetRunDryRunResponse(
                    taskset=pinned.root,
                    task_count=len(spec.tasks),
                    warnings=[*notices, *active, *task_notices, *_spec_notices(spec, policy)],
                )
            # The run's members wait in image_preparing for their layers, while the ones not ready yet are built.
            agent_layers = await self._start_agent_layers(spec, harbor, prepared, timeout=timeout)
            plan = TasksetRunPlan(
                run_id=run_id,
                workspace=workspace,
                submitted_by=caller,
                taskset_ref=pinned.root,
                spec=spec,
                max_concurrent_task_jobs=req.execution.max_concurrent_task_jobs,
                sandbox_policy=policy,
                dispatcher_image=harbor.dispatcher_image or self._default_dispatcher_image(),
                dispatcher_profile=dispatcher_profile,
                task_environments=prepared,
                intake=intake,
                gateway_url_override=platform_gateway_url_override(),
                agent_layers=agent_layers,
            )
            # Before accept, so every stored run has its Evaluation. An accept that fails after this leaves the
            # Evaluation behind; a retry with the same idempotency_key derives the same run id and adopts it.
            notices += await self._ensure_run_evaluation(plan) if intake is not None else []
            notices += task_notices
            # Until its first task gets a slot, the run's deadlines count the queue timeout from acceptance; the
            # run controller restarts them from that slot with the execution budget (TasksetRunStore.start).
            runs = self._config.runs
            accepted_at = self._clock()
            execution, finalization = resolve_deadlines(
                accepted_at, runs.queue_timeout_seconds, runs.finalization_grace_seconds
            )
            acceptance = RunAcceptance(
                plan=plan,
                frozen_tasks_digest=sha256(snapshot_bytes(plan.spec)).hexdigest(),
                idempotency_key=req.idempotency_key,
                request_digest=digest,
                accepted_at=accepted_at,
                timeout_seconds=timeout,
                execution_deadline_at=execution,
                finalization_deadline_at=finalization,
                discard_on_loss=(snapshot,) if snapshot is not None else (),
                auth_context=self._auth_context,
            )
            acceptance_started = True
            result = await self._store.accept(acceptance)
        except RunRequestConflict:
            # The store already discarded the resources belonging to a proven loser.
            raise
        except Exception as exc:
            if snapshot is not None and (not acceptance_started or isinstance(exc, PlanStorageError)):
                await delete_fileset_ref(self._store.files_client, snapshot.ref, fileset_id=snapshot.fileset_id)
            # Even a subsequent absent lookup cannot prove a create did not commit.
            raise

        run = result.run
        warnings = (
            await self._duplicate_warnings(run.workspace, run.taskset_ref, run.name, caller) if result.created else []
        )
        status = TasksetRunSubmitResponse(
            **to_status(run).model_dump(), warnings=[*warnings, *notices, *_spec_notices(spec, policy)]
        )
        return SubmitOutcome(status, created=result.created)

    def _default_dispatcher_image(self) -> str:
        """The platform's nhx-tasks image: the dispatcher a run gets when ``runs.harbor`` doesn't pin one."""
        return get_qualified_image("nhx-tasks", tag=self._platform.image_tag, registry=self._platform.image_registry)

    async def _check_execution(
        self, req: TasksetRunInput, workspace: str
    ) -> tuple[HarborTaskJobsConfig, ResolvedHarborSandboxPolicy, str]:
        """Check the deployment can run the request's execution settings; freeze its sandbox and dispatcher profiles.

        The sandbox profile is frozen with the request's resource overrides. A profile the operator marked
        restricted needs the caller's permission in ``workspace``, whether the request named it or it is the
        default; so does a request that adds its own ``egress_allow`` hosts, on any profile. An omitted
        dispatcher profile is the operator's first ``dispatcher_profiles`` entry.

        Raises:
            TasksetRunResolutionError: Runs are off, the profile or dispatcher profile can't be used, or a
                resource override exceeds the profile's ceilings.
            RestrictedSandboxProfileError: The profile is restricted and the caller may not use it; always,
                with authentication off.
        """
        harbor = self._config.runs.harbor
        if harbor is None:
            raise TasksetRunResolutionError("Kubernetes taskset runs aren't configured in this deployment")
        try:
            policy = resolve_sandbox_policy(harbor, self._platform, req.execution.sandbox)
        except SandboxPolicyError as exc:
            raise TasksetRunResolutionError(str(exc)) from exc
        if policy.restricted:
            await self._restricted_profiles.require(policy.profile, workspace)
        if policy.request_egress_allow:
            await self._restricted_profiles.require_request_egress(workspace)
        profile = req.execution.dispatcher_profile or harbor.dispatcher_profiles[0]
        if profile not in harbor.dispatcher_profiles:
            allowed = ", ".join(harbor.dispatcher_profiles)
            raise TasksetRunResolutionError(f"dispatcher_profile {profile!r} isn't allowed; use one of: {allowed}")
        if await self._task_jobs.is_subprocess_profile(profile):
            raise TasksetRunResolutionError(
                f"dispatcher_profile {profile!r} runs as a host subprocess; task Jobs need a Kubernetes profile"
            )
        return harbor, policy, profile

    async def _prepare_images(
        self,
        tasks: list[ResolvedTask],
        policy: ResolvedHarborSandboxPolicy,
        *,
        caller: str,
    ) -> tuple[list[PreparedHarborEnvironment], list[str]]:
        """Each task's prepared images, in task order, and the checks' notices, each prefixed with its task's id.

        Every task is checked before any task's builds are read. Up to ``MAX_CONCURRENT_IMAGE_PREPARATIONS`` run
        at once, so submit time doesn't grow task by task. All or nothing: an exception from any task cancels the others and fails the submit.

        Raises:
            TasksetRunResolutionError: Some task has no images; the message names each one and why.
        """
        clients = PreparationClients(
            client=self._async_client,
            files=self._store.files_client,
            image_builds=self._image_builds,
        )
        limit = asyncio.Semaphore(MAX_CONCURRENT_IMAGE_PREPARATIONS)

        async def check(task: ResolvedTask) -> PreparationCheck:
            async with limit:
                return await self._preparer.check(task, policy=policy, clients=clients)

        async def prepare(task: ResolvedTask) -> TaskPreparation:
            async with limit:
                return await self._preparer(
                    task, None, policy=policy, caller=caller, clients=clients, deadline=self._clock()
                )

        checks = await _all(check(task) for task in tasks)
        rejected = [
            f"{task.id}: {result.error.code}: {result.error.detail}"
            for task, result in zip(tasks, checks, strict=True)
            if result.error is not None
        ]
        if rejected:
            raise TasksetRunResolutionError(f"tasks without images: {'; '.join(rejected)}")
        notices = [
            f"{task.id}: {notice}" for task, result in zip(tasks, checks, strict=True) for notice in result.notices
        ]
        preparations = await _all(prepare(task) for task in tasks)
        rejected = [_unprepared(task, p) for task, p in zip(tasks, preparations, strict=True) if p.environment is None]
        if rejected:
            raise TasksetRunResolutionError(f"tasks without images: {'; '.join(rejected)}")
        return [p.environment for p in preparations if p.environment is not None], notices

    def _image_builds(self, workspace: str) -> ImageBuildService:
        """The image build service for tasks in ``workspace``; the preparer only reads builds through it."""
        jobs = JobsServiceBuildJobs(AsyncJobsClient.from_client(self._async_client), workspace=workspace)
        return ImageBuildService(self._entities, jobs, builder_authorizer(self._authorizer))

    async def _resolve_publication(
        self, req: TasksetRunInput, workspace: str, spec: AgentEvalSpec, *, taskset_ref: str
    ) -> RunIntakePublication | None:
        """Resolve ``publication.intake`` for the plan: the Experiment's id, the agent and the dataset.

        The dataset defaults to the pinned taskset: its name, and its content digest as the version.

        Raises:
            TasksetRunResolutionError: The Experiment doesn't exist, or no agent name can be derived.
            HTTPException: 403 when the caller can't read the Experiment.
            IntakeUnavailableError: Any other Intake failure; a retry is safe.
        """
        if req.publication is None:
            return None
        requested = req.publication.intake
        unreadable = f"you can't read Intake Experiment {workspace}/{requested.experiment}"
        # The lookup below runs as the evals service, so check the caller's own read first.
        try:
            await self._authorizer(
                "GET",
                f"/apis/intake/v2/workspaces/{quote(workspace, safe='')}"
                f"/experiments/{quote(requested.experiment, safe='')}",
            )
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            raise HTTPException(status_code=403, detail=unreadable) from exc
        try:
            experiment_id = await self._evaluations.experiment_id(workspace, requested.experiment)
        except (AuthenticationError, PermissionDeniedError) as exc:
            raise HTTPException(status_code=403, detail=unreadable) from exc
        except NemoClientError as exc:
            raise IntakeUnavailableError(
                f"looking up Intake Experiment {workspace}/{requested.experiment} failed ({type(exc).__name__}); "
                "nothing was accepted, retry the submit"
            ) from exc
        if experiment_id is None:
            raise TasksetRunResolutionError(
                f"Intake Experiment {workspace}/{requested.experiment} doesn't exist; create it first "
                f"(nemo experiments create {requested.experiment} --workspace {workspace})"
            )
        taskset_name, _, taskset_digest = taskset_ref.partition("#")
        agent_name = requested.agent_name or target_agent_identity(spec.target)[0]
        if not agent_name:
            raise TasksetRunResolutionError(
                "publication.intake.agent_name is required: the Harbor target names no agent to derive it from"
            )
        return RunIntakePublication(
            experiment=requested.experiment,
            experiment_id=experiment_id,
            agent_name=agent_name,
            dataset_name=requested.dataset_name or taskset_name,
            dataset_version=requested.dataset_version or taskset_digest,
        )

    async def _authorize_publication(self, workspace: str) -> None:
        """Check, before accepting, that the caller may create the run's Intake Evaluation.

        A run that asked to be published shouldn't start unpublished. This runs before the replay lookup too,
        so a caller who has since lost the permission gets the 403 instead of their existing run.

        Raises:
            HTTPException: 403 when the caller may not create Intake Evaluations in ``workspace``.
        """
        try:
            await self._authorizer("POST", f"/apis/intake/v2/workspaces/{quote(workspace, safe='')}/evaluations")
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            raise HTTPException(
                status_code=403, detail=f"you may not create Intake Evaluations in workspace {workspace}"
            ) from exc

    async def _ensure_run_evaluation(self, plan: TasksetRunPlan) -> list[str]:
        """Create (or adopt) the run's Intake Evaluation before the run is accepted.

        Returns:
            Notices for the submit response.

        Raises:
            RunEvaluationDeniedError: Intake refused the caller the Evaluation. Nothing was accepted.
            RunEvaluationMismatchError: The run's Evaluation exists with another dataset. Nothing was accepted.
            RunEvaluationError: The Evaluation isn't the run's, or Intake failed to create it. Nothing was
                accepted; a retry with the same idempotency_key adopts an Evaluation this attempt created.
        """
        assert plan.intake is not None
        with _run_evaluation_errors(plan.run_id, "create", "creating"):
            await ensure_run_evaluation(self._evaluations, plan.workspace, plan.run_id, plan)
        return [f"Intake: Evaluation {plan.run_id} in Experiment {plan.intake.experiment}"]

    async def _check_run_evaluation(self, workspace: str, run_id: str, intake: RunIntakePublication) -> None:
        """Refuse a dry run that :meth:`_ensure_run_evaluation` would refuse on submit, creating nothing.

        Raises:
            RunEvaluationDeniedError: Intake refused the caller the Evaluation.
            RunEvaluationMismatchError: The run's Evaluation exists with another dataset.
            RunEvaluationError: The Evaluation isn't the run's, or Intake failed to read it.
        """
        with _run_evaluation_errors(run_id, "read", "reading"):
            await check_run_evaluation(self._evaluations, workspace, run_id, intake)

    async def _resolve(
        self, req: TasksetRunInput, workspace: str, *, dry_run: bool = False
    ) -> tuple[TasksetRef, AgentEvalSpec]:
        """Pin before resolving so a concurrent publication cannot replace task members.

        Args:
            req: Request whose logical digest has already been computed.
            workspace: Default workspace for unqualified inputs.
            dry_run: Defer resolution's writes, a registered agent's files snapshot, and never run them.

        Returns:
            Verified taskset digest reference and existing resolved evaluation spec.

        Raises:
            TasksetRunResolutionError: Resolution rejects a missing or incompatible input.
            HTTPException: Registered agent resolution reports a denied read.
            Exception: Integrity and service failures propagate unchanged.
        """
        assert isinstance(req.spec.tasks, TasksetRef)
        pinned = await pin_taskset_ref(self._entities, req.spec.tasks, workspace)
        input_spec = req.spec.model_copy(deep=True, update={"tasks": pinned})
        try:
            spec = await AgentEvalJob.to_spec(
                input_spec,
                workspace=workspace,
                entity_client=self._entities,
                async_sdk=self._async_client,
                is_local=False,
                for_taskset_run=True,
                # The resolver reads with service credentials; check each nested source as the caller first.
                authorize=remember_allowed(self._authorizer),
                defer=_never_run if dry_run else None,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ValueError, NemoEntityNotFoundError, RevisionNotFoundError) as exc:
            raise TasksetRunResolutionError(str(exc)) from exc
        if not isinstance(spec, AgentEvalSpec):
            raise TypeError("AgentEvalJob.to_spec returned an unexpected spec type")
        return pinned, spec

    async def _duplicate_warnings(self, workspace: str, taskset_ref: str, run_id: str, caller: str) -> list[str]:
        """Find advisory overlaps without allowing a lookup failure to undo acceptance.

        Args:
            workspace: Workspace of the run.
            taskset_ref: The run's pinned taskset revision.
            run_id: The run, which isn't reported as overlapping itself.
            caller: Normalized creator identity used by the run store's filter.

        Returns:
            Notices for other accepted/running runs on the same revision, or an empty
            list when lookup fails. Ordinary failures are logged.
        """
        try:
            active = await self._store.list_active(workspace, caller, taskset_ref)
            return [f"{other.name} is already running {taskset_ref}" for other in active if other.name != run_id]
        except Exception:
            logger.warning("Failed to look up overlapping taskset runs for %s", run_id, exc_info=True)
            return []

    async def _authorize_plan(self, workspace: str, run_id: str) -> None:
        """Check the caller may store the run's plan, as submit does with the caller's client.

        Only a dry run calls this: it stores no plan, so the write's own check never runs.
        """
        filesets = f"/apis/files/v2/workspaces/{quote(workspace, safe='')}/filesets"
        await self._authorizer("POST", filesets)
        # One representative plan FileSet: the platform authorizes file writes per workspace collection.
        await self._authorizer("PUT", f"{filesets}/{quote(run_id, safe='')}-plan/-/plan.json")

    async def _authorize(self, req: TasksetRunInput, workspace: str) -> None:
        """Check source reads using the caller's grants before service-backed resolution.

        Args:
            req: Validated Harbor taskset request.
            workspace: Submission workspace for unqualified source references.

        Returns:
            None after the taskset and any registered agent are authorized. Member tasks, metrics and
            metric models are checked as the caller during resolution, before each one is read.

        Raises:
            HTTPException: A caller cannot read a referenced source.
        """
        assert isinstance(req.spec.tasks, TasksetRef)
        source_workspace, name, _ = parse_subentity_ref(req.spec.tasks.root, workspace)
        await self._authorizer(
            "GET", f"/apis/evals/v2/workspaces/{quote(source_workspace, safe='')}/tasksets/{quote(name, safe='')}"
        )
        source = registered_agent_source(req.spec.target)
        if source is not None:
            agent_workspace, name, _ = parse_subentity_ref(source.agent.root, workspace)
            await self._authorizer(
                "GET", f"/apis/agents/v2/workspaces/{quote(agent_workspace, safe='')}/agents/{quote(name, safe='')}"
            )
