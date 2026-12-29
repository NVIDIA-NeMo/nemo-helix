# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for Agents service endpoint definitions."""

from __future__ import annotations

import json
from typing import get_args, get_origin

import pytest
from nemo_helix_plugin.agents import endpoints
from nemo_helix_plugin.agents.types import (
    Agent,
    AgentComputeSpec,
    AgentDeployment,
    AgentEnvironment,
    AgentEnvironmentSpec,
    AgentJob,
    AgentJobCollection,
    AgentJobLog,
    AgentJobRequest,
    AgentJobResultListResponse,
    AgentJobStatusResponse,
    AgentSchedule,
    AgentSession,
    CreateComputeSpecRequest,
    CreateDeploymentRequest,
    CreateEnvironmentRequest,
    CreateEnvironmentSpecRequest,
    CreateExecuteJobRequest,
    CreateScheduleRequest,
    CreateSessionRequest,
    CreateSkillRequest,
    DeploymentLogsResponse,
    DeploymentModeAvailability,
    DeploymentModeList,
    FilesetSkillSource,
    InvokeAgentRequest,
    JsonObject,
    LogLine,
    RegisterAgentRequest,
    Skill,
)
from nemo_helix_plugin.client.types import BinaryContent, CursorPagination, Paginated, PreparedRequest, Stream
from pydantic import JsonValue, ValidationError

_PREFIX = "/apis/agents/v2/workspaces/{workspace}"
_COLLECTIONS: tuple[AgentJobCollection, ...] = (
    "evaluate",
    "execute",
    "optimize",
    "package",
)


def _json_body(prepared: PreparedRequest) -> dict[str, JsonValue]:
    assert isinstance(prepared.content, bytes)
    body = json.loads(prepared.content)
    assert isinstance(body, dict)
    return body


def test_register_agent() -> None:
    body = RegisterAgentRequest(name="calc", config={"workflow": {}})
    prepared = endpoints.register_agent(workspace="default", body=body)

    assert isinstance(prepared, PreparedRequest)
    assert prepared.method == "POST"
    assert prepared.path_template == f"{_PREFIX}/agents"
    assert prepared.path_params == {"workspace": "default"}
    assert prepared.content_type == "application/json"
    assert prepared.response_type is Agent
    assert _json_body(prepared) == {"name": "calc", "config": {"workflow": {}}}
    assert prepared.on_conflict_get is not None
    assert prepared.on_conflict_get.path_params == {"workspace": "default", "name": "calc"}


def test_list_and_get_agents() -> None:
    list_prepared = endpoints.list_agents(workspace="default", query_params={"page": 2, "sort": "-created_at"})
    get_prepared = endpoints.get_agent(workspace="default", name="calc")

    assert get_origin(list_prepared.response_type) is Paginated
    assert list_prepared.query_params == {"page": 2, "sort": "-created_at"}
    assert get_prepared.path_params == {"workspace": "default", "name": "calc"}
    assert get_prepared.response_type is Agent


def test_deployment_crud_and_logs() -> None:
    body = CreateDeploymentRequest(agent="calc", name="calc-prod", deployment_mode="k8s", image="repo/calc:1")
    create_prepared = endpoints.create_deployment(workspace="default", body=body)
    list_prepared = endpoints.list_deployments(workspace="default")
    get_prepared = endpoints.get_deployment(workspace="default", name="calc-prod")
    logs_prepared = endpoints.get_deployment_logs(workspace="default", name="calc-prod", query_params={"tail": 100})
    stream_prepared = endpoints.stream_deployment_logs(workspace="default", name="calc-prod")

    assert create_prepared.path_template == f"{_PREFIX}/deployments"
    assert _json_body(create_prepared) == {
        "agent": "calc",
        "name": "calc-prod",
        "deployment_mode": "k8s",
        "image": "repo/calc:1",
    }
    assert get_origin(list_prepared.response_type) is Paginated
    assert get_prepared.response_type is AgentDeployment
    assert logs_prepared.query_params == {"tail": 100}
    assert logs_prepared.response_type is DeploymentLogsResponse
    assert get_origin(stream_prepared.response_type) is Stream
    assert get_args(stream_prepared.response_type) == (LogLine,)


def test_list_deployment_modes() -> None:
    prepared = endpoints.list_deployment_modes(workspace="default")

    assert prepared.method == "GET"
    assert prepared.path_template == f"{_PREFIX}/deployment-modes"
    assert prepared.path_params == {"workspace": "default"}
    assert prepared.response_type is DeploymentModeList


def _modes(*rows: tuple[str, bool, bool]) -> DeploymentModeList:
    return DeploymentModeList(
        data=[
            DeploymentModeAvailability.model_validate({"mode": mode, "enabled": enabled, "requires_image": image})
            for mode, enabled, image in rows
        ]
    )


