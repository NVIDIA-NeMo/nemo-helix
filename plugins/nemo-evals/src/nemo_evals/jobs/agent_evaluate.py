# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""SDK-backed agent-evaluation job for the evals plugin.

Runs :class:`AgentEvaluator` over a set of tasks against a Model/Agent endpoint
or an agent runner (e.g. a Fabric harness), producing an ``AgentEvalResult`` (trials +
per-trial scores + summary). The row-based counterpart is
:class:`~nemo_evals.jobs.evaluate.EvaluateJob`.

Per-task metrics may be given inline or as references to stored metrics;
references are resolved into inline metrics during ``to_spec`` via the shared
:mod:`nemo_evals.jobs.metric_resolution` helper. The full result bundle (trials +
scores + summary) is persisted as job artifacts, and a concise, queryable result entity
is written via :func:`~nemo_evals.jobs.result_persistence.persist_agent_eval_result`.
"""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol

import nemo_evals.agent_seeds  # noqa: F401 - registers the platform 'fileset' workspace-seed handler
from nemo_agents_plugin.jobs.gateway_proxy import (
    platform_auth_proxy,
    rewrite_fabric_gateway_models,
    routes_fabric_inference_through_gateway,
)
from nemo_evals.api.schemas import TaskRef, TasksetRef
from nemo_evals.config import EvaluatorConfig, get_config
from nemo_evals.gateway.middleware.closed_book import MIDDLEWARE_NAME as CLOSED_BOOK_MIDDLEWARE
from nemo_evals.gateway.policy import ModelAccess, ModelPolicy
from nemo_evals.harbor.resolution import map_with_limited_concurrency
from nemo_evals.harbor.trial_credentials import TrialCredentialIssuer, gateway_job_scope
from nemo_evals.harbor.trial_progress import TrialProgressReporter
from nemo_evals.job_grants import ResultPublishGrant, ResultType, encode
from nemo_evals.jobs.agent_compiler import (
    _compile_agent_eval_cpu_job,
    _secret_refs,
    compile_agent_eval_job,
)
from nemo_evals.jobs.agent_files_snapshot import discard_registered_agent_files
from nemo_evals.jobs.agent_spec import (
    AgentEvalInputSpec,
    AgentEvalOutputSpec,
    AgentEvalSpec,
    AgentEvalTaskInput,
    AgentTarget,
    FabricRunnerTarget,
    FilesetTaskSource,
    FrozenTasksRef,
    GymRunnerTarget,
    HarborBuiltinAgentSource,
    HarborRunnerTarget,
    ModelTarget,
    RegisteredAgentSource,
    Target,
    agent_files,
    agent_files_receipt,
    registered_agent_config,
    validate_task_collection,
)
from nemo_evals.jobs.attempt_tasks import (
    authorize_frozen_tasks_write,
    discard_frozen_tasks_file,
    freeze_tasks_in_file,
    load_attempt_tasks,
)
from nemo_evals.jobs.environment_stage import ENVIRONMENT_STORAGE_DIR
from nemo_evals.jobs.fileset_tasks import authorize_snapshot_publish, load_task_inputs, publish_snapshot
from nemo_evals.jobs.gateway_models import (
    TrialRoute,
    add_gateway_key_placeholder,
    agent_gateway_origin,
    calls_only_gateway_models,
    check_gateway_model,
    check_trial_route,
    closed_book_run,
    fabric_gateway_key_envs,
    fabric_gateway_models,
    fabric_gateway_route,
    gateway_model_id,
    point_agent_at_gateway_model,
    rebase_registered_agent_config,
    require_closed_book_route,
    sandbox_agent_channel,
    trust_the_gateway_ca,
)
from nemo_evals.jobs.gym_sandbox import (
    SandboxUnavailableError,
    has_staged_environment,
    require_fileset_environment_sandboxed,
    require_fileset_sandbox_storage_identity,
)
from nemo_evals.jobs.gym_submission import gym_runtime_target, prepare_gym_submission
from nemo_evals.jobs.harbor_agent_skills import (
    require_tasks_take_run_skills,
    resolve_harbor_agent_skills,
    take_harbor_agent_skills_snapshot,
)
from nemo_evals.jobs.kinds.registry import KIND_ADAPTERS, get_adapter
from nemo_evals.jobs.kinds.types import PrepareContext, SubmitContext, TaskKindAdapter
from nemo_evals.jobs.metric_resolution import calls_platform_agent_route, gateway_models_as_job
from nemo_evals.jobs.publication import eval_session_headers, publish_agent_eval_result, tagging_run_id
from nemo_evals.jobs.registered_agent_cleanup import discard_snapshot_sync
from nemo_evals.jobs.registered_agent_resolution import (
    expand_mcp_secret_env,
    has_pending_files_snapshot,
    resolve_registered_agent,
    take_registered_agent_files_snapshot,
    upgrade_registered_agent_config,
)
from nemo_evals.jobs.result_persistence import persist_agent_eval_result
from nemo_evals.jobs.run_outcome import (
    PUBLICATION_STATUS_KEY,
    STATUS_DETAILS_KEY,
    agent_eval_outcome,
    report_run_outcome,
    report_status_details,
    status_details_writer,
)
from nemo_evals.jobs.secret_env import JobEnvSecretSource, build_task_environment
from nemo_evals.jobs.token_usage import capture_agent_evaluation_usage, capture_evaluator_request_logs
from nemo_evals.jobs.trial_counter import GymTrialCounter, TrialCounter
from nemo_evals.jobs.utils import async_client_from_sync_client, require_platform_client
from nemo_evals.source_authorization import SourceReadAuthorizer
from nemo_evals.task_refs import (
    groupby_kind,
    load_tasks,
    snapshot_task,
    validate_execution_support,
    validate_scoring,
)
from nemo_evals.taskset_runs.identifiers import is_run_name
from nemo_evals.taskset_runs.plan_storage import PlanStoragePermissionDeniedError
from nemo_helix_plugin.client.adapter import AsyncHelixClient, client_from_platform
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import (
    InternalServerError,
    NemoResponseValidationError,
    NemoTransportError,
)
from nemo_helix_plugin.entities import EntityClient
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.job import NemoJob
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.api_factory import (
    CPUExecutionProviderSpec,
    DeferredWrite,
    DeferWrite,
    HelixJobSpec,
    SubprocessExecutionProviderSpec,
)
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError, HelixJobDependencyUnavailableError
from nemo_helix_plugin.jobs.execution_profiles import (
    KubernetesJobExecutionProfile,
    SubprocessJobExecutionProfile,
    VolcanoJobExecutionProfile,
)
from nemo_helix_plugin.jobs.spec import BaseExecutionProfile
from nemo_helix_plugin.jobs.types import StoredJobSpec
from nhx_evals_sdk.agent_eval.progress import TrialProgressListener
from nhx_evals_sdk.agent_eval.results import AgentEvalResult
from nhx_evals_sdk.agent_eval.runtimes.fabric.runtime import FabricAgentRuntime
from nhx_evals_sdk.agent_eval.runtimes.gym.progress import RolloutProgress
from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import HarborAgentTaskRunner, HarborJobScope, HarborRuntimeConfig
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig, AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import AgentEvalTarget, AgentEvalTrial, TrialHeaders
from nhx_evals_sdk.values import AgentBase, Model, ModelRef, RunConfigOnline, RunConfigOnlineModel
from pydantic import BaseModel, JsonValue

logger = logging.getLogger(__name__)

#: Job-result artifact names + the on-disk bundle directory.
DEFAULT_RESULT_NAME = "agent-eval-results"
SUMMARY_RESULT_NAME = "summary"
AGENT_BUNDLE_DIR = "agent-eval"
SUMMARY_FILE_NAME = "summary.json"

# Shared tail for every Harbor backend-compatibility rejection
_HARBOR_BACKEND_REQUIREMENT = (
    "Harbor targets currently require the subprocess backend with access to the host Docker daemon."
)
_SUBPROCESS_PROVIDER: Literal["subprocess"] = "subprocess"


def _harbor_backend_error(reason: str) -> HelixJobCompilationError:
    """A Harbor backend rejection: the specific cause followed by the shared requirement."""
    return HelixJobCompilationError(f"{reason} {_HARBOR_BACKEND_REQUIREMENT}")


def _colocated_gym_profile(target: GymRunnerTarget, config: EvaluatorConfig, *, profile: str | None) -> str | None:
    """The configured Gym profile for a colocated job submitted without one, else ``None``."""
    if profile is not None or config.gym_job_executor_profile == "default":
        return None
    if has_staged_environment(target) or config.sandboxed_gym_for_profile(None):
        return None
    return config.gym_job_executor_profile


def _profile_dependency_unavailable(profile: str) -> HelixJobDependencyUnavailableError:
    """A retryable failure while resolving an execution profile."""
    return HelixJobDependencyUnavailableError(
        f"Unable to resolve execution profile '{profile}': the Jobs service is temporarily unavailable. "
        "Retry the submission."
    )


#: Identity headers forwarded from the job's platform SDK to online inference so a platform-routed
#: target authenticates as the job's principal (``get_task_nemo_client`` emits these). An explicit allowlist
#: — not an ``X-NHX-*`` prefix match — so trace/metadata headers the SDK may add later never leak to
#: a third-party model/agent endpoint. ``X-NHX-Principal-Id`` is the header the PDP authorizes on
#: (verified against an auth-enabled platform); the rest carry the delegated on-behalf-of identity.
_FORWARDED_IDENTITY_HEADERS = frozenset(
    {
        "X-NHX-Principal-Id",
        "X-NHX-Actor-Account-Id",
        "X-NHX-Actor-Aliases",
        "X-NHX-Principal-Email",
        "X-NHX-Principal-Groups",
        "X-NHX-Principal-On-Behalf-Of",
        "X-NHX-Principal-On-Behalf-Of-Email",
        "X-NHX-Principal-On-Behalf-Of-Groups",
        "X-NHX-Internal",
        "X-NHX-Subject-Account-Id",
        "X-NHX-Subject-Aliases",
        "X-NHX-Scopes",
    }
)


class _AgentEvaluationRunner(Protocol):
    """The part of the SDK's ``AgentEvaluator`` a job drives, which loads openai on import."""

    default_headers: dict[str, str] | None

    def run_sync(
        self,
        *,
        tasks: Sequence[AgentEvalTask],
        trials: Sequence[AgentEvalTrial] | None = None,
        target: AgentEvalTarget | None = None,
        config: AgentEvalRunConfig | None = None,
    ) -> AgentEvalResult: ...


