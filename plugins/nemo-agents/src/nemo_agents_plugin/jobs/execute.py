# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Execute-agent job."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import stat
import time
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import Any, ClassVar, Literal, NamedTuple, cast

from filesets import parse_fileset_ref
from nemo_agents_plugin.agent_config import AgentConfig
from nemo_agents_plugin.agent_config_formats import resolve_agent_config_for_deployment
from nemo_agents_plugin.config import AgentsConfig
from nemo_agents_plugin.context_schema import check_context_schema, validate_context
from nemo_agents_plugin.entities import (
    NEMO_AGENTS_SPEC_CONFIG_FORMAT,
    Agent,
    AgentEnvironmentInline,
    AgentInline,
    ComputeSpecInline,
    ethos_fileset_name,
)
from nemo_agents_plugin.environment_resolution import (
    EnvironmentResolutionError,
    merge_environment_spec_into_agent_config,
    resolve_environment,
)
from nemo_agents_plugin.fabric.adapters import (
    CONTEXT_UNAWARE_HINT,
    CUSTOM_IMAGE_HINT,
    UnknownAdapterError,
    context_unaware_harness,
    validate_harness_kinds,
)
from nemo_agents_plugin.fabric.invocation import (
    AgentConfigInvocationRequest,
    FabricDirectories,
    invoke_agent_config_request_once,
)
from nemo_agents_plugin.fabric.runtime import FabricRuntimeTimeoutError
from nemo_agents_plugin.jobs.gateway_proxy import (
    exports_otlp_to_intake,
    job_has_platform_identity,
    optional_platform_auth_proxy,
    platform_auth_proxy,
    rewrite_gateway_models,
    rewrite_intake_otlp_endpoints,
    routes_inference_through_gateway,
)
from nemo_agents_plugin.jobs.job_usage import fabric_output_token_usage
from nemo_agents_plugin.jobs.post_run_actions import (
    NOOP_POST_RUN_ACTION_KIND,
    resolve_post_run_action,
    validate_post_run_action_config,
)
from nemo_agents_plugin.plugin_managed_agents import (
    PluginManagedAgentType,
    derive_agent_of_type,
    plugin_managed_agent_type_for,
)
from nemo_agents_plugin.runner.fabric_artifact_staging import stage_fabric_ethos_dir
from nemo_agents_plugin.tasks.execute.workdir import (
    AgentWorkdir,
    materialize_agent_workdir,
    validate_agent_workdir,
)
from nemo_agents_plugin.telemetry.intake_export import (
    configure_intake_atif_export,
    supports_intake_atif_export,
    wants_intake_atif_export,
)
from nemo_helix_plugin.agents.plugin_managed_agents import NEMO_HELIX_CONTEXT_KEY as NEMO_HELIX_CONTEXT_KEY
from nemo_helix_plugin.agents.plugin_managed_agents import PluginManagedAgentInputError, PreparedRun
from nemo_helix_plugin.agents.post_run_actions import PostRunActionContext
from nemo_helix_plugin.agents.types import PostRunActionConfig as PostRunActionConfig
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError
from nemo_helix_plugin.files.client import AsyncFilesClient, FilesClient
from nemo_helix_plugin.intake.span_attributes import (
    JOB_NAME_ATTRIBUTE,
    SCHEDULE_NAME_ATTRIBUTE,
    SCHEDULE_TRIGGER_ATTRIBUTE,
)
from nemo_helix_plugin.job import NemoJob
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.job_results import ResultRef
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    CPUExecutionProviderSpec,
    EnvironmentVariable,
    EnvironmentVariableFromSecret,
    HelixJobSpec,
    HelixJobStep,
    ResourcesLimitsSpec,
    ResourcesSpec,
)
from nemo_helix_plugin.jobs.constants import (
    CONFIG_TASK_STORAGE_PATH_ENVVAR,
    EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
    NEMO_JOB_ARTIFACT_BASE_PATH_ENVVAR,
    NEMO_JOB_ATTEMPT_ID_ENVVAR,
    NEMO_JOB_FILESET_ENVVAR,
    NEMO_JOB_ID_ENVVAR,
    NEMO_JOB_SECRETS_ENVVAR,
    NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR,
    NEMO_JOB_STEP_ENVVAR,
    NEMO_JOB_TASK_ENVVAR,
    NEMO_JOB_WORKSPACE_ENVVAR,
    PERSISTENT_JOB_STORAGE_PATH_ENVVAR,
    TASK_CONFIG_ENVVAR,
)
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.openshell.authorization import authorize_provider_references
from nemo_helix_plugin.openshell.types import GatewayProviderBinding
from nemo_helix_plugin.refs import ENTITY_REF_PATTERN, parse_entity_ref
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

logger = logging.getLogger(__name__)

FABRIC_AGENT_CONFIG_FORMAT = NEMO_AGENTS_SPEC_CONFIG_FORMAT
FABRIC_BASE_DIR_NAME = "fabric"
INPUT_WORKDIR_RESULT_NAME = "input_workdir"
OUTPUT_WORKDIR_RESULT_NAME = "output_workdir"
OUTPUT_ARTIFACTS_RESULT_NAME = "output_artifacts"
NHX_BASE_URL_ENVVAR = "NHX_BASE_URL"
FABRIC_RUN_RESULT_NAME = "fabric_run_result"
FABRIC_ERROR_RESULT_NAME = "fabric_error"
FABRIC_RUN_RESULT_FILENAME = "fabric_run_result.json"
FABRIC_ERROR_FILENAME = "fabric_error.json"
SUCCESSFUL_FABRIC_STATUSES = {"succeeded"}
DEFAULT_AGENT_EXECUTION_TIMEOUT_SECONDS = 60 * 60
# ``NEMO_HELIX_CONTEXT_KEY`` (imported above) is the key in the Fabric request
# context that holds the platform's own fields. The rest of the context belongs
# to the caller, so this one name is reserved.

# Name Fabric gives the agent process's captured stderr. It lives under a
# runtime/invocation directory Fabric names itself, so it is found by search
# rather than opened by path.
_AGENT_STDERR_FILENAME = "stderr.txt"
# Bounds on what a failing agent can make this task read into memory. The
# artifacts directory is agent-writable, so neither the size nor the number of
# these files is ours to trust, and a runaway agent could otherwise exhaust the
# task's memory while it reports the failure - destroying the diagnostics this
# exists to produce. Sized never to fire on real output (a genuine failed run's
# stderr measured ~2 KiB), so it bounds the pathological case without
# truncating the ordinary one.
_MAX_LOGGED_STDERR_BYTES = 4 * 1024 * 1024
_MAX_LOGGED_STDERR_FILES = 5