@pytest.mark.parametrize(
    ("modes", "expected"),
    [
        (_modes(("subprocess", True, False), ("docker", True, False)), "subprocess"),
        (_modes(("subprocess", False, False), ("docker", False, True), ("k8s", True, False)), "k8s"),
        (_modes(("subprocess", False, False), ("k8s", True, True)), None),
    ],
)
def test_default_deployment_mode_skips_disabled_and_image_only_modes(
    modes: DeploymentModeList, expected: str | None
) -> None:
    assert modes.default_mode() == expected


def test_sessions() -> None:
    create_prepared = endpoints.create_session(
        workspace="default",
        body=CreateSessionRequest(deployment_id="dep-id", name="chat-one"),
    )
    list_prepared = endpoints.list_sessions(workspace="default", query_params={"filter": {"deployment_id": "dep-id"}})
    close_prepared = endpoints.close_session(workspace="default", name="chat-one")

    assert create_prepared.path_template == f"{_PREFIX}/sessions"
    assert create_prepared.response_type is AgentSession
    assert _json_body(create_prepared) == {"deployment_id": "dep-id", "name": "chat-one"}
    assert get_origin(list_prepared.response_type) is Paginated
    assert list_prepared.query_params == {"filter": {"deployment_id": "dep-id"}}
    assert close_prepared.method == "POST"
    assert close_prepared.path_template == f"{_PREFIX}/sessions/{{name}}/close"


def test_environment_resources() -> None:
    env_spec_create = endpoints.create_environment_spec(
        workspace="default",
        body=CreateEnvironmentSpecRequest(name="env-spec", env={"LOG_LEVEL": "debug"}),
    )
    env_create = endpoints.create_environment(
        workspace="default",
        body=CreateEnvironmentRequest(name="env", environment_spec="default/env-spec"),
    )
    compute_create = endpoints.create_compute_spec(
        workspace="default",
        body=CreateComputeSpecRequest(name="small"),
    )

    assert env_spec_create.path_template == f"{_PREFIX}/environment-specs"
    assert env_spec_create.response_type is AgentEnvironmentSpec
    assert get_origin(endpoints.list_environment_specs(workspace="default").response_type) is Paginated
    assert endpoints.get_environment_spec(workspace="default", name="env-spec").response_type is AgentEnvironmentSpec
    assert endpoints.delete_environment_spec(workspace="default", name="env-spec").response_type is None
    assert env_create.response_type is AgentEnvironment
    assert get_origin(endpoints.list_environments(workspace="default").response_type) is Paginated
    assert endpoints.get_environment(workspace="default", name="env").response_type is AgentEnvironment
    assert endpoints.delete_environment(workspace="default", name="env").response_type is None
    assert compute_create.response_type is AgentComputeSpec
    assert get_origin(endpoints.list_compute_specs(workspace="default").response_type) is Paginated
    assert endpoints.get_compute_spec(workspace="default", name="small").response_type is AgentComputeSpec
    assert endpoints.delete_compute_spec(workspace="default", name="small").response_type is None


def test_schedules() -> None:
    body = CreateScheduleRequest(name="daily", agent="reporter", cron="0 9 * * *")
    create = endpoints.create_schedule(workspace="default", body=body)
    listing = endpoints.list_schedules(workspace="default", query_params={"filter[agent]": "default/reporter"})

    assert (create.method, create.path_template) == ("POST", f"{_PREFIX}/schedules")
    assert create.response_type is AgentSchedule
    assert _json_body(create) == {"name": "daily", "agent": "reporter", "cron": "0 9 * * *"}
    assert get_origin(listing.response_type) is Paginated
    assert listing.query_params == {"filter[agent]": "default/reporter"}
    assert endpoints.get_schedule(workspace="default", name="daily").path_template == f"{_PREFIX}/schedules/{{name}}"
    assert endpoints.delete_schedule(workspace="default", name="daily").response_type is None
    run = endpoints.run_schedule(workspace="default", name="daily")
    assert (run.method, run.path_template) == ("POST", f"{_PREFIX}/schedules/{{name}}/run")
    for endpoint, action in ((endpoints.pause_schedule, "pause"), (endpoints.resume_schedule, "resume")):
        request = endpoint(workspace="default", name="daily")
        assert (request.method, request.path_template) == ("POST", f"{_PREFIX}/schedules/{{name}}/{action}")
        assert request.response_type is AgentSchedule


@pytest.mark.parametrize("name", ["a", "Daily", "daily--report", "daily-", "1daily", "daily.report", "d" * 51])
def test_a_schedule_name_must_leave_a_valid_job_name(name: str) -> None:
    with pytest.raises(ValidationError):
        CreateScheduleRequest(name=name, agent="reporter", cron="0 9 * * *")


def test_skills() -> None:
    create = endpoints.create_skill(
        workspace="default",
        body=CreateSkillRequest(
            name="code-review", source=FilesetSkillSource(fileset="review-skills", path="/review/")
        ),
    )

    assert (create.method, create.path_template) == ("POST", f"{_PREFIX}/skills")
    assert create.response_type is Skill
    assert _json_body(create) == {"name": "code-review", "source": {"fileset": "review-skills", "path": "review"}}
    assert get_origin(endpoints.list_skills(workspace="default").response_type) is Paginated
    assert endpoints.get_skill(workspace="default", name="code-review").path_template == f"{_PREFIX}/skills/{{name}}"
    assert endpoints.get_skill(workspace="default", name="code-review").response_type is Skill
    assert endpoints.delete_skill(workspace="default", name="code-review").response_type is None