@dataclass(frozen=True)
class AgentEvalResultFiles:
    """Filesystem layout for a persisted agent-eval bundle."""

    bundle_dir: Path
    summary: Path


def _require_fabric_env_secrets_resolved(target: FabricRunnerTarget) -> None:
    """Check the service resolved every ``env_secrets`` entry into this job's environment."""
    missing = sorted(name for name in target.env_secrets if name not in os.environ)
    if missing:
        raise ValueError(
            f"`env_secrets` entries {missing} were not resolved into this job's environment, so the Fabric "
            "harness cannot read them."
        )


def _staged_agent_files(target: FabricRunnerTarget | HarborRunnerTarget, ctx: JobContext) -> Path | None:
    """Where the preceding staging step put the agent's files, once it is verified present.

    A registered agent's Ethos files, or the skills a run gives a built-in Harbor agent.
    """
    fileset = agent_files(target)
    if fileset is None:
        return None
    staged = ctx.storage.persistent / ENVIRONMENT_STORAGE_DIR
    if not staged.is_dir():
        raise ValueError(
            f"agent files {fileset.root!r} were not staged at {staged}; the stage-environment "
            "step did not run or did not complete"
        )
    return staged


async def _discard_resolved_agent_files(target: object, async_sdk: AsyncHelixClient | None) -> None:
    """Delete the agent files snapshot resolution took, for a submission that creates no job."""
    snapshot = (
        agent_files_receipt(target)
        if isinstance(target, (FabricRunnerTarget, HarborRunnerTarget, GymRunnerTarget))
        else None
    )
    if snapshot is not None and async_sdk is not None:
        await discard_registered_agent_files(client_from_platform(async_sdk, AsyncFilesClient), snapshot)