# k8s resource key carrying the GPU count. The agents ``ComputeResources`` maps
# express GPUs the Kubernetes way (a ``nvidia.com/gpu`` entry in ``limits``);
# the jobs executor's ``ResourcesSpec`` instead carries a top-level integer
# ``num_gpus``. We translate that one key and pass ``cpu``/``memory`` through.
_GPU_RESOURCE_KEY = "nvidia.com/gpu"
# Resource keys we know how to translate onto the jobs ``ResourcesSpec``. Any
# other k8s resource key would be silently dropped (it has no home on the
# executor spec), so we reject it up front instead.
_SUPPORTED_RESOURCE_KEYS = frozenset({"cpu", "memory", _GPU_RESOURCE_KEY})

# Env var names a secret-backed env var must never shadow. Splitting a secret's
# resolved value over one of these would clobber platform-injected job state (the
# jobs substrate sets the ``NEMO_JOB_*``/``NHX_TASK_CONFIG`` family on every
# step) or the agent-container env the execute task relies on to reach the
# platform SDK (mirrors the deployment container's reserved set). Reject the
# collision at compile time so it can never reach the running step.
_RESERVED_ENV_VAR_NAMES = frozenset(
    {
        # Jobs substrate (nemo_helix_plugin.jobs.constants).
        EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
        PERSISTENT_JOB_STORAGE_PATH_ENVVAR,
        CONFIG_TASK_STORAGE_PATH_ENVVAR,
        TASK_CONFIG_ENVVAR,
        NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR,
        NEMO_JOB_ID_ENVVAR,
        NEMO_JOB_ATTEMPT_ID_ENVVAR,
        NEMO_JOB_STEP_ENVVAR,
        NEMO_JOB_TASK_ENVVAR,
        NEMO_JOB_WORKSPACE_ENVVAR,
        NEMO_JOB_FILESET_ENVVAR,
        NEMO_JOB_ARTIFACT_BASE_PATH_ENVVAR,
        NEMO_JOB_SECRETS_ENVVAR,
        # Agent execution env (mirrors the deployment container's reserved set).
        "NHX_WORKSPACE",
        "NHX_AGENT_NAME",
        "NHX_BASE_URL",
        "PYTHONPATH",
        "AGENT_CONFIG_PATH",
        "NAT_CONFIG_PATH",
    }
)


def _make_noop_post_run_action_config() -> PostRunActionConfig:
    return PostRunActionConfig(kind=NOOP_POST_RUN_ACTION_KIND)


def _translate_legacy_extension(spec: dict[str, Any]) -> dict[str, Any]:
    """Rewrite a stored pre-rename ``extension`` as ``post_run_action``.

    Only for records read back from the Jobs service: a new request that sets
    ``extension`` is still rejected by ``ExecuteAgentJobConfig``. The kind is
    kept as written; a stored kind need not be installed to be read.
    """
    if "extension" not in spec:
        return spec
    spec = dict(spec)
    extension = spec.pop("extension")
    if isinstance(extension, dict) and "post_run_action" not in spec:
        spec["post_run_action"] = extension
    return spec


class ExecuteJobSchedule(BaseModel):
    """The AgentSchedule a job runs for."""

    name: str = Field(description="Name of the schedule, in the job's workspace.")
    trigger: Literal["scheduled", "manual"] = Field(
        description="`scheduled` when the schedule came due, `manual` when someone ran it now."
    )


