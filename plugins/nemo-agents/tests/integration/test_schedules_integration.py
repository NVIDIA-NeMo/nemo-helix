# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Schedule CRUD through the real Agents service and entity store."""

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from nemo_agents_plugin.api.v2 import schedules
from nemo_agents_plugin.entities import AgentSchedule
from nemo_agents_plugin.service import AgentsService
from nemo_helix_plugin.agents.client import AgentsClient
from nemo_helix_plugin.agents.types import CreateScheduleRequest, PostRunActionConfig, RegisterAgentRequest
from nemo_helix_plugin.client.errors import BadRequestError, ConflictError, NotFoundError, UnprocessableEntityError
from nemo_helix_plugin.config import Runtime
from nemo_helix_plugin.jobs.client import JobsClient
from nhx.core.files.service import FilesService
from nhx.core.jobs.config import DefaultExecutionProfileConfig
from nhx.core.jobs.controllers.backends.config import get_default_executor_profiles_for_runtime
from nhx.core.jobs.service import JobsService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import ClientContext, create_test_client

pytestmark = pytest.mark.integration

_CONFIG = {
    "config_format": "nemo-agents-spec-v1",
    "name": "reporter",
    "default_harness": "main",
    "models": {"default": {"provider": "nvidia", "model": "nvidia/nemotron-3-nano-30b-a3b"}},
    "harnesses": {"main": {"kind": "nvidia.fabric.langchain.deepagents"}},
}


class _TestAgentsService(NemoServiceAdapter):
    def __init__(self) -> None:
        super().__init__(AgentsService())


@pytest.fixture
def ctx() -> Iterator[ClientContext]:
    profiles = get_default_executor_profiles_for_runtime(Runtime.DOCKER, DefaultExecutionProfileConfig())
    with (
        patch("nhx.core.jobs.api.v2.jobs.endpoints.profiles", profiles),
        create_test_client(
            _TestAgentsService, FilesService, JobsService, client_type=ClientContext, workspace="default"
        ) as ctx,
    ):
        yield ctx


@pytest.fixture
def agents(ctx: ClientContext) -> AgentsClient:
    client = AgentsClient.from_client(ctx.client)
    client.register_agent(
        workspace="default",
        body=RegisterAgentRequest(name="reporter", config=_CONFIG, config_format="nemo-agents-spec-v1"),
    )
    return client


def _request(**overrides: object) -> CreateScheduleRequest:
    return CreateScheduleRequest.model_validate(
        {"name": "daily-report", "agent": "reporter", "cron": "0 9 * * *", "input": "Report.", **overrides}
    )


def _set_last_run(ctx: ClientContext, name: str, last_run_at: datetime) -> None:
    async def update() -> None:
        schedule = await ctx.entity_client.get(AgentSchedule, name=name, workspace="default")
        schedule.last_run_at = last_run_at
        await ctx.entity_client.update(schedule)

    asyncio.run(update())


