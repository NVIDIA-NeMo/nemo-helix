# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Typed endpoint definitions for the Agents service."""

from __future__ import annotations

from abc import abstractmethod

from nemo_helix_plugin.agents.types import (
    Agent,
    AgentComputeSpec,
    AgentDeployment,
    AgentEnvironment,
    AgentEnvironmentSpec,
    AgentJob,
    AgentJobCollection,
    AgentJobLog,
    AgentJobLogsQueryParams,
    AgentJobRequest,
    AgentJobResult,
    AgentJobResultListResponse,
    AgentJobStatusResponse,
    AgentSchedule,
    AgentSession,
    CreateAgentDeploymentRequest,
    CreateComputeSpecRequest,
    CreateEnvironmentRequest,
    CreateEnvironmentSpecRequest,
    CreateExecuteJobRequest,
    CreateSampleAgentRequest,
    CreateScheduleRequest,
    CreateSessionRequest,
    CreateSkillRequest,
    DeploymentLogsQueryParams,
    DeploymentLogsResponse,
    DeploymentModeList,
    InvokeAgentRequest,
    JsonMap,
    JsonObject,
    ListAgentJobResultsQueryParams,
    ListAgentJobsQueryParams,
    ListAgentsQueryParams,
    ListDeploymentsQueryParams,
    ListEnvironmentResourcesQueryParams,
    ListSchedulesQueryParams,
    ListSessionsQueryParams,
    LogLine,
    PluginManagedAgentTypeInfo,
    PostRunActionInfo,
    RedeployLockQueryParams,
    RegisterAgentRequest,
    SampleAgentStreamEvent,
    ScheduleRun,
    Skill,
)
from nemo_helix_plugin.client.endpoint import delete, get, patch, post, put
from nemo_helix_plugin.client.types import BinaryContent, CursorPagination, Paginated, PreparedRequest, Stream

_PREFIX = "/apis/agents/v2/workspaces/{workspace}"
_AGENTS = f"{_PREFIX}/agents"
_DEPLOYMENTS = f"{_PREFIX}/deployments"
_SESSIONS = f"{_PREFIX}/sessions"
_ENVIRONMENT_SPECS = f"{_PREFIX}/environment-specs"
_ENVIRONMENTS = f"{_PREFIX}/environments"
_COMPUTE_SPECS = f"{_PREFIX}/compute-specs"
_SKILLS = f"{_PREFIX}/skills"
_SCHEDULES = f"{_PREFIX}/schedules"
_EXECUTE_JOBS = f"{_PREFIX}/jobs/execute"
_JOBS = f"{_PREFIX}/jobs/{{collection}}"
_SAMPLE_AGENT = "/apis/agents/v2/sample-agent"
_POST_RUN_ACTIONS = "/apis/agents/v2/post-run-actions"
_PLUGIN_MANAGED_AGENT_TYPES = f"{_PREFIX}/plugin-managed-agent-types"


@post(_SAMPLE_AGENT)
@abstractmethod
def create_sample_agent(*, body: CreateSampleAgentRequest) -> Stream[SampleAgentStreamEvent]: ...


@get(_POST_RUN_ACTIONS)
@abstractmethod
def list_post_run_actions() -> list[PostRunActionInfo]: ...


@get(_PLUGIN_MANAGED_AGENT_TYPES)
@abstractmethod
def list_plugin_managed_agent_types(*, workspace: str | None = None) -> list[PluginManagedAgentTypeInfo]: ...


# ---------------------------------------------------------------------------
# Agent CRUD
# ---------------------------------------------------------------------------


@get(f"{_AGENTS}/{{name}}")
@abstractmethod
def get_agent(*, workspace: str | None = None, name: str) -> Agent: ...


@get(_AGENTS)
@abstractmethod
def list_agents(
    *, workspace: str | None = None, query_params: ListAgentsQueryParams | None = None
) -> Paginated[Agent]: ...


def _get_agent_on_conflict(body: RegisterAgentRequest, workspace: str | None) -> PreparedRequest[Agent]:
    """Build the retrieve request replayed when ``register_agent(exist_ok=True)`` 409s."""
    return get_agent(name=body.name, workspace=workspace)