class ExecuteAgentJobConfig(BaseModel):
    model_config = {"json_schema_mode_override": "validation"}

    agent: str | AgentInline = Field(
        description=(
            "Agent to execute: an Agent entity name or workspace/name ref, or an inline "
            "agent definition for a config composed at request time."
        ),
    )
    input: str | None = Field(
        default=None,
        description=(
            "Prompt to pass to the agent. Omit to use the Agent entity's default_input; "
            "required for an inline agent or an entity that declares none."
        ),
    )
    context: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Per-run parameters handed to the agent as the top level of the Fabric request context. "
            "Must match the agent's context_schema when it declares one. "
            f"The {NEMO_HELIX_CONTEXT_KEY!r} key is reserved for platform fields. Stored on the job "
            "spec in plaintext: pass parameters here, not secrets."
        ),
    )
    environment: str | AgentEnvironmentInline | None = Field(
        default=None,
        description=(
            'AgentEnvironment to run under: a "workspace/name" ref to a stored '
            "AgentEnvironment, an inline environment, or None. Its EnvironmentSpec "
            "is merged into the agent config and its ComputeSpec/secret refs are "
            "snapshotted onto the job step at creation time."
        ),
    )
    workdir: AgentWorkdir | None = Field(
        default=None,
        description="Optional working directory configuration for the execution.",
    )
    timeout_seconds: float = Field(
        default=DEFAULT_AGENT_EXECUTION_TIMEOUT_SECONDS,
        gt=0,
        description="Maximum time to wait for Fabric to return an execution result.",
    )
    auto_telemetry: bool = Field(
        default=True,
        description=(
            "Let the server fill in the agent's telemetry export -- an Intake destination for a "
            "config that asks for one and does not say where. False submits the agent config as "
            "written, which still exports if the config says to; an agent config is the place to "
            "say a run should not be traced."
        ),
    )
    image: str = Field(
        default="",
        description=(
            "Container image to execute the agent in. Mirrors "
            "CreateDeploymentRequest.image. Typically the output of "
            "`nemo agents package`, which contains both the agent's Fabric "
            "adapter and the execute task module. Empty falls back to "
            "agents.jobs.default_image, then to the jobs substrate's chain "
            "(the execution profile's default_task_image, then the platform "
            "CPU tasks image)."
        ),
    )
    post_run_action: PostRunActionConfig | None = Field(
        default=None,
        description=(
            "Plugin-provided action to run after a successful agent invocation, inside the execute "
            "step; its failure fails the job. An Agent entity limits the kinds to its post_run_actions; "
            f"when omitted, the job runs {NOOP_POST_RUN_ACTION_KIND!r} if the entity allows it, or the "
            "entity's only kind. An inline agent may name any installed kind and defaults to "
            f"{NOOP_POST_RUN_ACTION_KIND!r}."
        ),
    )

    schedule: ExecuteJobSchedule | None = Field(
        default=None,
        description=(
            "The AgentSchedule this job runs for. Set by the platform when it submits a schedule's run; "
            "a label for listing runs and traces, which does not affect how the agent runs."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_extension(cls, data: Any) -> Any:
        # Without this, the renamed field would be silently ignored and the job
        # would run with no action at all.
        if isinstance(data, dict) and "extension" in data:
            raise ValueError("'extension' was renamed to 'post_run_action'.")
        return data

    @field_validator("agent")
    @classmethod
    def _validate_agent(cls, value: str | AgentInline) -> str | AgentInline:
        """Apply this job's own requirements to whichever arm the caller used.

        ``AgentInline`` is deliberately as permissive as the ``Agent`` entity it
        backs, so the narrowing lives here rather than on the shared model: an
        entity can legitimately hold a NAT workflow config, but this job cannot
        run one.
        """
        if isinstance(value, str):
            # The ref pattern moved off the field so the union's other arm can
            # carry a config; keep enforcing it for the string arm.
            if not re.fullmatch(ENTITY_REF_PATTERN, value):
                raise ValueError(f"Agent ref {value!r} must be an entity name or a 'workspace/name' ref.")
            return value

        _validate_agent_config_format(value.config_format)
        if not value.config:
            raise ValueError("Inline agent definitions require a non-empty config.")
        if value.context_schema is not None:
            check_context_schema(value.context_schema)
        return value

    @field_validator("context")
    @classmethod
    def _validate_context(cls, value: dict[str, Any]) -> dict[str, Any]:
        if NEMO_HELIX_CONTEXT_KEY in value:
            raise ValueError(f"Context key {NEMO_HELIX_CONTEXT_KEY!r} is reserved for platform fields.")
        return value

    @field_validator("image")
    @classmethod
    def _validate_image(cls, value: str) -> str:
        """Reject a blank-but-present image.

        Empty means "omitted" and is the documented way to inherit the fallback chain;
        whitespace is a caller mistake that would otherwise resolve as if the field had been omitted.
        """
        if value and not value.strip():
            raise ValueError("Image must not be blank; omit the field to inherit the configured default.")
        return value


class ResolvedAgentConfig(BaseModel):
    name: str
    workspace: str
    config: dict[str, Any]
    config_format: str


class ExecuteAgentStepConfig(BaseModel):
    request: ExecuteAgentJobConfig
    agent: ResolvedAgentConfig
    # The prompt the run uses: the request's own, or the entity's default_input
    # as it stood at create time.
    input: str
    # Fully qualified ``workspace/name`` of the Agent entity this job ran, so job
    # listing can filter by agent with ``filter[spec.agent_ref]``. None for an
    # inline agent, which is not an entity and so belongs to no agent's runs.
    agent_ref: str | None = None
    # The context the agent runs with. For a plugin-managed agent, the type's
    # prepared context, so the job records both what was asked
    # (``request.context``) and what ran; otherwise ``request.context`` itself.
    context: dict[str, Any] = Field(default_factory=dict)
    # What the run is about, as the plugin-managed agent type's ``prepare``
    # named it, so a subject's runs can be listed with ``filter[spec.subject]``.
    # An opaque string whose meaning the type defines; None when the type gave
    # none, and for agents that are not plugin-managed.
    subject: str | None = None
    # The jobs execution profile the run uses: the request's, else the one a
    # plugin-managed agent type's ``prepare`` chose, else "default". Holds only
    # the type's choice until ``compile`` settles it.
    job_profile: str | None = None
    # The plugin-managed agent type that prepared this run, recorded so a job
    # says what it is without looking up an agent that may since have changed.
    plugin_managed_agent_type: str | None = None
    workdir: AgentWorkdir | None = None
    # Immutable snapshot of the resolved AgentEnvironment, mirroring
    # AgentDeployment. ``agent.config`` already holds the merged config;
    # ``compute`` and ``secrets`` are snapshotted for the executor. The raw
    # request environment (a ref or inline) is retained for provenance on
    # ``request.environment`` — no separate field is needed here. Once created,
    # the job is not kept in sync with the underlying environment entities.
    compute: ComputeSpecInline | None = None
    secrets: dict[str, str] = Field(default_factory=dict)
    providers: dict[str, GatewayProviderBinding] = Field(default_factory=dict)
    stage_ethos_fileset: bool = True
    post_run_action: PostRunActionConfig = Field(default_factory=_make_noop_post_run_action_config)

    @model_validator(mode="before")
    @classmethod
    def _translate_legacy_records(cls, data: Any) -> Any:
        # Jobs created before the rename store ``extension`` at both levels.
        # Every read of such a job validates it against this model, so
        # rejecting it would make old jobs (and the Compass analysis runs
        # backed by them) unreadable; translating keeps what they ran.
        if not isinstance(data, dict):
            return data
        data = _translate_legacy_extension(data)
        request = data.get("request")
        if isinstance(request, dict) and "extension" in request:
            data = {**data, "request": _translate_legacy_extension(request)}
        # Jobs created before ``input`` became optional required it on the
        # request and stored no resolved copy.
        if "input" not in data and isinstance(request, dict) and isinstance(request.get("input"), str):
            data = {**data, "input": request["input"]}
        # Jobs created before the step recorded its own context ran the request's.
        # (A step built in code may pass the request as a model rather than a dict.)
        if "context" not in data:
            request_context = request.get("context") if isinstance(request, dict) else getattr(request, "context", None)
            if isinstance(request_context, dict):
                data = {**data, "context": request_context}
        return data


def _trace_tags(job_name: str | None, schedule: ExecuteJobSchedule | None) -> dict[str, Any]:
    """Name the job, and the schedule it runs for, on the agent's trace. A local run has no job to name."""
    if job_name is None:
        return {}
    tags = {JOB_NAME_ATTRIBUTE: job_name}
    if schedule is not None:
        tags |= {SCHEDULE_NAME_ATTRIBUTE: schedule.name, SCHEDULE_TRIGGER_ATTRIBUTE: schedule.trigger}
    return tags


class ExecuteAgentJob(NemoJob):
    name: ClassVar[str] = "execute"
    description: ClassVar[str] = "Execute an agent to completion as a scheduled platform job."
    container: ClassVar[str] = "cpu-tasks"
    input_spec_schema: ClassVar[type[BaseModel]] = ExecuteAgentJobConfig
    spec_schema: ClassVar[type[BaseModel]] = ExecuteAgentStepConfig

    @staticmethod
    def _execution_image(request_image: str) -> str | None:
        """Resolve the task image, or ``None`` to inherit the jobs substrate chain.

        The third tier is deliberately not spelled here: ``ContainerSpec.image``
        is optional precisely so a job can defer to the execution profile's
        ``default_task_image`` and then the platform CPU tasks image.
        """
        return request_image.strip() or AgentsConfig.get().jobs.default_image.strip() or None

    @classmethod
    async def to_spec(
        cls,
        input_spec: BaseModel,
        *,
        workspace: str,
        entity_client: object,
        async_sdk: object,
        is_local: bool,
    ) -> BaseModel:
        """Validates an ``ExecuteAgentJobConfig`` (external-facing) and resolves
        it to an ``ExecuteAgentStepConfig`` (internal). Validating entity references
        in this step ensures errors surface to the user on their create request; storing
        resolved values on the step config obviates the need for a second fetch from the Job,
        and ensures we have an immutable snapshot of referenced entities as they existed
        at job creation time (stored on the Job record). The exceptions are File references
        in the AgentWorkdir, which are validated here, but not materialized; the Job snapshots
        them as a named result before doing any work.
        """
        request = cast(ExecuteAgentJobConfig, input_spec)
        typed_entity_client = cast(Any, entity_client)
        source = await _resolve_agent_source(request.agent, workspace=workspace, entity_client=typed_entity_client)
        # The caller's context only: the platform's own key is added at run time.
        if source.context_schema is not None:
            validate_context(request.context, source.context_schema)
        agent_input = _resolve_input(request.input, source)
        subject: str | None = None
        job_profile: str | None = None
        if source.plugin_managed_type is None:
            run_context = request.context
        else:
            prepared = await _prepare_plugin_managed_run(
                source.plugin_managed_type,
                request.context,
                workspace=workspace,
                client=cast(AsyncNemoClient, async_sdk),
            )
            run_context = prepared.context.model_dump(mode="json")
            subject = prepared.subject
            job_profile = prepared.job_profile

        _validate_agent_config_format(source.config_format)
        resolved_agent_config = resolve_agent_config_for_deployment(
            source.config_format,
            source.config,
            workspace=source.workspace,
            agent_name=source.name,
        )

        # Resolve and merge the referenced AgentEnvironment. The EnvironmentSpec is
        # merged into the resolved config (EnvironmentSpec-wins precedence); the
        # ComputeSpec and secret-env references are snapshotted onto the step for
        # the executor. This mirrors ``create_deployment`` so environment errors
        # surface on the create request and the referenced entities are captured
        # as an immutable snapshot. ``EnvironmentResolutionError`` is surfaced as a
        # ``ValueError`` (matching the "Agent not found" pattern) so the jobs
        # create path reports it to the caller.
        try:
            resolved_env = await resolve_environment(
                request.environment, workspace=workspace, entity_client=typed_entity_client
            )
            merged = merge_environment_spec_into_agent_config(
                resolved_agent_config, resolved_env.environment_spec, workspace=workspace
            )
        except EnvironmentResolutionError as exc:
            raise ValueError(str(exc)) from exc

        stage_ethos_fileset = True
        if merged.providers:
            merged.require_runtime_support("openshell")
            if is_local:
                raise ValueError("Gateway provider bindings require remote OpenShell execution.")
            await authorize_provider_references(
                merged.providers,
                workspace=workspace,
                secrets_client=AsyncSecretsClient.from_client(cast(AsyncNemoClient, async_sdk)),
            )
            files_client = AsyncFilesClient.from_client(cast(AsyncNemoClient, async_sdk))
            try:
                await files_client.get_fileset(workspace=source.workspace, name=ethos_fileset_name(source.name))
            except NotFoundError:
                stage_ethos_fileset = False

        # Validate the merged config: an EnvironmentSpec can override the harness
        # provider, so validation must run after the merge to reject e.g. a spec
        # that selects a non-local Fabric environment. A requested image may
        # install adapters this server can't see, so the job checks harness
        # kinds inside that image instead.
        try:
            # Off the event loop: the first check scans installed manifests and may run ADAPTER_PYTHON.
            agent_config = await asyncio.to_thread(
                _validate_agent_config, merged.config, check_adapters=not request.image
            )
        except UnknownAdapterError as error:
            raise UnknownAdapterError(f"{error} {CUSTOM_IMAGE_HINT}") from error
        if request.context:
            _reject_context_the_adapter_drops(agent_config, agent_label=source.ref or source.name)

        workdir = None
        if request.workdir is not None:
            files_client = AsyncFilesClient.from_client(cast(AsyncNemoClient, async_sdk))
            workdir = await validate_agent_workdir(request.workdir, files_client, default_workspace=workspace)

        post_run_action = _resolve_post_run_action_config(request.post_run_action, source.post_run_actions)
        validate_post_run_action_config(post_run_action.kind, post_run_action.config)

        return ExecuteAgentStepConfig(
            request=request,
            agent=ResolvedAgentConfig(
                name=source.name,
                workspace=source.workspace,
                config=merged.config,
                config_format=source.config_format,
            ),
            input=agent_input,
            agent_ref=source.ref,
            context=run_context,
            subject=subject,
            job_profile=job_profile,
            plugin_managed_agent_type=source.plugin_managed_type.type_id if source.plugin_managed_type else None,
            workdir=workdir,
            compute=resolved_env.compute_spec,
            secrets=merged.secrets,
            providers=merged.providers,
            stage_ethos_fileset=stage_ethos_fileset,
            post_run_action=post_run_action,
        )

    @classmethod
    async def compile(
        cls,
        *,
        workspace: str,
        spec: BaseModel,
        entity_client: object,
        job_name: str | None,
        async_sdk: object,
        profile: str | None = None,
        options: dict | None = None,
    ) -> HelixJobSpec:
        del workspace, entity_client, job_name, async_sdk, options
        step_config = ExecuteAgentStepConfig.model_validate(spec)
        # Settled on the spec itself, which is what the job stores, so spec.job_profile
        # names the profile the run actually used.
        step_config.job_profile = profile or step_config.job_profile or "default"

        executor = CPUExecutionProviderSpec(
            profile=step_config.job_profile,
            provider="cpu",
            container=ContainerSpec(
                image=cls._execution_image(step_config.request.image),
                entrypoint=["python", "-m"],
                command=["nemo_agents_plugin.tasks.execute"],
            ),
        )
        # Snapshotted compute -> executor resources, and secret-env refs ->
        # secret-backed step env vars. Both validate the snapshot and raise
        # ``ValueError`` on a bad shape (an unsupported resource key, or a secret
        # env name colliding with a reserved job env var). Surface those as a
        # ``HelixJobCompilationError`` so the jobs create route maps them to a
        # descriptive 422 rather than an opaque 500 (the route's compile wrapper
        # only translates ``HelixJobCompilationError``, not bare ``ValueError``).
        try:
            # Snapshotted compute -> executor resources. Injected only when the
            # environment supplied a compute spec, so the default CPU sizing is
            # left to the jobs backend otherwise.
            resources = _compute_to_resources(step_config.compute)
            # Snapshotted secret-env refs -> secret-backed step env vars. The jobs
            # substrate materializes each value into the process env under
            # ENV_NAME; Fabric and its MCP servers read it by name (env-var-name
            # indirection - see environment_resolution).
            environment = _secret_environment(step_config.secrets)
        except ValueError as exc:
            raise HelixJobCompilationError(str(exc)) from exc

        if resources is not None:
            executor["resources"] = resources

        read_filesets: set[str] = set()
        if step_config.providers:
            if step_config.stage_ethos_fileset:
                read_filesets.add(f"{step_config.agent.workspace}/{ethos_fileset_name(step_config.agent.name)}")
            if step_config.workdir:
                refs = [mount.ref for mount in step_config.workdir.artifact_mounts]
                if step_config.workdir.base_workdir:
                    refs.append(step_config.workdir.base_workdir)
                read_filesets.update(
                    "/".join(parse_fileset_ref(ref, workspace_fallback=step_config.agent.workspace)[:2]) for ref in refs
                )

        return HelixJobSpec(
            steps=[
                HelixJobStep(
                    name="execute-agent",
                    executor=executor,
                    config=step_config.model_dump(mode="json"),
                    environment=environment,
                    gateway_providers=step_config.providers,
                    gateway_read_filesets=sorted(read_filesets),
                )
            ],
        )

    def run(self, config: dict, *, ctx: JobContext, sdk: NemoClient | None = None) -> dict:
        step_config = ExecuteAgentStepConfig.model_validate(config)
        agent_ref = f"{step_config.agent.workspace}/{step_config.agent.name}"
        # Logged before validation so a config that fails to parse still names the agent it belonged to.
        logger.info("Executing agent %s (timeout %gs).", agent_ref, step_config.request.timeout_seconds)

        _validate_agent_config_format(step_config.agent.config_format)
        agent_config = _validate_agent_config(step_config.agent.config)
        # Checked at create time, but against the API server's plugins: the task
        # image can differ, and a stored job can outlive the plugin that provided
        # its action. Resolve it, and validate its config against this image's
        # version of the action, before the agent spends any time or tokens.
        try:
            post_run_action = resolve_post_run_action(step_config.post_run_action.kind)
            validate_post_run_action_config(
                step_config.post_run_action.kind, step_config.post_run_action.config, action=post_run_action
            )
        except Exception as exc:
            # Missing, conflicting, failing to import, or rejecting this config:
            # all mean the action cannot run, so all get the same actionable message.
            raise ValueError(f"Cannot run this job's post-run action, so the agent was not invoked: {exc}") from exc
        # The action sees the config as resolved at create time. Per-run wiring
        # below (telemetry export through this invocation's loopback proxy)
        # edits ``step_config.agent.config`` in place, and an action must neither
        # see addresses that die with the invocation nor alter the step's state.
        post_run_agent_config = copy.deepcopy(step_config.agent.config)

        fabric_dirs = FabricDirectories.create(agent_config, ctx.storage.ephemeral)

        # One loopback proxy serves every way the *agent process* reaches the
        # platform: its inference calls, Relay's trajectory export and its
        # OpenTelemetry exports. This task's own calls -- staging a workdir, saving
        # results -- need none of it; they go through an SDK that authenticates
        # them. The proxy stays open through result saving, so an export posted
        # as the agent exits still lands.
        # A job that opted out of ATIF, or already named its own destination, should
        # not pay for the Fabric plan probe, nor for the proxy that probe would justify.
        exports_telemetry = (
            step_config.request.auto_telemetry
            and wants_intake_atif_export(step_config.agent.config)
            and supports_intake_atif_export(step_config.agent.config, base_dir=fabric_dirs.base)
        )
        # Starting a proxy nothing would use is not free: it resolves the job's
        # credentials up front. A job routing inference through the gateway must
        # fail if its proxy cannot start -- inference has no degraded mode. Any
        # other job with a platform identity may still reach the platform API at
        # any point (to read its own record, list jobs, or submit sub-jobs), so
        # its proxy starts and its origin is published for the agent to call --
        # but, like a telemetry-only job, it degrades to API-less rather than
        # failing when credentials or a port cannot be had, which the optional
        # variant allows. An auth-disabled job has no identity to forward, so the
        # proxy yields ``None`` and callers reach the platform directly as before.
        if routes_inference_through_gateway(agent_config):
            proxy = platform_auth_proxy()
        elif job_has_platform_identity() or exports_telemetry or exports_otlp_to_intake(agent_config):
            proxy = optional_platform_auth_proxy()
        else:
            proxy = nullcontext(None)

        with proxy as proxy_origin:
            if exports_telemetry:
                _configure_intake_telemetry(
                    step_config.agent.config, workspace=ctx.workspace, proxy_origin=proxy_origin
                )
                # Wiring mutates the config mapping, not the model validated above,
                # so re-validate to carry it into what Fabric is handed.
                agent_config = _validate_agent_config(step_config.agent.config)

            # Stage the ethos fileset before the workdir. Staging clears every
            # child of the Fabric base that is not a preserved runtime directory,
            # and the default workspace is one of those children.
            logger.info("Staging stored agent files for %s.", agent_ref)
            _stage_stored_agent_ethos(
                sdk if step_config.stage_ethos_fileset else None,
                workspace=step_config.agent.workspace,
                agent_name=step_config.agent.name,
                agent_config=agent_config,
                base_dir=fabric_dirs.base,
            )

            if step_config.workdir is not None and _has_workdir_inputs(step_config.workdir):
                if sdk is None:
                    raise RuntimeError("sdk is required to stage workdir inputs.")
                logger.info("Staging workdir inputs for agent %s.", agent_ref)
                files_client = FilesClient.from_client(sdk)
                materialize_agent_workdir(step_config.workdir, files_client, fabric_dirs.workspace)

            input_workdir_ref = ctx.results.save(INPUT_WORKDIR_RESULT_NAME, fabric_dirs.workspace)

            logger.info("Invoking agent %s.", agent_ref)
            started_at = time.monotonic()
            try:
                result = asyncio.run(
                    invoke_agent_config_request_once(
                        AgentConfigInvocationRequest(
                            agent_config=rewrite_intake_otlp_endpoints(
                                rewrite_gateway_models(agent_config, proxy_origin), proxy_origin
                            ),
                            # Route the agent's platform base URL through the proxy so its
                            # SDK reaches the platform authenticated as the job's identity.
                            # Injected via the translator's runtime-override layer, not the
                            # agent config, so the task process's direct URL cannot clobber it.
                            proxy_origin=proxy_origin,
                            input=step_config.input,
                            base_dir=fabric_dirs.base,
                            request_id=ctx.job_id,
                            caller_context=_caller_context(step_config.context, ctx=ctx, agent_ref=agent_ref),
                            timeout_seconds=step_config.request.timeout_seconds,
                            observe_progress=True,
                            atif_extra=_trace_tags(ctx.job_id, step_config.request.schedule),
                        )
                    )
                )
            except Exception as error:
                # Fabric never produced a result, so the agent's own stderr is the
                # only account of how far it got, if anywhere.
                logger.exception(
                    "Fabric invocation failed for agent %s after %.1fs.", agent_ref, time.monotonic() - started_at
                )
                _log_agent_stderr(fabric_dirs.artifacts)
                self._save_fabric_error_results(
                    ctx, workspace_dir=fabric_dirs.workspace, artifacts_dir=fabric_dirs.artifacts, error=error
                )
                raise

            logger.info(
                "Agent %s returned status=%s after %.1fs.", agent_ref, result.status, time.monotonic() - started_at
            )

            usage = fabric_output_token_usage(result.output)
            if usage is not None:
                ctx.usage.report_totals(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens)

            fabric_run_result_ref = _save_json_result(
                ctx,
                FABRIC_RUN_RESULT_NAME,
                ctx.storage.ephemeral / FABRIC_RUN_RESULT_FILENAME,
                asdict(result),
            )
            output_workdir_ref = ctx.results.save(OUTPUT_WORKDIR_RESULT_NAME, fabric_dirs.workspace)
            output_artifacts_ref = ctx.results.save(OUTPUT_ARTIFACTS_RESULT_NAME, fabric_dirs.artifacts)
            status = "completed" if result.status in SUCCESSFUL_FABRIC_STATUSES else "failed"
            if status == "completed":
                try:
                    post_run_action().after_invoke(
                        PostRunActionContext(
                            ctx=ctx,
                            config=step_config.post_run_action.config,
                            agent_name=step_config.agent.name,
                            agent_config=post_run_agent_config,
                            fabric_result=result,
                            run_context=copy.deepcopy(step_config.context),
                        )
                    )
                except Exception:
                    logger.exception("Post-run action %r failed.", step_config.post_run_action.kind)
                    raise
            else:
                # A Fabric result that *reports* failure is not an exception here,
                # so this is the only place the reason is stated. Without it the
                # step exits non-zero having logged nothing at all, and the cause
                # is only reachable by downloading the saved artifacts.
                logger.error(
                    "Agent %s failed: fabric_status=%s error=%s (runtime_id=%s invocation_id=%s). "
                    "Fabric run result: %s. Agent stdout/stderr: %s",
                    agent_ref,
                    result.status,
                    result.error,
                    result.runtime_id,
                    result.invocation_id,
                    fabric_run_result_ref.artifact_url,
                    output_artifacts_ref.artifact_url,
                )
                _log_agent_stderr(fabric_dirs.artifacts)

            output = {
                "status": status,
                "agent": agent_ref,
                "fabric_status": result.status,
                "runtime_id": result.runtime_id,
                "invocation_id": result.invocation_id,
                "request_id": result.request_id,
                "input_workdir": input_workdir_ref.model_dump(),
                "output_workdir": output_workdir_ref.model_dump(),
                "output_artifacts": output_artifacts_ref.model_dump(),
                "fabric_run_result": fabric_run_result_ref.model_dump(),
            }
            return output

    def _save_fabric_error_results(
        self,
        ctx: JobContext,
        *,
        workspace_dir: Path,
        artifacts_dir: Path,
        error: Exception,
    ) -> None:
        cause = error.__cause__
        payload = {
            "type": type(error).__name__,
            "message": str(error),
            "fabric_status": "timeout" if isinstance(error, (TimeoutError, FabricRuntimeTimeoutError)) else "error",
            "cause_type": type(cause).__name__ if cause is not None else None,
            "cause_message": str(cause) if cause is not None else None,
        }
        for name, path in (
            (OUTPUT_WORKDIR_RESULT_NAME, workspace_dir),
            (OUTPUT_ARTIFACTS_RESULT_NAME, artifacts_dir),
        ):
            try:
                if path.exists():
                    ctx.results.save(name, path)
            except Exception:
                logger.warning("Failed to save %s after Fabric invocation error.", name, exc_info=True)
        try:
            _save_json_result(ctx, FABRIC_ERROR_RESULT_NAME, ctx.storage.ephemeral / FABRIC_ERROR_FILENAME, payload)
        except Exception:
            logger.warning("Failed to save Fabric error result.", exc_info=True)


def _log_agent_stderr(artifacts_dir: Path) -> None:
    """Log the agent process's captured stderr after a run that failed.

    Fabric runs the agent as its own process and redirects its streams to files
    under the artifacts directory, so nothing it logs reaches the task
    container's stdout. Only stderr is worth reading: the stdout file is the
    adapter's protocol channel - a single JSON response, already saved as
    ``fabric_run_result`` - and the lifecycle harness redirects the agent's own
    stdout into stderr anyway, so nothing is lost by ignoring it.

    Read on failure only. A healthy run's execution record belongs in telemetry,
    which carries it live and structured; this exists for what telemetry cannot
    see - a failure before the agent started and produced any spans, an export
    that never landed, a process that died.

    Best-effort: it runs on an already-failing path and must never replace the
    error that got us here.
    """
    try:
        # Safe to run over an agent-writable tree: pathlib's ``**`` does not
        # follow symlinks, so a symlink loop cannot make this hang.
        paths = sorted(artifacts_dir.rglob(_AGENT_STDERR_FILENAME))
    except OSError as error:
        logger.warning("Could not search %s for agent stderr: %s", artifacts_dir, error)
        return
    if len(paths) > _MAX_LOGGED_STDERR_FILES:
        logger.warning(
            "Found %d agent stderr files under %s; logging the first %d.",
            len(paths),
            artifacts_dir,
            _MAX_LOGGED_STDERR_FILES,
        )
        paths = paths[:_MAX_LOGGED_STDERR_FILES]
    for path in paths:
        try:
            tail = _read_stderr_tail(path)
        except OSError as error:
            logger.warning("Could not read agent stderr at %s: %s", path, error)
            continue
        if not tail.text.strip():
            logger.warning("Agent stderr at %s was empty.", path)
            continue
        if tail.omitted_bytes:
            logger.error(
                "Agent stderr (%s, last %d bytes; %d earlier bytes omitted - the saved artifact has "
                "the whole stream):\n%s",
                path,
                tail.read_bytes,
                tail.omitted_bytes,
                tail.text,
            )
        else:
            logger.error("Agent stderr (%s):\n%s", path, tail.text)


def _caller_context(context: dict[str, Any], *, ctx: JobContext, agent_ref: str) -> dict[str, Any]:
    """Build the Fabric request context: the caller's own keys, plus the platform's under a reserved key."""
    return {
        **context,
        NEMO_HELIX_CONTEXT_KEY: {
            "job_id": ctx.job_id,
            "job_workspace": ctx.workspace,
            "agent": agent_ref,
        },
    }


class _StderrTail(NamedTuple):
    """What was read from an agent stderr file, in bytes rather than characters."""

    text: str
    read_bytes: int
    omitted_bytes: int


def _read_stderr_tail(path: Path) -> _StderrTail:
    """Return *path*'s contents and how many leading bytes were dropped.

    Takes the tail rather than the head when a stream exceeds the cap: a file
    that large means the agent ran a long while before failing, so the failure
    is at the end. A run that fails early writes little and is never truncated,
    which is where the beginning would have mattered.

    The file type is not taken on trust, because the artifacts directory is
    agent-writable and a size check alone is not a bound: a ``stderr.txt``
    symlinked to ``/dev/zero`` reports ``st_size`` 0, passes any cap, and then
    reads forever, and a FIFO of that name would block this task indefinitely
    while it is trying to report a failure. ``O_NOFOLLOW`` refuses a symlinked
    final component, ``O_NONBLOCK`` keeps a FIFO from blocking the open, and
    the ``fstat`` below rejects anything that is not a regular file - checked
    on the open descriptor so the answer cannot change underneath us.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{path} is not a regular file")
        size = info.st_size
        if size > _MAX_LOGGED_STDERR_BYTES:
            handle.seek(size - _MAX_LOGGED_STDERR_BYTES)
        # Bounded by the cap regardless of what ``st_size`` claimed, so a file
        # that lied about its size or grew mid-read still cannot run away.
        chunk = handle.read(_MAX_LOGGED_STDERR_BYTES)
    return _StderrTail(
        text=chunk.decode("utf-8", errors="replace"),
        read_bytes=len(chunk),
        omitted_bytes=max(0, size - len(chunk)),
    )


class _AgentSource(BaseModel):
    """The agent definition to execute, however the request supplied it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    workspace: str
    config: dict[str, Any]
    config_format: str
    ref: str | None = None
    """``workspace/name`` of the Agent entity, or None for an inline agent."""
    context_schema: dict[str, Any] | None = None
    default_input: str | None = None
    post_run_actions: set[str] | None = None
    """Kinds the Agent entity allows, or None for an inline agent, which declares none."""
    plugin_managed_type: PluginManagedAgentType | None = None
    """The agent's plugin-managed agent type, or None when it is not plugin-managed."""


def _resolve_input(requested: str | None, source: _AgentSource) -> str:
    """Return the prompt the run uses, rejecting a request that has none."""
    if requested is not None:
        return requested
    if source.default_input is not None:
        return source.default_input
    if source.ref is None:
        raise ValueError("'input' is required for an inline agent.")
    raise ValueError(f"'input' is required: agent '{source.ref}' declares no default_input.")


def _resolve_post_run_action_config(
    requested: PostRunActionConfig | None, declared: set[str] | None
) -> PostRunActionConfig:
    """Pick the run's post-run action from the request and the agent's declaration.

    An inline agent declares nothing, so its run may name any installed kind
    and defaults to noop. An entity's run is held to the declared kinds; when
    it names none, noop is chosen if declared, else the only declared kind,
    and a declaration offering several real actions makes the caller choose.
    """
    if declared is None:
        return requested or _make_noop_post_run_action_config()
    if requested is not None:
        if requested.kind not in declared:
            allowed = ", ".join(sorted(declared))
            raise ValueError(
                f"Post-run action {requested.kind!r} is not one this agent declares. Declared post-run actions: "
                f"{allowed}."
            )
        return requested
    if NOOP_POST_RUN_ACTION_KIND in declared:
        return _make_noop_post_run_action_config()
    if len(declared) == 1:
        return PostRunActionConfig(kind=next(iter(declared)))
    allowed = ", ".join(sorted(declared))
    raise ValueError(f"This agent declares several post-run actions; set post_run_action.kind to one of: {allowed}.")


async def _resolve_agent_source(
    agent: str | AgentInline,
    *,
    workspace: str,
    entity_client: Any,
) -> _AgentSource:
    """Resolve the request's agent arm into one shape the rest of ``to_spec`` uses.

    An inline config is not persisted anywhere: it is validated here so a bad
    definition fails on the create request, then snapshotted onto the step config
    exactly as an entity-backed config is. Its name comes from the config itself
    and it is attributed to the job's workspace.

    NOTE: an inline config is currently gated only by the job's own
    ``agents.execute.create`` permission, whereas reaching the same outcome
    through an entity additionally requires ``agents.agents.create``. Closing
    that gap needs a body-conditional permission, which the shared jobs route
    factory has no hook for today.
    """
    if isinstance(agent, AgentInline):
        # Format and non-emptiness are already enforced by
        # ``ExecuteAgentJobConfig._validate_agent``; this is the spec check.
        try:
            inline_config = AgentConfig.model_validate(agent.config)
        except Exception as exc:
            raise ValueError(f"Inline agent config is invalid: {exc}") from exc
        return _AgentSource(
            name=inline_config.name,
            workspace=workspace,
            config=agent.config,
            config_format=agent.config_format,
            context_schema=agent.context_schema,
        )

    agent_ref = parse_entity_ref(agent, default_workspace=workspace)
    try:
        entity = await entity_client.get(Agent, name=agent_ref.name, workspace=agent_ref.workspace)
    except NemoEntityNotFoundError as exc:
        raise ValueError(f"Agent '{agent}' not found.") from exc
    # A plugin-managed agent stores no config: run what its installed type
    # supplies, refusing one whose type is missing or broken. Off the event
    # loop: loading a type may scan installed adapter manifests.
    plugin_managed_type = await asyncio.to_thread(plugin_managed_agent_type_for, entity)
    if plugin_managed_type is not None:
        entity = derive_agent_of_type(entity, plugin_managed_type)
    return _AgentSource(
        name=entity.name,
        workspace=entity.workspace,
        config=entity.config,
        config_format=entity.config_format,
        ref=f"{entity.workspace}/{entity.name}",
        context_schema=entity.context_schema,
        default_input=entity.default_input,
        post_run_actions=entity.post_run_actions,
        plugin_managed_type=plugin_managed_type,
    )


async def _prepare_plugin_managed_run(
    type_cls: PluginManagedAgentType,
    raw_context: dict[str, Any],
    *,
    workspace: str,
    client: AsyncNemoClient,
) -> PreparedRun[BaseModel]:
    """Resolve the caller's context into the run's, with the type's ``prepare``, as the caller.

    *raw_context* has already matched the type's ``context_schema``. Errors the
    caller can act on become ``ValueError`` (a 422 on the create request), and a
    resource the caller may not read becomes ``PermissionError`` (a 403).
    """
    try:
        context = type_cls.context_model.model_validate(raw_context)
    except ValidationError as exc:
        raise ValueError(f"context does not match the agent's context_schema: {exc}") from exc
    try:
        prepared = await type_cls.prepare(context, workspace=workspace, client=client)
    except PluginManagedAgentInputError as exc:
        raise ValueError(str(exc)) from exc
    except PermissionDeniedError as exc:
        raise PermissionError(str(exc)) from exc

    # A guard against plugin bugs: what reaches the adapter must parse as the
    # type says it will, and survive the JSON round trip through the job spec.
    if not isinstance(prepared, PreparedRun) or not isinstance(prepared.context, type_cls.prepared_context_model):
        raise ValueError(
            f"Plugin-managed agent type {type_cls.type_id!r} is broken: prepare() must return a PreparedRun whose "
            f"context is a {type_cls.prepared_context_model.__name__}."
        )
    try:
        type_cls.prepared_context_model.model_validate(prepared.context.model_dump(mode="json"))
    except ValidationError as exc:
        raise ValueError(
            f"Plugin-managed agent type {type_cls.type_id!r} is broken: prepare() returned an invalid context: {exc}"
        ) from exc
    return prepared


def _has_workdir_inputs(workdir: AgentWorkdir) -> bool:
    return workdir.base_workdir is not None or bool(workdir.artifact_mounts)


def _secret_environment(secrets: dict[str, str]) -> list[EnvironmentVariable]:
    """Compile snapshotted secret-env refs into secret-backed step env vars.

    Each ``ENV_NAME -> "workspace/secret"`` entry becomes an
    ``EnvironmentVariable`` whose value is populated from the referenced Secret.
    A secret env name must never shadow a platform-injected env var (the jobs
    substrate or agent-execution env - see ``_RESERVED_ENV_VAR_NAMES``): the
    resolved value would clobber platform state, so reject the collision here.
    """
    if not secrets:
        return []

    reserved = sorted(name for name in secrets if name in _RESERVED_ENV_VAR_NAMES)
    if reserved:
        raise ValueError(
            f"Secret env var(s) {', '.join(reserved)} collide with reserved job env var name(s). "
            f"Reserved names: {', '.join(sorted(_RESERVED_ENV_VAR_NAMES))}."
        )

    return [
        EnvironmentVariable(name=env_name, from_secret=EnvironmentVariableFromSecret(name=ref))
        for env_name, ref in secrets.items()
    ]


def _compute_to_resources(compute: ComputeSpecInline | None) -> ResourcesSpec | None:
    """Map a snapshotted agents ComputeSpec onto the jobs executor ResourcesSpec.

    Agents ``ComputeResources`` express requests/limits the Kubernetes way -
    ``cpu``/``memory`` scalars plus a ``nvidia.com/gpu`` GPU count. The jobs
    executor's ``ResourcesSpec`` instead carries ``cpu``/``memory`` under
    ``limits``/``requests`` and a top-level integer ``num_gpus``. We translate
    ``cpu``/``memory`` through and lift ``nvidia.com/gpu`` into ``num_gpus``,
    preferring the limits count and falling back to requests. Any other k8s
    resource key has no home on ``ResourcesSpec`` and would be silently dropped,
    so it is rejected instead.
    """
    if compute is None:
        return None

    resources = compute.resources
    _reject_unsupported_resource_keys(resources.limits, "limits")
    _reject_unsupported_resource_keys(resources.requests, "requests")

    spec: dict[str, Any] = {}
    limits = _cpu_memory_spec(resources.limits)
    if limits is not None:
        spec["limits"] = limits
    requests = _cpu_memory_spec(resources.requests)
    if requests is not None:
        spec["requests"] = requests

    num_gpus = _gpu_count(resources.limits, resources.requests)
    if num_gpus is not None:
        spec["num_gpus"] = num_gpus

    return ResourcesSpec(**spec) if spec else None


def _reject_unsupported_resource_keys(resource_map: dict[str, str], where: str) -> None:
    unsupported = sorted(key for key in resource_map if key not in _SUPPORTED_RESOURCE_KEYS)
    if unsupported:
        raise ValueError(
            f"Unsupported compute resource key(s) in {where}: {', '.join(unsupported)}. "
            f"agents.execute jobs support only {', '.join(sorted(_SUPPORTED_RESOURCE_KEYS))}."
        )


def _cpu_memory_spec(resource_map: dict[str, str]) -> ResourcesLimitsSpec | None:
    # ``ResourcesLimitsSpec`` and ``ResourcesRequestsSpec`` are the same
    # plugin-owned compute resource spec; one builder covers both sides.
    spec: dict[str, str] = {}
    if "cpu" in resource_map:
        spec["cpu"] = resource_map["cpu"]
    if "memory" in resource_map:
        spec["memory"] = resource_map["memory"]
    return ResourcesLimitsSpec(**spec) if spec else None


def _gpu_count(limits: dict[str, str], requests: dict[str, str]) -> int | None:
    raw = limits.get(_GPU_RESOURCE_KEY, requests.get(_GPU_RESOURCE_KEY))
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {_GPU_RESOURCE_KEY!r} value {raw!r}; expected an integer GPU count.") from exc


def _save_json_result(ctx: JobContext, name: str, path: Path, payload: dict[str, Any]) -> ResultRef:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return ctx.results.save(name, path)


def _validate_agent_config_format(config_format: str) -> None:
    if config_format != FABRIC_AGENT_CONFIG_FORMAT:
        raise ValueError(
            f"Config format {config_format!r} is not supported; "
            f"agents.execute jobs only support {FABRIC_AGENT_CONFIG_FORMAT!r}."
        )


def _configure_intake_telemetry(
    agent_config: dict[str, Any],
    *,
    workspace: str,
    proxy_origin: str | None,
) -> None:
    """Wire the agent's trajectory export to Intake for this job.

    Runs here rather than at create time because only the task knows where the
    export can reach: the loopback proxy it is running for this invocation, or
    -- on a platform with auth disabled, where there is no proxy -- the
    ``NHX_BASE_URL`` the Jobs service rewrote for this pod.

    No credential travels with the config. The proxy authenticates each export
    as it forwards it, which both keeps the bearer out of artifacts Fabric
    uploads as a job result and lets a job outlive any single access token.
    """
    base_url = proxy_origin or os.environ.get(NHX_BASE_URL_ENVVAR)
    if not base_url:
        logger.warning("%s is not set; the agent will run untraced.", NHX_BASE_URL_ENVVAR)
        return

    configure_intake_atif_export(agent_config, workspace=workspace, base_url=base_url)


def _reject_context_the_adapter_drops(agent_config: AgentConfig, *, agent_label: str) -> None:
    """Fail the create request when the agent's adapter would never see the job's context.

    The run would otherwise complete normally on a model that never saw the
    parameters, spending its tokens on an answer the caller can't use.
    """
    unaware = context_unaware_harness(agent_config)
    if unaware is None:
        return
    harness_name, adapter_id = unaware
    raise ValueError(
        f"Agent '{agent_label}' runs harness {harness_name!r} ({adapter_id}), which does not read the request "
        f"context, so 'context' would never reach the agent. {CONTEXT_UNAWARE_HINT}"
    )


def _validate_agent_config(config: dict, *, check_adapters: bool = True) -> AgentConfig:
    agent_config = AgentConfig.model_validate(config)
    if agent_config.environment.provider != "local":
        raise ValueError("agents.execute jobs only support local Fabric environments.")
    if check_adapters:
        validate_harness_kinds(agent_config)

    return agent_config


def _stage_stored_agent_ethos(
    sdk: NemoClient | None,
    *,
    workspace: str,
    agent_name: str,
    agent_config: AgentConfig,
    base_dir: Path,
) -> None:
    """Download ``{agent}-ethos`` into the Fabric base before the workdir is materialized.

    A missing fileset is not fatal on its own. ``stage_fabric_ethos_dir`` still
    rejects a config whose ``skills.paths`` do not resolve in what was staged.
    With no SDK there is nothing to download, and the same validation applies.
    """

    async def _stage() -> None:
        config = agent_config.model_dump(mode="json")
        if sdk is None:
            await stage_fabric_ethos_dir(
                workspace=workspace,
                agent_name=agent_name,
                agent_config=config,
                base_dir=base_dir,
                files_client=None,
            )
            return
        async with sdk.to_async() as async_client:
            await stage_fabric_ethos_dir(
                workspace=workspace,
                agent_name=agent_name,
                agent_config=config,
                base_dir=base_dir,
                files_client=AsyncFilesClient.from_client(async_client),
            )

    asyncio.run(_stage())