class _AgentEvalJobBase(NemoJob):
    """Run agent evaluation (``AgentEvaluator``) over tasks against a Model/Agent endpoint or runner."""

    name: ClassVar[str] = "agent-evaluate"
    description: ClassVar[str] = "Run agent evaluation over tasks against a model, agent, or runner."
    container: ClassVar[str] = "cpu-tasks"
    input_spec_schema: ClassVar[type[BaseModel] | None] = AgentEvalInputSpec
    spec_schema: ClassVar[type[BaseModel] | None] = AgentEvalSpec
    #: What replies show: the job's settings, its task count and the file that holds its tasks, kept out of the
    #: record (see :meth:`store_spec`). A job keeps the definition it was accepted with, so its spec can't be
    #: replaced; a changed evaluation is a new job.
    stored_spec_schema: ClassVar[type[BaseModel] | None] = AgentEvalOutputSpec
    job_collection_path: ClassVar[str | None] = "/agent-evaluate/jobs"

    adapters: ClassVar[Mapping[str, TaskKindAdapter]] = KIND_ADAPTERS
    #: Delete a registered agent's files snapshot after a successful run. A taskset run's task Jobs
    #: share one snapshot, so they keep it. TODO(M4 story 8): the run controller deletes it.
    discard_agent_files: ClassVar[bool] = True
    #: Record the job ID and durations after publishing. Taskset jobs share one Evaluation,
    #: so only the run controller updates its metadata.
    record_publication_durations: ClassVar[bool] = True

    @classmethod
    def service_attributes(cls, spec: BaseModel, *, workspace: str, job_name: str | None) -> dict[str, JsonValue]:
        """The grant that lets the Job publish its own agent-eval record (see :mod:`nemo_evals.job_grants`)."""
        del spec, workspace, job_name
        return encode(ResultPublishGrant(result_type=ResultType.AGENT_EVAL))

    @classmethod
    async def to_spec(
        cls,
        input_spec: BaseModel,
        *,
        workspace: str,
        entity_client: object,
        async_sdk: AsyncHelixClient | None,
        is_local: bool,
        authorize: SourceReadAuthorizer | None = None,
        defer: DeferWrite | None = None,
        for_taskset_run: bool = False,
    ) -> BaseModel:
        """Resolve each task's metric references into inline metrics for the canonical spec.

        ``authorize``, when set, checks each stored task, metric and model as the caller before it is read.
        ``defer``, when set, receives the submission's writes: the agent's files snapshot (a registered
        agent's Ethos files, or a built-in Harbor agent's skills), then a FileSet source's snapshot
        publication. The job route runs them only once compilation has also passed, and a dry run never
        does. Without it they run here, after every check. Either way, the caller's permission for them
        is checked with every other check. Only a standalone remote job stores a separate tasks file.
        With ``for_taskset_run``, the run service checks storage of the plan that holds the tasks.
        """
        submit_spec = (
            input_spec.model_copy(deep=True)
            if isinstance(input_spec, AgentEvalInputSpec)
            else AgentEvalInputSpec.model_validate_json(input_spec.model_dump_json())
        )
        ctx = SubmitContext(
            workspace=workspace,
            entity_client=entity_client if isinstance(entity_client, EntityClient) else None,
            async_client=async_sdk,
            adapters=cls.adapters,
            authorize=authorize,
        )
        # A FileSet source becomes ordinary inline tasks here, so every check below covers its rows
        # before a snapshot (the only write) is published at the very end.
        fileset_source: FilesetTaskSource | None = None
        file_inputs: list[AgentEvalTaskInput] = []
        source_sha256 = ""
        selection: TasksetRef | Sequence[AgentEvalTaskInput] | Sequence[TaskRef]
        if isinstance(submit_spec.tasks, FilesetTaskSource):
            fileset_source = submit_spec.tasks
            source_sha256, file_inputs = await load_task_inputs(
                fileset_source,
                workspace=workspace,
                async_client=require_platform_client(async_sdk, "reading a FileSet task source"),
                authorize=authorize,
            )
            selection = file_inputs
        else:
            selection = submit_spec.tasks
        loaded_tasks = await load_tasks(selection, ctx)
        resolved_tasks = await map_with_limited_concurrency(lambda task: snapshot_task(task, ctx), loaded_tasks)
        validate_task_collection(resolved_tasks)
        # With ``defer``, the agent's files are only named here: the route snapshots them once compilation has
        # passed too, and a dry run never does.
        target = await resolve_registered_agent(
            submit_spec.target,
            workspace=workspace,
            async_sdk=async_sdk,
            authorize=authorize,
            snapshot_files=defer is None,
        )
        require_tasks_take_run_skills(target, resolved_tasks)
        target = await resolve_harbor_agent_skills(
            target,
            workspace=workspace,
            async_sdk=async_sdk,
            authorize=authorize,
            snapshot_files=defer is None,
        )
        writes: list[DeferredWrite] = []
        try:
            await check_gateway_model(target, async_sdk=async_sdk, authorize=authorize)
            await require_closed_book_route(target, async_sdk=async_sdk, authorize=authorize)
            validate_execution_support(resolved_tasks, target=target, adapters=ctx.adapters)
            if isinstance(target, GymRunnerTarget):
                target = await prepare_gym_submission(resolved_tasks, target, ctx)
            validate_scoring(resolved_tasks, target=target, trials=submit_spec.trials, adapters=ctx.adapters)
            spec = AgentEvalSpec(
                tasks=resolved_tasks, target=target, **submit_spec.model_dump(exclude={"tasks", "target"})
            )
            add_gateway_key_placeholder(build_task_environment(_secret_refs(spec)), spec.target)

            # Only a snapshot this resolution named: a stored legacy source also has files and no ID, but its
            # snapshot exists. Submission refuses a target that carries files, so that's defense in depth.
            if has_pending_files_snapshot(spec.target) and not has_pending_files_snapshot(submit_spec.target):

                async def snapshot_agent_files(canonical: BaseModel) -> BaseModel:
                    assert isinstance(canonical, AgentEvalSpec)
                    taken = await take_registered_agent_files_snapshot(canonical.target, async_sdk=async_sdk)
                    taken = await take_harbor_agent_skills_snapshot(taken, async_sdk=async_sdk)
                    return canonical.model_copy(update={"target": taken})

                writes.append(snapshot_agent_files)
            if fileset_source is not None and fileset_source.snapshot is not None:
                source = fileset_source
                # Checked now, so a dry run, which defers the publish and never runs it, is refused as well.
                await authorize_snapshot_publish(source, file_inputs, workspace=workspace, authorize=authorize)

                async def publish(canonical: BaseModel) -> BaseModel:
                    # Writes run after every check; this one runs last.
                    assert isinstance(canonical, AgentEvalSpec)
                    try:
                        pinned = await publish_snapshot(
                            source,
                            file_inputs,
                            canonical.tasks,
                            source_sha256=source_sha256,
                            workspace=workspace,
                            async_client=require_platform_client(async_sdk, "publishing a FileSet task snapshot"),
                        )
                    except Exception:
                        # The route undoes no earlier write, so this one deletes the agent's files snapshot.
                        await _discard_resolved_agent_files(canonical.target, async_sdk)
                        raise
                    return canonical.model_copy(update={"tasks": pinned})

                writes.append(publish)
            if not is_local and not for_taskset_run:
                # Check store_spec's writes with the caller's scopes before any snapshot, even on a dry run.
                await authorize_frozen_tasks_write(authorize, workspace=workspace)
            if defer is not None:
                for write in writes:
                    defer(write)
                return spec
        except Exception:
            # Resolution may have snapshotted the agent's files; a submission that fails after that owns no job
            # to clean the snapshot up, so it goes here.
            await _discard_resolved_agent_files(target, async_sdk)
            raise
        stored: BaseModel = spec
        for write in writes:
            stored = await write(stored)
        return stored

    @classmethod
    async def store_spec(
        cls,
        spec: BaseModel,
        *,
        workspace: str,
        job_name: str | None,
        async_sdk: AsyncNemoClient,
    ) -> StoredJobSpec:
        """Keep the job's resolved tasks and trials in a file, so its record doesn't grow with them.

        The job stores its settings, its task count and the file, ``tasks.json`` in a new fileset with a random name
        (:func:`~nemo_evals.jobs.attempt_tasks.freeze_tasks_in_file`). Its replies show that file. The worker
        deletes the fileset once the job succeeds; a job that fails or is cancelled keeps it.

        The returned ``discard``, which the route calls when the job is refused, deletes that fileset and the
        registered agent's files snapshot resolution took, since no job will own either.
        """
        assert isinstance(spec, AgentEvalSpec)
        try:
            stored = await freeze_tasks_in_file(spec, workspace=workspace, job_name=job_name, async_client=async_sdk)
        except Exception as exc:
            # As in ``compile``: a submission that fails here creates no job to own the agent's files snapshot.
            await _discard_resolved_agent_files(spec.target, async_sdk)
            if isinstance(exc, PlanStoragePermissionDeniedError):
                raise PermissionError(str(exc)) from exc
            raise
        discard_tasks_file = stored.discard

        async def discard() -> None:
            try:
                if discard_tasks_file is not None:
                    await discard_tasks_file()
            finally:
                await _discard_resolved_agent_files(spec.target, async_sdk)

        return StoredJobSpec(spec=stored.spec, discard=discard)

    @classmethod
    async def compile(
        cls,
        *,
        workspace: str,
        spec: BaseModel,
        entity_client: object,
        job_name: str | None,
        async_sdk: AsyncHelixClient | None,
        profile: str | None = None,
        options: dict | None = None,
    ) -> HelixJobSpec:
        """Compile the canonical spec into a plugin-native agent-evaluation job.

        Submission runs ``to_spec`` and then this, and only then creates the job. A refusal here (an
        execution profile the deployment lacks, a sandbox requirement the FileSet or registered agent
        cannot meet) therefore leaves no job to own the files snapshot resolution took, so it is deleted
        here, as ``to_spec`` does for its own failures.

        A name shaped like a taskset run's is refused, create and dry run alike: the run's merged record holds that
        name, so the Job's own record would be refused after it ran. Only a caller's name can match; Jobs prefixes
        the names it generates with the Job's source.
        """
        del entity_client, options
        canonical_spec = spec if isinstance(spec, AgentEvalSpec) else AgentEvalSpec.model_validate(spec.model_dump())
        try:
            if job_name and is_run_name(job_name):
                raise HelixJobCompilationError(f"{job_name} is reserved for a taskset run; choose another Job name")
            return await cls._compile(canonical_spec, async_sdk=async_sdk, profile=profile)
        except Exception:
            await _discard_resolved_agent_files(canonical_spec.target, async_sdk)
            raise

    @classmethod
    async def _compile(
        cls, canonical_spec: AgentEvalSpec, *, async_sdk: AsyncHelixClient | None, profile: str | None
    ) -> HelixJobSpec:
        execution_profile: BaseExecutionProfile | None = None
        if isinstance(canonical_spec.target, GymRunnerTarget):
            staged = has_staged_environment(canonical_spec.target)
            evaluator_config = get_config()
            gym_profile = _colocated_gym_profile(canonical_spec.target, evaluator_config, profile=profile)
            profile = gym_profile or profile
            require_pvc_storage = staged and evaluator_config.sandbox_host_provider == "opensandbox"
            execution_profile = await cls._execution_profile(
                async_client=async_sdk,
                profile=profile or "default",
                require_pvc_storage=require_pvc_storage,
            )
            if gym_profile is not None and execution_profile is None:
                raise HelixJobCompilationError(
                    f"gym_job_executor_profile {gym_profile!r} is not a Jobs execution profile"
                )
            if staged:
                try:
                    require_fileset_environment_sandboxed(canonical_spec.target, evaluator_config, profile=profile)
                    require_fileset_sandbox_storage_identity(
                        canonical_spec.target,
                        evaluator_config,
                        execution_profile=execution_profile,
                    )
                except SandboxUnavailableError as exc:
                    raise HelixJobCompilationError(str(exc)) from exc
        if isinstance(canonical_spec.target, HarborRunnerTarget):
            compilation = _compile_agent_eval_cpu_job(canonical_spec, profile=profile)
            compilation.eval_step["executor"] = await cls._resolve_harbor_subprocess_executor(
                executor=compilation.executor,
                async_client=async_sdk,
            )
            platform_spec = compilation.platform_spec
        else:
            platform_spec = compile_agent_eval_job(
                canonical_spec,
                profile=profile,
                use_subprocess=isinstance(execution_profile, SubprocessJobExecutionProfile),
            )
        return platform_spec

    @staticmethod
    async def _execution_profile(
        *,
        async_client: AsyncHelixClient | None,
        profile: str,
        require_pvc_storage: bool = False,
    ) -> BaseExecutionProfile | None:
        """Resolve the profile that Jobs will use for this submission."""
        jobs_client = client_from_platform(
            require_platform_client(async_client, f"resolving execution profile {profile!r}"), AsyncJobsClient
        )
        try:
            profiles = (await jobs_client.get_execution_profiles()).data()
        except (NemoTransportError, NemoResponseValidationError, InternalServerError) as exc:
            raise _profile_dependency_unavailable(profile) from exc
        if require_pvc_storage:
            for item in profiles:
                if item.profile == profile and isinstance(
                    item, KubernetesJobExecutionProfile | VolcanoJobExecutionProfile
                ):
                    return item
            raise HelixJobCompilationError(
                f"the FileSet-backed OpenSandbox Gym execution profile '{profile}' must use a Kubernetes "
                "or Volcano backend with shared PVC storage."
            )

        # Profiles are keyed by (provider, profile), so cpu/default and subprocess/default may both
        # be advertised. The Jobs API rewrites a CPU step to subprocess whenever a same-named
        # subprocess profile is configured. Prefer that profile here as well, so Gym emits the
        # host-portable `python -m ...` command that the rewritten step will need.
        matching_profile: BaseExecutionProfile | None = None
        for item in profiles:
            if item.profile != profile:
                continue
            if isinstance(item, SubprocessJobExecutionProfile):
                return item
            # The eval step runs on the CPU provider, so a GPU profile of the same name isn't the one Jobs picks.
            if item.provider == "cpu":
                matching_profile = item
        return matching_profile

    @staticmethod
    async def _resolve_harbor_subprocess_executor(
        *, executor: CPUExecutionProviderSpec, async_client: AsyncHelixClient | None
    ) -> SubprocessExecutionProviderSpec:
        """Resolve Harbor's selected profile to an explicit host subprocess executor."""
        profile = executor.profile
        jobs_client = client_from_platform(
            require_platform_client(async_client, f"resolving execution profile {profile!r}"), AsyncJobsClient
        )
        try:
            profiles = (await jobs_client.get_execution_profiles()).data()
        except (NemoTransportError, NemoResponseValidationError, InternalServerError) as exc:
            raise _profile_dependency_unavailable(profile) from exc

        # The concrete profile type fixes the backend to "subprocess".
        if any(
            isinstance(execution_profile, SubprocessJobExecutionProfile) and execution_profile.profile == profile
            for execution_profile in profiles
        ):
            command = [*executor.container.entrypoint, *executor.container.command]
            if not command:
                raise _harbor_backend_error(
                    f"Unable to compile execution profile '{profile}' for subprocess execution: the step command is empty."
                )
            return SubprocessExecutionProviderSpec(provider=_SUBPROCESS_PROVIDER, profile=profile, command=command)

        # Jobs keys execution profiles by (provider, profile), so at most one backend can match.
        resolved_backend = next(
            (
                execution_profile.backend
                for execution_profile in profiles
                if execution_profile.profile == profile and execution_profile.provider == executor.provider
            ),
            None,
        )
        raise _harbor_backend_error(
            f"Execution profile '{profile}' resolves to backend '{resolved_backend}'."
            if resolved_backend is not None
            else f"Execution profile '{profile}' does not resolve to a subprocess backend."
        )

    @staticmethod
    def _endpoint_url(target: Target | None) -> str | None:
        """The HTTP endpoint a Model/Agent target generates against; ``None`` for a runner/offline."""
        if isinstance(target, ModelTarget):
            return str(target.model.url)
        if isinstance(target, AgentTarget):
            return str(target.agent.url)
        return None

    @staticmethod
    def _build_evaluator(
        client: NemoClient | AsyncNemoClient,
        target: Target | None,
        *,
        trial_headers: TrialHeaders | None = None,
        progress: TrialProgressListener | None = None,
    ) -> _AgentEvaluationRunner:
        """Construct the evaluator, forwarding the job's platform identity to online inference.

        Online generation against a *platform-routed* Model/Agent target must act as the job's
        principal, so the task SDK's identity headers (:data:`_FORWARDED_IDENTITY_HEADERS`, e.g. the
        service principal id and on-behalf-of) are forwarded to the evaluator's inference client.

        Forwarding is gated on the target sharing the client platform origin: a
        third-party endpoint (or a runner with no HTTP endpoint) gets *no* identity headers, so the
        delegated identity — which includes the user's email and group PII — never leaves the platform.
        External providers authenticate via their own api key and don't need it anyway. Isolated so
        tests can inject a fake inference seam. ``trial_headers`` builds extra headers for each trial's agent
        request. ``progress`` receives a model or agent target's trials as they finish.

        ``client`` is the SDK handle injected into ``run`` — a typed platform client in a submitted
        job (built by ``get_task_nemo_client``, threading ``NHX_PRINCIPAL`` as on-behalf-of). A
        platformless in-process run has no identity to forward.

        NOTE: bearer-token auth for platform routes in an auth-enabled deployment is not yet
        forwarded (the local/internal path relies on the ``X-NHX-*`` identity headers); this is a
        follow-up.
        """
        identity_headers: dict[str, str] = {}
        url = AgentEvalJob._endpoint_url(target)
        if url is not None and client.is_platform_url(url):
            headers = client.default_headers
            identity_headers = {
                key: value
                for key, value in headers.items()
                if key in _FORWARDED_IDENTITY_HEADERS and isinstance(value, str)
            }
        from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator

        return AgentEvaluator(default_headers=identity_headers or None, trial_headers=trial_headers, progress=progress)

    @staticmethod
    def _resolve_target(
        target: Target | None,
        ctx: JobContext,
        *,
        configure_harbor: Callable[[HarborRuntimeConfig], HarborRuntimeConfig] | None = None,
        fabric_gateway_origin: str | None = None,
        trial_issuer: TrialCredentialIssuer | None = None,
        trial_progress: Callable[[HarborRuntimeConfig], HarborJobScope | None] | None = None,
        gym_progress: RolloutProgress | None = None,
        fabric_progress: TrialProgressListener | None = None,
    ) -> tuple[AgentEvalTarget | None, str | dict[str, Any] | None, RunConfigOnline | RunConfigOnlineModel | None]:
        """Resolve a target spec to ``(runtime target, prompt_template, params)`` for the SDK run config.

        Endpoint targets carry their own request config; a runner is instantiated to its runtime and
        shapes its own request, so it contributes neither a prompt template nor inference params.
        ``configure_harbor`` adjusts a Harbor runner's config last (a Kubernetes task Job selects its
        sandbox environment there). ``trial_issuer`` issues each trial of a Harbor agent that calls a gateway
        model its own gateway key. ``trial_progress`` gives the scope that reports a Harbor job's trials as they run;
        ``gym_progress`` receives a Gym run's rollouts as they finish, and ``fabric_progress`` a Fabric runner's
        trials.
        """
        if isinstance(target, ModelTarget):
            return target.model, target.prompt_template, target.params or RunConfigOnlineModel()
        if isinstance(target, AgentTarget):
            return target.agent, None, target.params or RunConfigOnline()
        if isinstance(target, FabricRunnerTarget):
            _require_fabric_env_secrets_resolved(target)
            target = upgrade_registered_agent_config(target)
            assert target.config is not None  # canonical spec guarantees resolution ran
            config = expand_mcp_secret_env(target.config, os.environ)
            config = rewrite_fabric_gateway_models(config, fabric_gateway_origin)
            fabric_runtime = FabricAgentRuntime(
                config=config,
                model=target.model,
                timeout_s=target.timeout_s,
                capture_trajectory=target.capture_trajectory,
                base_dir=_staged_agent_files(target, ctx),
                env_secrets=target.env_secrets,
                secret_resolver=JobEnvSecretSource(workspace=ctx.workspace),
                progress=fabric_progress,
            )
            return fabric_runtime, None, None
        if isinstance(target, GymRunnerTarget):
            return gym_runtime_target(target, ctx, progress=gym_progress), None, None
        if isinstance(target, HarborRunnerTarget):
            target = upgrade_registered_agent_config(target)
            agent_kwargs = dict(target.agent_kwargs)
            # Older jobs could supply both. Keep Harbor's original precedence on retry without
            # changing the stored target. AgentEvalInputSpec rejects these pairs on new submissions.
            if target.agent_name and target.agent_name.startswith("acp:"):
                agent_kwargs.pop("registry_spec", None)
            if target.mcp_servers:
                agent_kwargs.pop("mcp_servers", None)
            staged = _staged_agent_files(target, ctx)
            # A registered agent's files are its Fabric config bundle; a built-in agent's are its run's skills.
            skills = [staged] if staged is not None and isinstance(target.source, HarborBuiltinAgentSource) else []
            if staged is not None and not skills:
                agent_kwargs["fabric_config_bundle"] = str(staged)
            harbor_config = HarborRuntimeConfig(
                jobs_dir=ctx.storage.persistent / AGENT_BUNDLE_DIR / "evidence" / "harbor",
                agent_name=target.agent_name,
                agent_import_path=target.agent_import_path,
                agent_model_name=target.agent_model_name,
                agent_kwargs=agent_kwargs,
                env_secrets=target.env_secrets,
                env_vars=target.env_vars,
                mcp_servers=target.mcp_servers,
                skills=skills,
                n_attempts=target.n_attempts,
                max_retries=target.max_retries,
                artifacts=target.artifacts,
                trace_dir=target.trace_dir,
                reward_key=target.reward_key,
                agent_setup_timeout_multiplier=target.agent_setup_timeout_multiplier,
                agent_timeout_multiplier=target.agent_timeout_multiplier,
                verifier_timeout_multiplier=target.verifier_timeout_multiplier,
            )
            if target.n_concurrent_trials is not None:
                harbor_config.n_concurrent_trials = target.n_concurrent_trials
            if configure_harbor is not None:
                harbor_config = configure_harbor(harbor_config)
            if target.gateway_model is not None or isinstance(target.source, RegisteredAgentSource):
                origin = agent_gateway_origin(
                    sandboxed=harbor_config.environment is not None,
                    agent_channel=sandbox_agent_channel(harbor_config.environment),
                )
                agent_kwargs = dict(harbor_config.agent_kwargs)
                rebase_registered_agent_config(target, agent_kwargs, origin)
                harbor_config = point_agent_at_gateway_model(
                    harbor_config.model_copy(update={"agent_kwargs": agent_kwargs}), target, origin
                )
                harbor_config = trust_the_gateway_ca(harbor_config, origin)
            gateway = _trial_gateway(target)
            # Each scope wraps every Harbor job: one issues trial keys, the other reports trial progress.
            job_scopes = (
                gateway_job_scope(harbor_config, trial_issuer, gateway[1])
                if trial_issuer is not None and gateway is not None
                else None,
                trial_progress(harbor_config) if trial_progress is not None else None,
            )

            harbor_runtime = HarborAgentTaskRunner(
                config=harbor_config,
                secret_resolver=JobEnvSecretSource(workspace=ctx.workspace),
                job_scopes=[scope for scope in job_scopes if scope is not None],
            )
            return harbor_runtime, None, None
        return None, None, None

    @staticmethod
    def _write_result_files(
        result: AgentEvalResult, persistent_dir: Path, frozen_tasks: bytes | None = None
    ) -> AgentEvalResultFiles:
        """Persist the run bundle (trials/scores/tasks/summary, and the job's tasks file) under the job's storage."""
        bundle_dir = persistent_dir / AGENT_BUNDLE_DIR
        # No HTML dashboard for job runs: the artifact is consumed programmatically, and the job
        # config asked for no dashboard before persistence became an explicit call.
        result.persist(bundle_dir, write_dashboard=False, frozen_tasks=frozen_tasks)
        return AgentEvalResultFiles(bundle_dir=bundle_dir, summary=bundle_dir / SUMMARY_FILE_NAME)

    def _run_sync(
        self,
        config: dict,
        *,
        ctx: JobContext,
        client: NemoClient,
        frozen_tasks: bytes | None = None,
    ) -> dict:
        """Run the agent evaluation locally and persist its result bundle as artifacts."""
        with async_client_from_sync_client(client) as async_client:
            return self._run_with_client(
                config, ctx=ctx, platform_client=client, async_client=async_client, frozen_tasks=frozen_tasks
            )

    def _run_with_client(
        self,
        config: dict,
        *,
        ctx: JobContext,
        platform_client: NemoClient | AsyncNemoClient,
        async_client: AsyncNemoClient | None,
        frozen_tasks: bytes | None = None,
    ) -> dict:
        """Run the agent evaluation with one platform client color chosen by the concrete class."""
        spec = AgentEvalSpec.model_validate(config)
        prepare_ctx = PrepareContext(
            storage_root=ctx.storage.persistent,
            client=platform_client if isinstance(platform_client, NemoClient) else None,
            async_client=async_client,
            target=spec.target,
            trials=spec.trials,
            adapters=self.adapters,
        )
        validate_execution_support(spec.tasks, target=spec.target, adapters=prepare_ctx.adapters)
        validate_scoring(spec.tasks, target=spec.target, trials=spec.trials, adapters=prepare_ctx.adapters)
        tasks = [
            task
            for kind, group in groupby_kind(spec.tasks)
            for task in get_adapter(kind, prepare_ctx.adapters).prepare(group, prepare_ctx)
        ]
        self._prepared_tasks(tasks)
        fabric_config = spec.target.fabric_config if spec.target is not None else None
        proxy = (
            platform_auth_proxy()
            if fabric_config is not None and routes_fabric_inference_through_gateway(fabric_config)
            else nullcontext(None)
        )
        publication = spec.publication.intake if spec.publication is not None else None
        # A deployed agent can tag the trace it exports with the trial's eval session, so Intake shows the trial on it.
        tagged = (
            publication
            if isinstance(spec.target, AgentTarget) and calls_platform_agent_route(spec.target.agent)
            else None
        )
        run_id = self._run_id() or (
            tagging_run_id(ctx)
            if tagged is not None
            else f"agent-eval-{datetime.now(UTC):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}"
        )
        trial_issuer = _trial_credential_issuer(spec, ctx, platform_client, async_client, run_id)
        trial_counter = TrialCounter(status_details_writer(ctx, async_client))
        with proxy as fabric_gateway_origin:
            target, prompt_template, params = self._resolve_target(
                spec.target,
                ctx,
                configure_harbor=lambda harbor_config: self._configure_harbor_runtime(harbor_config, ctx),
                fabric_gateway_origin=fabric_gateway_origin,
                trial_issuer=trial_issuer,
                trial_progress=lambda harbor_config: self._trial_progress_scope(harbor_config, ctx, async_client),
                gym_progress=(
                    GymTrialCounter(
                        status_details_writer(ctx, async_client),
                        reward_key=spec.target.reward_key,
                        scoring=spec.target.scoring,
                    )
                    if isinstance(spec.target, GymRunnerTarget)
                    else None
                ),
                fabric_progress=trial_counter if isinstance(spec.target, FabricRunnerTarget) else None,
            )
            bundle_dir = ctx.storage.persistent / AGENT_BUNDLE_DIR
            if bundle_dir.exists():
                if isinstance(target, HarborAgentTaskRunner):
                    target.validate_task_agent_kwargs(tasks)
                shutil.rmtree(bundle_dir)
            run_config = AgentEvalRunConfig(
                params=params,
                prompt_template=prompt_template,
                parallelism=spec.max_concurrent_tasks,
                labels=spec.labels,
                fail_fast=spec.fail_fast,
                work_dir=bundle_dir,
                run_id=run_id,
            )
            evaluator = self._build_evaluator(
                platform_client,
                spec.target,
                trial_headers=(
                    partial(
                        eval_session_headers,
                        run_id=run_id,
                        evaluation_name=tagged.evaluation_name,
                        workspace=ctx.workspace,
                    )
                    if tagged is not None
                    else None
                ),
                progress=trial_counter if isinstance(spec.target, ModelTarget | AgentTarget) else None,
            )
            include_trial_measurements = not isinstance(spec.target, ModelTarget | AgentTarget)
            endpoint = target if isinstance(target, Model | AgentBase) else None
            with (
                gateway_models_as_job([metric for task in tasks for metric in task.metrics], endpoint) as called_target,
                capture_evaluator_request_logs() as request_logs,
            ):
                with capture_agent_evaluation_usage(
                    ctx.usage,
                    request_logs,
                    include_trial_measurements=include_trial_measurements,
                ) as usage_capture:
                    result = usage_capture.record(
                        evaluator.run_sync(
                            tasks=tasks, trials=spec.trials, target=called_target or target, config=run_config
                        )
                    )
            # Only the run's target is restored. A streaming agent's trials keep the address actually called in
            # their ``endpoint`` metadata, as failed trials' errors do.
            if endpoint is not None and called_target is not endpoint and result.metadata.target is not None:
                result.metadata.target.config["url"] = endpoint.url
            if (
                isinstance(spec.target, GymRunnerTarget)
                and spec.target.gym_version is not None
                and result.metadata.target is not None
            ):
                result.metadata.target.config["gym_version"] = spec.target.gym_version

        files = self._write_result_files(result, ctx.storage.persistent, frozen_tasks)
        # Stage the bundle: agent runtimes can still change files under its evidence while it uploads.
        artifact = None
        bundle_error: Exception | None = None
        try:
            artifact = ctx.results.save(
                DEFAULT_RESULT_NAME, files.bundle_dir, ignore_patterns=spec.result_ignore_patterns, stage=True
            )
        except Exception as error:
            error.add_note(f"Failed to save result {DEFAULT_RESULT_NAME!r}")
            bundle_error = error
        try:
            ctx.results.save(SUMMARY_RESULT_NAME, files.summary)
        except Exception:
            logger.warning("Failed to save summary result; the bundle contains summary.json", exc_info=True)

        # Publish only once the bundle is durable, after attempting both saves.
        if bundle_error is not None:
            raise bundle_error
        assert artifact is not None

        outcome = agent_eval_outcome(
            result, external_scoring=isinstance(spec.target, GymRunnerTarget) and spec.target.scoring == "external"
        )
        report_run_outcome(outcome, ctx=ctx, async_client=async_client)
        if outcome.failed:
            logger.error(outcome.message)
        elif outcome.errored:
            logger.warning(outcome.message)

        # Persist the queryable result record (aggregates + coverage); the full bundle (trials) lives
        # in the fileset referenced by `artifact`. Best-effort: the authoritative bundle is already
        # saved above, so a persistence failure must not fail an otherwise-successful eval — log and continue.
        try:
            persist_agent_eval_result(
                result, target=spec.target, ctx=ctx, bundle_ref=artifact.artifact_url, async_client=async_client
            )
        except Exception:
            logger.warning(
                "Failed to persist agent-eval result record; the result bundle artifact is unaffected",
                exc_info=True,
            )

        output: dict[str, object] = {
            "status": "failed" if outcome.failed else "completed",
            "artifact": artifact.model_dump(),
            STATUS_DETAILS_KEY: outcome.details(),
        }
        if outcome.failed:
            output["reason"] = outcome.message

        # A supplementary save failure must not block publication of the durable bundle.
        if publication is not None:
            intake = AsyncIntakeClient.from_client(async_client) if async_client is not None else None
            publication_outcome = publish_agent_eval_result(
                result,
                spec=publication,
                target=spec.target,
                workspace=ctx.workspace,
                intake=intake,
                job_uid=ctx.job_uid,
                record_durations=self.record_publication_durations,
                usage_superseded_by_gateway=trial_issuer is not None and trial_issuer.records_calls,
            )
            output["publication"] = publication_outcome.model_dump(exclude_none=True)
            # The job output isn't persisted; status details are, so `runs status` can say what was published.
            report_status_details(
                {PUBLICATION_STATUS_KEY: publication_outcome.model_dump(mode="json", exclude_none=True)},
                ctx=ctx,
                async_client=async_client,
            )

        # The run is complete and its bundle durable, so the files snapshot taken at submit has served its
        # purpose. A run that scored nothing ends the job in error, and a rerun stages the agent's files from
        # the snapshot again, so it stays, as it does for a run that raised.
        if self.discard_agent_files and not outcome.failed:
            discard_snapshot_sync(spec.target, platform_client)

        return output

    def _run_id(self) -> str | None:
        """Hook: the SDK run id, which keys published sessions (``run_id:trial_id``). None generates one."""
        return None

    def _prepared_tasks(self, tasks: list[AgentEvalTask]) -> None:
        """Hook: inspect or adjust materialized tasks before they run. Does nothing by default."""

    def _configure_harbor_runtime(self, config: HarborRuntimeConfig, ctx: JobContext) -> HarborRuntimeConfig:
        """Hook: adjust a Harbor runner's config before it runs. Returns it unchanged by default."""
        return config

    def _trial_progress_scope(
        self, config: HarborRuntimeConfig, ctx: JobContext, async_client: AsyncNemoClient | None
    ) -> HarborJobScope | None:
        """Hook: a scope that reports the Harbor job's trials as they run, counted by phase."""
        reporter = TrialProgressReporter(
            status_details_writer(ctx, async_client), reward_key=config.reward_key, report_trials=False
        )
        return reporter.job_scope()


