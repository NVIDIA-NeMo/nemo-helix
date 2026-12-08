# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""An agent-layer Job's record, read and written through the Evals job-runtime routes.

Under workload token exchange the Job can't call the Entity Store itself; the Evals service does it for the Job,
acting for its submitter.
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Awaitable

from nemo_evals.agent_layers.models import AgentLayerEntity
from nemo_evals.agent_layers.runner import AgentLayerBuildSpec
from nemo_evals.entities import TaskRevisionEntity
from nemo_evals.image_builds.models import BuildImage
from nemo_evals.job_records import RecordProgress, RuntimeRecords
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.endpoint import get, put
from nemo_helix_plugin.client.method import method
from nemo_helix_plugin.client.response import NemoResponse
from pydantic import BaseModel

JOB_LAYER_PATH = "/job-runtime/tasks/{task}/revisions/{revision_digest}/agent-layers/{agent_key}/{attempt}"
_PATH = "/apis/evals/v2/workspaces/{workspace}" + JOB_LAYER_PATH


class AgentLayerState(BaseModel):
    """A layer record and the task revision it builds on, or why that revision can't be read."""

    layer: AgentLayerEntity
    #: The revision, or why it can't be read.
    revision: TaskRevisionEntity | str


class AgentLayerProgress(RecordProgress):
    """What an agent-layer Job may change on its record."""

    image: BuildImage | None = None


@get(_PATH)
@abstractmethod
def _load(*, workspace: str, task: str, revision_digest: str, agent_key: str, attempt: int) -> AgentLayerState: ...


@put(_PATH)
@abstractmethod
def _save(
    *, workspace: str, task: str, revision_digest: str, agent_key: str, attempt: int, body: AgentLayerProgress
) -> AgentLayerEntity: ...


class _RuntimeClient(AsyncNemoClient):
    load = method(_load)
    save = method(_save)


class RuntimeLayerRecords(RuntimeRecords[AgentLayerEntity, AgentLayerProgress]):
    """The record of one agent-layer Job, through the Evals job-runtime routes."""

    def __init__(self, client: AsyncNemoClient, spec: AgentLayerBuildSpec) -> None:
        self._client = _RuntimeClient.from_client(client)
        self._path = spec.model_dump()

    async def load(self) -> tuple[AgentLayerEntity, TaskRevisionEntity | str]:
        state = (await self._client.load(**self._path)).data()
        return self._acknowledge(state.layer), state.revision

    async def save(self, layer: AgentLayerEntity) -> AgentLayerEntity:
        """Write ``layer``'s progress at the version last acknowledged; raises ``RecordConflictError`` on 409."""
        return await self._write(AgentLayerProgress.of(self.acknowledged, layer))

    def _send(self, progress: AgentLayerProgress) -> Awaitable[NemoResponse[AgentLayerEntity]]:
        return self._client.save(**self._path, body=progress)