@post(_AGENTS, get_on_conflict=_get_agent_on_conflict)
@abstractmethod
def register_agent(
    *,
    workspace: str | None = None,
    body: RegisterAgentRequest,
    exist_ok: bool = False,
    query_params: RedeployLockQueryParams | None = None,
) -> Agent: ...


@delete(f"{_AGENTS}/{{name}}")
@abstractmethod
def delete_agent(
    *, workspace: str | None = None, name: str, query_params: RedeployLockQueryParams | None = None
) -> None: ...


@put(f"{_AGENTS}/{{name}}/redeploy-locks/{{lock_id}}")
@abstractmethod
def acquire_redeploy_lock(*, workspace: str | None = None, name: str, lock_id: str) -> None: ...


@patch(f"{_AGENTS}/{{name}}/redeploy-locks/{{lock_id}}")
@abstractmethod
def renew_redeploy_lock(*, workspace: str | None = None, name: str, lock_id: str) -> None: ...


@delete(f"{_AGENTS}/{{name}}/redeploy-locks/{{lock_id}}")
@abstractmethod
def release_redeploy_lock(*, workspace: str | None = None, name: str, lock_id: str) -> None: ...


# ---------------------------------------------------------------------------
# Agent deployment CRUD + logs
# ---------------------------------------------------------------------------


@get(f"{_DEPLOYMENTS}/{{name}}")
@abstractmethod
def get_deployment(*, workspace: str | None = None, name: str) -> AgentDeployment: ...


@get(_DEPLOYMENTS)
@abstractmethod
def list_deployments(
    *, workspace: str | None = None, query_params: ListDeploymentsQueryParams | None = None
) -> Paginated[AgentDeployment]: ...


@post(_DEPLOYMENTS)
@abstractmethod
def create_deployment(
    *,
    workspace: str | None = None,
    body: CreateAgentDeploymentRequest,
    query_params: RedeployLockQueryParams | None = None,
) -> AgentDeployment: ...


@delete(f"{_DEPLOYMENTS}/{{name}}")
@abstractmethod
def delete_deployment(
    *, workspace: str | None = None, name: str, query_params: RedeployLockQueryParams | None = None
) -> None: ...


@get(f"{_PREFIX}/deployment-modes")
@abstractmethod
def list_deployment_modes(*, workspace: str | None = None) -> DeploymentModeList: ...


@get(f"{_DEPLOYMENTS}/{{name}}/logs")
@abstractmethod
def get_deployment_logs(
    *, workspace: str | None = None, name: str, query_params: DeploymentLogsQueryParams | None = None
) -> DeploymentLogsResponse: ...


@get(f"{_DEPLOYMENTS}/{{name}}/logs/stream")
@abstractmethod
def stream_deployment_logs(*, workspace: str | None = None, name: str) -> Stream[LogLine]: ...


# ---------------------------------------------------------------------------
# Agent sessions
# ---------------------------------------------------------------------------


@post(_SESSIONS)
@abstractmethod
def create_session(*, workspace: str | None = None, body: CreateSessionRequest) -> AgentSession: ...


@get(_SESSIONS)
@abstractmethod
def list_sessions(
    *, workspace: str | None = None, query_params: ListSessionsQueryParams | None = None
) -> Paginated[AgentSession]: ...


@get(f"{_SESSIONS}/{{name}}")
@abstractmethod
def get_session(*, workspace: str | None = None, name: str) -> AgentSession: ...


@post(f"{_SESSIONS}/{{name}}/close")
@abstractmethod
def close_session(*, workspace: str | None = None, name: str) -> AgentSession: ...


@delete(f"{_SESSIONS}/{{name}}")
@abstractmethod
def delete_session(*, workspace: str | None = None, name: str) -> None: ...


# ---------------------------------------------------------------------------
# Environment, environment-spec, and compute-spec CRUD
# ---------------------------------------------------------------------------