def _trial_credential_issuer(
    spec: AgentEvalSpec,
    ctx: JobContext,
    platform_client: NemoClient | AsyncNemoClient,
    async_client: AsyncNemoClient | None,
    run_id: str,
) -> TrialCredentialIssuer | None:
    """The issuer of each trial's trial token, for a Harbor agent that calls a gateway model."""
    gateway = _trial_gateway(spec.target)
    closed = closed_book_run(spec.target)
    if async_client is None or gateway is None:
        if closed:
            raise ValueError(
                "closed_book: the agent's model calls don't all go through the Inference Gateway, so the run can't "
                "be held closed-book"
            )
        return None
    publication = spec.publication.intake if spec.publication is not None else None
    route = check_trial_route(platform_client, gateway[0])
    models = _trial_models(spec.target, gateway[0])
    if models is None:
        logger.warning(
            "The agent's config names a gateway model evals can't read, so its trials' model calls aren't limited "
            "to the models it configures"
        )
    routes = {gateway[0].root: route}

    def route_of(model: ModelRef) -> TrialRoute:
        if model.root not in routes:
            routes[model.root] = check_trial_route(platform_client, model)
        return routes[model.root]

    reachable = _with_routed_models(models, route_of) if models is not None else None
    if closed:
        _require_closed_book_capable(reachable, route_of)
    records_calls = (
        reachable is not None
        and calls_only_gateway_models(spec.target)
        and all(route_of(model).records_calls for model in reachable)
    )
    return TrialCredentialIssuer(
        async_client,
        run_id=run_id,
        intake_workspace=ctx.workspace,
        evaluation_name=publication.evaluation_name if publication is not None else None,
        job_attempt_id=ctx.attempt_id,
        policy=ModelPolicy(
            model_access=ModelAccess.CLOSED if closed else ModelAccess.OPEN,
            models=tuple(gateway_model_id(model) for model in reachable) if reachable is not None else None,
        ),
        records_calls=records_calls,
    )