def test_a_skill_source_fileset_is_read_from_the_workspace_that_names_it() -> None:
    bare = FilesetSkillSource(fileset="review-skills", path="review")

    assert bare.in_workspace("dev") == FilesetSkillSource(fileset="dev/review-skills", path="review")
    assert bare.in_workspace("dev").in_workspace("other").fileset == "dev/review-skills"


def test_gateway_invocation() -> None:
    body = InvokeAgentRequest(messages=[{"role": "user", "content": "hello"}], stream=False)
    agent_prepared = endpoints.invoke_agent(workspace="default", name="calc", body=body)
    deployment_prepared = endpoints.invoke_deployment(workspace="default", name="calc-prod", body=body)

    assert agent_prepared.path_template == f"{_PREFIX}/agents/{{name}}/-/v1/chat/completions"
    assert deployment_prepared.path_template == f"{_PREFIX}/deployments/{{name}}/-/v1/chat/completions"
    assert _json_body(agent_prepared) == {"messages": [{"role": "user", "content": "hello"}], "stream": False}


def test_execute_job_compat_endpoints() -> None:
    create_prepared = endpoints.create_execute_job(
        workspace="default",
        body=CreateExecuteJobRequest(name="job-1", spec={"agent": "calc", "input": "2+2"}),
    )
    get_prepared = endpoints.get_execute_job(workspace="default", name="job-1")
    results_prepared = endpoints.list_execute_job_results(workspace="default", name="job-1")

    assert create_prepared.path_template == f"{_PREFIX}/jobs/execute"
    assert create_prepared.response_type == JsonObject
    assert _json_body(create_prepared) == {"name": "job-1", "spec": {"agent": "calc", "input": "2+2"}}
    assert get_prepared.path_template == f"{_PREFIX}/jobs/execute/{{name}}"
    assert get_prepared.response_type == JsonObject
    assert results_prepared.path_template == f"{_PREFIX}/jobs/execute/{{name}}/results"
    assert results_prepared.response_type == JsonObject


@pytest.mark.parametrize("collection", _COLLECTIONS)
def test_agent_job_collection_crud(collection: AgentJobCollection) -> None:
    create_prepared = endpoints.create_agent_job(
        workspace="default",
        collection=collection,
        body=AgentJobRequest(spec={"agent": "calc", "input": "2+2"}),
    )
    list_prepared = endpoints.list_agent_jobs(
        workspace="default",
        collection=collection,
        query_params={"page": 2, "filter": {"status": "completed"}},
    )
    get_prepared = endpoints.get_agent_job(workspace="default", collection=collection, name="job-1")
    cancel_prepared = endpoints.cancel_agent_job(workspace="default", collection=collection, name="job-1")

    assert create_prepared.path_template == f"{_PREFIX}/jobs/{{collection}}"
    assert create_prepared.path_params == {"workspace": "default", "collection": collection}
    assert create_prepared.response_type is AgentJob
    assert get_origin(list_prepared.response_type) is Paginated
    assert list_prepared.query_params == {"page": 2, "filter": {"status": "completed"}}
    assert get_prepared.response_type is AgentJob
    assert cancel_prepared.path_template == f"{_PREFIX}/jobs/{{collection}}/{{name}}/cancel"
    assert cancel_prepared.response_type is AgentJob
    assert endpoints.delete_agent_job(workspace="default", collection=collection, name="job-1").response_type is None


def test_agent_job_logs_results_status_and_download() -> None:
    logs_prepared = endpoints.list_agent_job_logs(
        workspace="default",
        collection="execute",
        name="job-1",
        query_params={"limit": 50, "page_cursor": "abc", "tail": 500},
    )
    results_prepared = endpoints.list_agent_job_results(workspace="default", collection="execute", name="job-1")
    status_prepared = endpoints.get_agent_job_status(workspace="default", collection="execute", name="job-1")
    result_prepared = endpoints.get_agent_job_result(
        workspace="default",
        collection="execute",
        job="job-1",
        name="result",
    )
    download_prepared = endpoints.download_agent_job_result(
        workspace="default",
        collection="execute",
        job="job-1",
        name="result",
    )

    assert get_args(logs_prepared.response_type) == (AgentJobLog, CursorPagination)
    assert logs_prepared.query_params == {"limit": 50, "page_cursor": "abc", "tail": 500}
    assert results_prepared.response_type is AgentJobResultListResponse
    assert status_prepared.response_type is AgentJobStatusResponse
    assert result_prepared.path_template == f"{_PREFIX}/jobs/{{collection}}/{{job}}/results/{{name}}"
    assert download_prepared.response_type is BinaryContent
