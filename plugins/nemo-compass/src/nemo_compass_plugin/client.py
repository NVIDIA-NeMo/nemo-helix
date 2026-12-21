# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Typed HTTP clients for Compass plugin API."""

from __future__ import annotations

from datetime import datetime

from nemo_compass_plugin import endpoints
from nemo_compass_plugin.analyst import CompassAgentNotFoundError, CompassAnalyst, CompassContext
from nemo_helix_plugin.agents.client import AgentsClient, AsyncAgentsClient
from nemo_helix_plugin.agents.types import CreateExecuteJobRequest, JsonObject
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.method import method
from nemo_helix_plugin.client.response import NemoResponse


class _CompassMethods:
    create_insight = method(endpoints.create_insight)
    list_insights = method(endpoints.list_insights)
    get_insight = method(endpoints.get_insight)
    update_insight = method(endpoints.update_insight)
    delete_insight = method(endpoints.delete_insight)

    enable_analysis_config = method(endpoints.enable_analysis_config)
    disable_analysis_config = method(endpoints.disable_analysis_config)
    list_analysis_configs = method(endpoints.list_analysis_configs)
    get_analysis_config = method(endpoints.get_analysis_config)
    update_analysis_config = method(endpoints.update_analysis_config)

    list_analysis_run_statuses = method(endpoints.list_analysis_run_statuses)
    get_analysis_run_status = method(endpoints.get_analysis_run_status)
    update_analysis_run_status = method(endpoints.update_analysis_run_status)


class CompassClient(_CompassMethods, NemoClient):
    """Sync client for Compass plugin API."""

    def analyze(
        self,
        *,
        target_agent: str,
        default_model: str,
        workspace: str | None = None,
        since: datetime | str | None = None,
        evaluation_id: str | None = None,
        fast_model: str | None = None,
    ) -> NemoResponse[JsonObject]:
        """Run the workspace's Compass analyst on *target_agent*'s telemetry.

        Submits the same ``agents.execute`` job as ``nemo agents execute --agent
        <compass agent>`` and returns the created job without waiting for it.
        Compass uses *fast_model* for part of its analysis; left out, it uses
        *default_model* throughout. Models are never read from the CLI config:
        ``nemo compass analyze`` fills them from there, but a client may target
        a different platform than the CLI's active context.

        Raises:
            CompassAgentNotFoundError: The workspace has no Compass agent.
            ValueError: The context is invalid, e.g. a blank agent or model.
        """
        context = analysis_context(
            target_agent=target_agent,
            since=since,
            evaluation_id=evaluation_id,
            default_model=default_model,
            fast_model=fast_model,
        )
        workspace = self.resolve_workspace(workspace)
        compass_agent = CompassAnalyst.find_agent_sync(workspace=workspace, client=self)
        if compass_agent is None:
            raise CompassAgentNotFoundError(workspace)
        return AgentsClient.from_client(self).create_execute_job(
            workspace=workspace, body=analysis_job_request(compass_agent.name, context)
        )


class AsyncCompassClient(_CompassMethods, AsyncNemoClient):
    """Async client for Compass plugin API."""

    async def analyze(
        self,
        *,
        target_agent: str,
        default_model: str,
        workspace: str | None = None,
        since: datetime | str | None = None,
        evaluation_id: str | None = None,
        fast_model: str | None = None,
    ) -> NemoResponse[JsonObject]:
        """Async :meth:`CompassClient.analyze`."""
        context = analysis_context(
            target_agent=target_agent,
            since=since,
            evaluation_id=evaluation_id,
            default_model=default_model,
            fast_model=fast_model,
        )
        workspace = self.resolve_workspace(workspace)
        compass_agent = await CompassAnalyst.find_agent(workspace=workspace, client=self)
        if compass_agent is None:
            raise CompassAgentNotFoundError(workspace)
        return await AsyncAgentsClient.from_client(self).create_execute_job(
            workspace=workspace, body=analysis_job_request(compass_agent.name, context)
        )


def analysis_context(
    *,
    target_agent: str,
    since: datetime | str | None,
    evaluation_id: str | None,
    default_model: str,
    fast_model: str | None,
) -> JsonObject:
    """Build and validate the context of a Compass run."""
    fields: dict[str, object] = {
        "agent": target_agent,
        "default_model": default_model,
        "fast_model": fast_model,
        "since": since,
        "evaluation_id": evaluation_id,
    }
    context = CompassContext.model_validate({key: value for key, value in fields.items() if value is not None})
    return context.model_dump(mode="json", exclude_none=True)


def analysis_job_request(compass_agent: str, context: JsonObject) -> CreateExecuteJobRequest:
    """The execute job that runs *compass_agent* with *context*, as ``nemo agents execute`` submits it."""
    return CreateExecuteJobRequest(spec={"agent": compass_agent, "context": context})