def _with_routed_models(models: list[ModelRef], route_of: Callable[[ModelRef], TrialRoute]) -> list[ModelRef]:
    """``models``, then every VirtualModel their routers call back through the gateway, through any depth, each once."""
    reachable = list(models)
    seen = {model.root for model in reachable}
    pending = list(reachable)
    while pending:
        for routed in route_of(pending.pop(0)).routes_to:
            if routed not in seen:
                seen.add(routed)
                reachable.append(ModelRef(routed))
                pending.append(ModelRef(routed))
    return reachable


def _require_closed_book_capable(reachable: list[ModelRef] | None, route_of: Callable[[ModelRef], TrialRoute]) -> None:
    """Refuse a closed-book run whose trials could reach a VirtualModel that can't keep them closed-book.

    Raises:
        ValueError: The agent's models can't all be named, or one it can reach isn't closed-book capable.
    """
    if reachable is None:
        raise ValueError(
            "closed_book: the agent's config names a gateway model evals can't read, so the run can't be held "
            "closed-book"
        )
    open_models = [model.root for model in reachable if not route_of(model).closed_book]
    if open_models:
        raise ValueError(
            f"closed_book: {', '.join(open_models)} can't keep trials closed-book; end each one's "
            f"request_middleware with {CLOSED_BOOK_MIDDLEWARE}"
        )


