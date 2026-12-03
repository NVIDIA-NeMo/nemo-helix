# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Client and wire types for the task image builder's runtime API."""

from __future__ import annotations

from abc import abstractmethod

from nemo_evals.entities import TaskRevisionEntity
from nemo_evals.image_builds.models import BuildImage, BuildStatus, TaskImageBuildEntity
from nemo_evals.image_builds.runner import TaskImageBuildSpec
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.endpoint import get, put
from nemo_helix_plugin.client.method import method
from pydantic import BaseModel, ConfigDict

JOB_BUILD_PATH = "/job-runtime/tasks/{task}/revisions/{revision_digest}/image-builds/{attempt}"
_PATH = "/apis/evals/v2/workspaces/{workspace}" + JOB_BUILD_PATH


class TaskImageBuildState(BaseModel):
    build: TaskImageBuildEntity
    revision: TaskRevisionEntity


class TaskImageBuildProgress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int
    status: BuildStatus
    images: list[BuildImage]
    error: str | None = None


@get(_PATH)
@abstractmethod
def _load(*, workspace: str, task: str, revision_digest: str, attempt: str) -> TaskImageBuildState: ...


@put(_PATH)
@abstractmethod
def _save(
    *, workspace: str, task: str, revision_digest: str, attempt: str, body: TaskImageBuildProgress
) -> TaskImageBuildEntity: ...


class _RuntimeClient(AsyncNemoClient):
    load = method(_load)
    save = method(_save)


class RuntimeBuildRecords:
    """Read and update one build with the job's exchanged credential."""

    def __init__(self, client: AsyncNemoClient, spec: TaskImageBuildSpec) -> None:
        self._client = _RuntimeClient.from_client(client)
        self._path = {
            "workspace": spec.workspace,
            "task": spec.task,
            "revision_digest": spec.revision_digest,
            "attempt": str(spec.attempt),
        }

    async def load(self) -> tuple[TaskImageBuildEntity, TaskRevisionEntity]:
        state = (await self._client.load(**self._path)).data()
        return state.build, state.revision

    async def save(self, build: TaskImageBuildEntity) -> TaskImageBuildEntity:
        progress = TaskImageBuildProgress(
            version=build.db_version, status=build.status, images=build.images, error=build.error
        )
        return (await self._client.save(**self._path, body=progress)).data()