def test_a_schedule_is_stored_read_listed_and_deleted(agents: AgentsClient) -> None:
    created = agents.create_schedule(workspace="default", body=_request()).data()

    assert created.agent == "default/reporter"
    assert created.next_run_at > datetime.now(UTC)
    assert (created.next_run_at.hour, created.next_run_at.minute) == (9, 0)
    assert created.last_run_at is None
    assert agents.get_schedule(workspace="default", name="daily-report").data().next_run_at == created.next_run_at
    for agent, expected in (("default/reporter", ["daily-report"]), ("default/other", [])):
        page = agents.list_schedules(workspace="default", query_params={"filter[agent]": agent}).page()
        assert [schedule.name for schedule in page.items] == expected
    with pytest.raises(ConflictError):
        agents.create_schedule(workspace="default", body=_request())

    agents.delete_schedule(workspace="default", name="daily-report")

    with pytest.raises(NotFoundError):
        agents.get_schedule(workspace="default", name="daily-report")


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"cron": "61 * * * *"}, "minute '61'"),
        ({"cron": "0 0 30 2 *"}, "never matches"),
        ({"agent": "missing"}, "Agent 'default/missing' not found"),
        ({"input": None}, "'input' is required"),
        ({"environment": "missing"}, "missing"),
        (
            {"post_run_action": PostRunActionConfig(kind="agents.webhook", config={"url": "https://a.test"})},
            "is not one this agent declares",
        ),
    ],
)
def test_a_schedule_whose_run_would_be_refused_is_refused(
    agents: AgentsClient, overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(UnprocessableEntityError, match=message):
        agents.create_schedule(workspace="default", body=_request(**overrides))


def test_running_a_schedule_now_leaves_its_cadence_alone(ctx: ClientContext, agents: AgentsClient) -> None:
    before = agents.create_schedule(workspace="default", body=_request()).data()

    names = [agents.run_schedule(workspace="default", name="daily-report").data().job for _ in range(2)]

    assert len(set(names)) == 2
    jobs = JobsClient.from_client(ctx.client)
    for name in names:
        spec = jobs.get_job(workspace="default", name=name).data().spec
        assert (spec["agent"]["name"], spec["input"]) == ("reporter", "Report.")
        assert spec["request"]["schedule"] == {"name": "daily-report", "trigger": "manual"}
    assert agents.get_schedule(workspace="default", name="daily-report").data() == before
    for schedule, trigger, expected in (
        ("daily-report", "manual", set(names)),
        ("daily-report", "scheduled", set()),
        ("other", "manual", set()),
    ):
        run_filter = {
            "spec.request.schedule.name": {"$eq": schedule},
            "spec.request.schedule.trigger": {"$in": [trigger]},
        }
        page = agents.list_agent_jobs(
            workspace="default", collection="execute", query_params={"filter": json.dumps(run_filter)}
        ).page()
        assert {job.name for job in page.items} == expected


def test_running_a_schedule_now_reports_why_it_was_refused(agents: AgentsClient) -> None:
    with pytest.raises(NotFoundError):
        agents.run_schedule(workspace="default", name="missing")
    agents.create_schedule(workspace="default", body=_request())
    agents.delete_agent(workspace="default", name="reporter")

    with pytest.raises(UnprocessableEntityError, match="Agent 'default/reporter' not found"):
        agents.run_schedule(workspace="default", name="daily-report")


def test_a_paused_schedule_resumes_from_its_next_due_time(agents: AgentsClient) -> None:
    created = agents.create_schedule(workspace="default", body=_request()).data()
    assert not created.paused
    assert agents.resume_schedule(workspace="default", name="daily-report").data() == created

    paused = agents.pause_schedule(workspace="default", name="daily-report").data()

    assert paused.paused
    assert agents.pause_schedule(workspace="default", name="daily-report").data() == paused
    assert agents.run_schedule(workspace="default", name="daily-report").data().job
    with patch.object(schedules, "datetime") as clock:
        clock.now.return_value = created.next_run_at + timedelta(days=3)
        resumed = agents.resume_schedule(workspace="default", name="daily-report").data()
    assert not resumed.paused
    assert resumed.next_run_at == created.next_run_at + timedelta(days=4)
    assert agents.get_schedule(workspace="default", name="daily-report").data() == resumed


def test_pausing_or_resuming_a_missing_schedule_is_not_found(agents: AgentsClient) -> None:
    for change in (agents.pause_schedule, agents.resume_schedule):
        with pytest.raises(NotFoundError):
            change(workspace="default", name="missing")


def test_schedules_are_filtered_by_state(agents: AgentsClient) -> None:
    for name in ("active-report", "paused-report"):
        agents.create_schedule(workspace="default", body=_request(name=name))
    agents.pause_schedule(workspace="default", name="paused-report")

    for paused, expected in ((True, ["paused-report"]), (False, ["active-report"])):
        page = agents.list_schedules(
            workspace="default", query_params={"filter[agent]": "default/reporter", "filter[paused]": paused}
        ).page()
        assert [schedule.name for schedule in page.items] == expected


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({"name": {"$like": "REPORT"}}, {"daily-report", "weekly-report"}),
        ({"name": "daily-report"}, {"daily-report"}),
        ({"agent": {"$like": "clean"}}, {"cleanup"}),
        ({"agent": {"$in": ["default/cleaner", "default/other"]}}, {"cleanup"}),
        ({"agent": {"$like": "clean"}, "name": {"$like": "report"}}, set()),
        ({"created_at": {"$lte": "2000-01-01T00:00:00Z"}}, set()),
        ({"created_at": {"$gte": "2000-01-01T00:00:00Z"}}, {"daily-report", "weekly-report", "cleanup"}),
        ({"next_run_at": {"$gte": "2030-01-02T00:00:00.000Z"}}, {"weekly-report", "cleanup"}),
        ({"next_run_at": {"$lte": "2030-01-02T00:00:00.000Z"}}, {"daily-report", "weekly-report"}),
        ({"next_run_at": {"$gt": "2030-01-02T00:00:00Z"}}, {"cleanup"}),
        ({"next_run_at": {"$lt": "2030-01-02T00:00:00Z"}}, {"daily-report"}),
        ({"next_run_at": {"$gte": "2030-01-01T20:00:00-04:00"}}, {"weekly-report", "cleanup"}),
        ({"last_run_at": {"$gte": "2029-12-31T00:00:00Z", "$lte": "2029-12-31T23:59:59.999Z"}}, {"daily-report"}),
        ({"last_run_at": None}, {"weekly-report", "cleanup"}),
        ({"$and": [{"paused": True}, {"name": {"$like": "report"}}]}, {"weekly-report"}),
    ],
)
def test_schedules_are_filtered_by_name_agent_and_date(
    ctx: ClientContext, agents: AgentsClient, query: dict[str, object], expected: set[str]
) -> None:
    agents.register_agent(
        workspace="default",
        body=RegisterAgentRequest(name="cleaner", config=_CONFIG, config_format="nemo-agents-spec-v1"),
    )
    for name, agent, now in (
        ("daily-report", "reporter", datetime(2029, 12, 31, 9, 30, tzinfo=UTC)),
        ("weekly-report", "reporter", datetime(2030, 1, 1, 9, 30, tzinfo=UTC)),
        ("cleanup", "cleaner", datetime(2030, 1, 2, 9, 30, tzinfo=UTC)),
    ):
        with patch.object(schedules, "datetime") as clock:
            clock.now.return_value = now
            agents.create_schedule(workspace="default", body=_request(name=name, agent=agent, cron="0 0 * * *"))
    agents.pause_schedule(workspace="default", name="weekly-report")
    _set_last_run(ctx, "daily-report", datetime(2029, 12, 31, 0, 0, 0, 250000, tzinfo=UTC))

    page = agents.list_schedules(workspace="default", query_params={"filter": json.dumps(query)}).page()

    assert {schedule.name for schedule in page.items} == expected


@pytest.mark.parametrize("query", [{"next_run_at": {"$gte": "soon"}}, {"paused": "maybe"}, {"unknown": "x"}])
def test_a_filter_that_cannot_match_is_refused(agents: AgentsClient, query: dict[str, object]) -> None:
    with pytest.raises(BadRequestError):
        agents.list_schedules(workspace="default", query_params={"filter": json.dumps(query)}).page()