def _trial_models(target: Target | None, primary: ModelRef) -> list[ModelRef] | None:
    """Every gateway model a Harbor target's trials call, ``primary`` first; ``None`` when they can't all be named."""
    if not isinstance(target, HarborRunnerTarget) or not isinstance(target.source, RegisteredAgentSource):
        return [primary]
    config = registered_agent_config(target)
    try:
        models = fabric_gateway_models(config) if config is not None else []
    except ValueError:
        return None
    return [primary, *(model for model in models if model != primary)]


def _trial_gateway(target: Target | None) -> tuple[ModelRef, list[str]] | None:
    """The gateway model a Harbor target's trials call, and every variable their agent reads a gateway key from."""
    if not isinstance(target, HarborRunnerTarget):
        return None
    if target.gateway_model is not None and target.gateway_agent_env is not None:
        return target.gateway_model, [target.gateway_agent_env.api_key_env]
    if isinstance(target.source, RegisteredAgentSource) and (config := registered_agent_config(target)) is not None:
        route = fabric_gateway_route(config)
        return (route[0], fabric_gateway_key_envs(config)) if route is not None else None
    return None


def _discard_tasks_file_after_success(
    tasks_file: FrozenTasksRef | None, output: dict, client: NemoClient | AsyncNemoClient
) -> None:
    """Delete the job's tasks file once its run has succeeded.

    The evaluation is the job's last step. A run that scored nothing returns ``status: failed``, which ends the job
    in error, and the Jobs service reruns such a job from the same tasks, so the file stays for it.
    """
    if tasks_file is not None and output.get("status") == "completed":
        discard_frozen_tasks_file(client, tasks_file)