@post(_ENVIRONMENT_SPECS)
@abstractmethod
def create_environment_spec(
    *, workspace: str | None = None, body: CreateEnvironmentSpecRequest
) -> AgentEnvironmentSpec: ...


@get(_ENVIRONMENT_SPECS)
@abstractmethod
def list_environment_specs(
    *, workspace: str | None = None, query_params: ListEnvironmentResourcesQueryParams | None = None
) -> Paginated[AgentEnvironmentSpec]: ...


@get(f"{_ENVIRONMENT_SPECS}/{{name}}")
@abstractmethod
def get_environment_spec(*, workspace: str | None = None, name: str) -> AgentEnvironmentSpec: ...


@delete(f"{_ENVIRONMENT_SPECS}/{{name}}")
@abstractmethod
def delete_environment_spec(*, workspace: str | None = None, name: str) -> None: ...


@post(_ENVIRONMENTS)
@abstractmethod
def create_environment(*, workspace: str | None = None, body: CreateEnvironmentRequest) -> AgentEnvironment: ...


@get(_ENVIRONMENTS)
@abstractmethod
def list_environments(
    *, workspace: str | None = None, query_params: ListEnvironmentResourcesQueryParams | None = None
) -> Paginated[AgentEnvironment]: ...


@get(f"{_ENVIRONMENTS}/{{name}}")
@abstractmethod
def get_environment(*, workspace: str | None = None, name: str) -> AgentEnvironment: ...


@delete(f"{_ENVIRONMENTS}/{{name}}")
@abstractmethod
def delete_environment(*, workspace: str | None = None, name: str) -> None: ...


@post(_COMPUTE_SPECS)
@abstractmethod
def create_compute_spec(*, workspace: str | None = None, body: CreateComputeSpecRequest) -> AgentComputeSpec: ...


@get(_COMPUTE_SPECS)
@abstractmethod
def list_compute_specs(
    *, workspace: str | None = None, query_params: ListEnvironmentResourcesQueryParams | None = None
) -> Paginated[AgentComputeSpec]: ...


@get(f"{_COMPUTE_SPECS}/{{name}}")
@abstractmethod
def get_compute_spec(*, workspace: str | None = None, name: str) -> AgentComputeSpec: ...


@delete(f"{_COMPUTE_SPECS}/{{name}}")
@abstractmethod
def delete_compute_spec(*, workspace: str | None = None, name: str) -> None: ...


# ---------------------------------------------------------------------------
# Skill CRUD
# ---------------------------------------------------------------------------


@post(_SKILLS)
@abstractmethod
def create_skill(*, workspace: str | None = None, body: CreateSkillRequest) -> Skill: ...


@get(_SKILLS)
@abstractmethod
def list_skills(
    *, workspace: str | None = None, query_params: ListEnvironmentResourcesQueryParams | None = None
) -> Paginated[Skill]: ...


@get(f"{_SKILLS}/{{name}}")
@abstractmethod
def get_skill(*, workspace: str | None = None, name: str) -> Skill: ...


@delete(f"{_SKILLS}/{{name}}")
@abstractmethod
def delete_skill(*, workspace: str | None = None, name: str) -> None: ...


# ---------------------------------------------------------------------------
# Schedule CRUD
# ---------------------------------------------------------------------------


@post(_SCHEDULES)
@abstractmethod
def create_schedule(*, workspace: str | None = None, body: CreateScheduleRequest) -> AgentSchedule: ...


@get(_SCHEDULES)
@abstractmethod
def list_schedules(
    *, workspace: str | None = None, query_params: ListSchedulesQueryParams | None = None
) -> Paginated[AgentSchedule]: ...


@get(f"{_SCHEDULES}/{{name}}")
@abstractmethod
def get_schedule(*, workspace: str | None = None, name: str) -> AgentSchedule: ...


@delete(f"{_SCHEDULES}/{{name}}")
@abstractmethod
def delete_schedule(*, workspace: str | None = None, name: str) -> None: ...


@post(f"{_SCHEDULES}/{{name}}/run")
@abstractmethod
def run_schedule(*, workspace: str | None = None, name: str) -> ScheduleRun: ...


