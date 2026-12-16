# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A task-image build Job's record, read and written through the Evals job-runtime routes.

Under workload token exchange the Job can't call the Entity Store itself; the Evals service does it for the Job,
acting for its submitter.
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Awaitable

from nemo_evals.entities import TaskRevisionEntity
from nemo_evals.image_builds.models import BuildImage, TaskImageBuildEntity
from nemo_evals.image_builds.runner import TaskImageBuildSpec
from nemo_evals.job_records import RecordProgress, RuntimeRecords
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.endpoint import get, put
from nemo_helix_plugin.client.method import method
from nemo_helix_plugin.client.response import NemoResponse
from pydantic import BaseModel

JOB_BUILD_PATH = "/job-runtime/tasks/{task}/revisions/{revision_digest}/image-builds/{attempt}"
_PATH = "/apis/evals/v2/workspaces/{workspace}" + JOB_BUILD_PATH


class TaskImageBuildState(BaseModel):
    """A build record and the task revision it builds."""

    build: TaskImageBuildEntity
    revision: TaskRevisionEntity


class TaskImageBuildProgress(RecordProgress):
    """What a task-image build Job may change on its record."""

    images: list[BuildImage]


@get(_PATH)
@abstractmethod
def _load(*, workspace: str, task: str, revision_digest: str, attempt: int) -> TaskImageBuildState: ...


@put(_PATH)
@abstractmethod
def _save(
    *, workspace: str, task: str, revision_digest: str, attempt: int, body: TaskImageBuildProgress
) -> TaskImageBuildEntity: ...


class _RuntimeClient(AsyncNemoClient):
    load = method(_load)
    save = method(_save)


class RuntimeBuildRecords(RuntimeRecords[TaskImageBuildEntity, TaskImageBuildProgress]):
    """The record of one task-image build Job, through the Evals job-runtime routes."""

    def __init__(self, client: AsyncNemoClient, spec: TaskImageBuildSpec) -> None:
        self._client = _RuntimeClient.from_client(client)
        self._path = spec.model_dump()

    async def load(self) -> tuple[TaskImageBuildEntity, TaskRevisionEntity]:
        state = (await self._client.load(**self._path)).data()
        return self._acknowledge(state.build), state.revision

    async def save(self, build: TaskImageBuildEntity) -> TaskImageBuildEntity:
        """Write ``build``'s progress at the version last acknowledged; raises ``RecordConflictError`` on 409."""
        return await self._write(TaskImageBuildProgress.of(self.acknowledged, build))

    def _send(self, progress: TaskImageBuildProgress) -> Awaitable[NemoResponse[TaskImageBuildEntity]]:
        return self._client.save(**self._path, body=progress)