class AgentEvalJob(_AgentEvalJobBase):
    """Public/local agent-evaluation job that runs through sync typed clients."""

    def run(
        self,
        config: dict,
        *,
        ctx: JobContext,
        client: NemoClient,
    ) -> dict:
        """Run the agent evaluation locally and persist its result bundle as artifacts."""
        loaded = load_attempt_tasks(config, ctx=ctx, client=client)
        output = self._run_sync(loaded.config, ctx=ctx, client=client, frozen_tasks=loaded.tasks_bytes)
        _discard_tasks_file_after_success(loaded.tasks_file, output, client)
        return output


class AsyncAgentEvalJob(_AgentEvalJobBase):
    """Task-container variant that runs agent evaluation through async typed clients."""

    def run(
        self,
        config: dict,
        *,
        ctx: JobContext,
        async_client: AsyncNemoClient,
    ) -> dict:
        """Run the agent evaluation in a task container and persist async side effects."""
        loaded = load_attempt_tasks(config, ctx=ctx)
        output = self._run_with_client(
            loaded.config,
            ctx=ctx,
            platform_client=async_client,
            async_client=async_client,
            frozen_tasks=loaded.tasks_bytes,
        )
        _discard_tasks_file_after_success(loaded.tasks_file, output, async_client)
        return output