@post(f"{_SCHEDULES}/{{name}}/pause")
@abstractmethod
def pause_schedule(*, workspace: str | None = None, name: str) -> AgentSchedule: ...


@post(f"{_SCHEDULES}/{{name}}/resume")
@abstractmethod
def resume_schedule(*, workspace: str | None = None, name: str) -> AgentSchedule: ...


# ---------------------------------------------------------------------------
# Gateway invocation
# ---------------------------------------------------------------------------


@post(f"{_AGENTS}/{{name}}/-/v1/chat/completions")
@abstractmethod
def invoke_agent(*, workspace: str | None = None, name: str, body: InvokeAgentRequest) -> JsonMap: ...


@post(f"{_DEPLOYMENTS}/{{name}}/-/v1/chat/completions")
@abstractmethod
def invoke_deployment(*, workspace: str | None = None, name: str, body: InvokeAgentRequest) -> JsonMap: ...


# ---------------------------------------------------------------------------
# agents.execute jobs
# ---------------------------------------------------------------------------


@post(_EXECUTE_JOBS)
@abstractmethod
def create_execute_job(*, workspace: str | None = None, body: CreateExecuteJobRequest) -> JsonObject: ...


@get(f"{_EXECUTE_JOBS}/{{name}}")
@abstractmethod
def get_execute_job(*, workspace: str | None = None, name: str) -> JsonObject: ...


@get(f"{_EXECUTE_JOBS}/{{name}}/results")
@abstractmethod
def list_execute_job_results(*, workspace: str | None = None, name: str) -> JsonObject: ...


# ---------------------------------------------------------------------------
# Agents job collections
# ---------------------------------------------------------------------------


@post(_JOBS)
@abstractmethod
def create_agent_job(
    *, workspace: str | None = None, collection: AgentJobCollection, body: AgentJobRequest
) -> AgentJob: ...


@get(_JOBS)
@abstractmethod
def list_agent_jobs(
    *,
    workspace: str | None = None,
    collection: AgentJobCollection,
    query_params: ListAgentJobsQueryParams | None = None,
) -> Paginated[AgentJob]: ...


@get(f"{_JOBS}/{{name}}")
@abstractmethod
def get_agent_job(*, workspace: str | None = None, collection: AgentJobCollection, name: str) -> AgentJob: ...


@delete(f"{_JOBS}/{{name}}")
@abstractmethod
def delete_agent_job(*, workspace: str | None = None, collection: AgentJobCollection, name: str) -> None: ...


@post(f"{_JOBS}/{{name}}/cancel")
@abstractmethod
def cancel_agent_job(*, workspace: str | None = None, collection: AgentJobCollection, name: str) -> AgentJob: ...


@get(f"{_JOBS}/{{name}}/logs")
@abstractmethod
def list_agent_job_logs(
    *,
    workspace: str | None = None,
    collection: AgentJobCollection,
    name: str,
    query_params: AgentJobLogsQueryParams | None = None,
) -> Paginated[AgentJobLog, CursorPagination]: ...


@get(f"{_JOBS}/{{name}}/results")
@abstractmethod
def list_agent_job_results(
    *,
    workspace: str | None = None,
    collection: AgentJobCollection,
    name: str,
    query_params: ListAgentJobResultsQueryParams | None = None,
) -> AgentJobResultListResponse: ...


@get(f"{_JOBS}/{{name}}/status")
@abstractmethod
def get_agent_job_status(
    *, workspace: str | None = None, collection: AgentJobCollection, name: str
) -> AgentJobStatusResponse: ...


@get(f"{_JOBS}/{{job}}/results/{{name}}")
@abstractmethod
def get_agent_job_result(
    *, workspace: str | None = None, collection: AgentJobCollection, job: str, name: str
) -> AgentJobResult: ...


@get(f"{_JOBS}/{{job}}/results/{{name}}/download")
@abstractmethod
def download_agent_job_result(
    *, workspace: str | None = None, collection: AgentJobCollection, job: str, name: str
) -> BinaryContent: ...
