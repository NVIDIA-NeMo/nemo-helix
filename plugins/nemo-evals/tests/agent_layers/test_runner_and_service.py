# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Agent layers: requesting one, and the Job's work of building its context and having Builder build it."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from nemo_builder_plugin.entities import ContainerImage, ImageRuntimeConfig, Provenance
from nemo_builder_plugin.schema import BuildMount, FileSetSource, ImageSource, SubmitBuildResponse
from nemo_evals.agent_layers.dockerfile import AGENT_MOUNT, INSTALLER_MOUNT
from nemo_evals.agent_layers.models import AgentLayer, AgentLayerEntity, AgentLayerRequest, layer_entity_name
from nemo_evals.agent_layers.runner import (
    AgentLayerBuildSpec,
    install_user,
    layer_builder_name,
    relative_link,
    run_agent_layer_build,
)
from nemo_evals.agent_layers.runtime import RuntimeLayerRecords
from nemo_evals.agent_layers.service import (
    AgentLayerService,
    AgentNotLayerableError,
    agent_layer_key,
    newest_layer,
    settle_abandoned,
)
from nemo_evals.api.v2 import job_runtime as job_runtime_routes
from nemo_evals.entities import TaskEntity
from nemo_evals.harbor.remote.images import PreparedImage
from nemo_evals.image_builds.planning import ImagePlanError
from nemo_evals.image_builds.service import BuildJob
from nemo_evals.jobs.agent_layer_build import INSTALLERS_DIR, agent_layer_build_job_request, is_job_for
from nemo_evals.taskset_runs.controller import JobsBreaker, agent_layer_lookup
from nemo_helix_plugin.entities import EntityClient
from nemo_helix_plugin.entity_client import NemoEntityConflictError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.jobs.constants import PERSISTENT_JOB_STORAGE_PATH_ENVVAR
from nemo_helix_plugin.jobs.providers import CPUExecutionProvider
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest

_CODEX = AgentLayerRequest(name="codex", kwargs={"version": "0.162.1"})
_TTL = timedelta(hours=1)
_ENVIRONMENT_DIGEST = "sha256:" + "e" * 64


def _prepared(digest: str = _ENVIRONMENT_DIGEST, user: str | None = "", platform: str | None = None) -> PreparedImage:
    """The environment image a run prepared: at ``digest``, running as ``user`` (empty for root), built or copied for
    ``platform``."""
    return PreparedImage(
        image_ref=f"registry.example/env@{digest}",
        preparation_key=digest,
        platform=platform,
        runtime_config=ImageRuntimeConfig(user=user),
    )


async def _request(service: AgentLayerService, name: str, digest: str, agent: AgentLayerRequest = _CODEX, **at: Any):
    """``service.request_layer`` for a run with a one-hour timeout that prepared ``_prepared()``, now unless ``now``
    says otherwise."""
    now = at.get("now", datetime.now(timezone.utc))
    environment = at.get("environment", _prepared())
    return await service.request_layer("default", name, digest, agent, environment=environment, ttl=_TTL, now=now)


class _Jobs:
    def __init__(self) -> None:
        self.created: list[CreateHelixJobRequest] = []

    async def create(self, request: CreateHelixJobRequest) -> str:
        self.created.append(request)
        return f"id-{request.name}"

    async def get(self, name: str) -> BuildJob | None:
        return None


async def _allow(workspace: str) -> None:
    pass


def _ready(name: str, created_at: datetime | None = None) -> ContainerImage:
    image = ContainerImage(
        name=name,
        workspace="default",
        status="ready",
        registry="registry.test",
        repository=f"default/{name}",
        digest="sha256:" + "d" * 64,
        runtime_config=ImageRuntimeConfig(entrypoint=None, working_dir="/app"),
        provenance=Provenance(
            build_set=name.rsplit("-", 1)[0],
            revision=int(name.rsplit("-", 1)[1]),
            job=f"default/builder-{name}",
            request_digest="sha256:" + "a" * 64,
        ),
    )
    image._created_at = created_at or datetime.now(timezone.utc)
    return image


class _Builder:
    """Builder whose builds are ready once submitted; records each submit's source, Dockerfile, mounts and platform.

    Every published image is for ``published`` platforms.
    """

    def __init__(self, published: tuple[str, ...] = ()) -> None:
        self.rows: dict[str, ContainerImage] = {}
        self.submits: list[tuple[str, FileSetSource | ImageSource, str | None]] = []
        self.mounts: list[list[BuildMount]] = []
        self.platforms: list[str | None] = []
        self.published = published

    async def get_image(self, name: str) -> ContainerImage | None:
        return self.rows.get(name)

    async def submit(
        self, *, name: str, revision: int, source: Any, dockerfile: str | None, platform: str | None, mounts: Any = ()
    ):
        self.submits.append((name, source, dockerfile))
        self.mounts.append(list(mounts))
        self.platforms.append(platform)
        self.rows[f"{name}-{revision}"] = _ready(f"{name}-{revision}")
        return SubmitBuildResponse(job=f"builder-{name}-{revision}", images=[self.rows[f"{name}-{revision}"]])

    async def job_status(self, job: str) -> str | None:
        return "completed"

    async def image_platforms(self, image: str) -> list[str]:
        return list(self.published)


def _serve_archive(monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        root = tarfile.TarInfo("sort-task")
        root.type, root.mode = tarfile.DIRTYPE, 0o755
        archive.addfile(root)
        for name, content in files.items():
            info = tarfile.TarInfo(f"sort-task/{name}")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))

    async def download(files_client, ref, output, **kwargs) -> None:
        output.write(buffer.getvalue())

    monkeypatch.setattr("nemo_evals.image_builds.runner.download_verified_async", download)


_MACHINES = {"linux/amd64": "x86_64", "linux/arm64": "aarch64"}


def _installers(tmp_path: Path, platforms: tuple[str, ...] = ("linux/amd64", "linux/arm64")) -> Path:
    """The installers directory as the image holds it: per platform, ``nhx-agent-installer/venv/bin/python`` linked to
    that platform's CPython."""
    directory = tmp_path / INSTALLERS_DIR
    directory.mkdir(exist_ok=True)
    for platform in platforms:
        cpython = f"cpython-3.12.15-linux-{_MACHINES[platform]}-gnu"
        with tarfile.open(directory / f"{platform.replace('/', '-')}.tar.gz", "w:gz") as archive:
            content = b"#!/bin/sh\n"
            info = tarfile.TarInfo(f"nhx-agent-installer/python/{cpython}/bin/python3")
            info.size, info.mode = len(content), 0o755
            archive.addfile(info, io.BytesIO(content))
            # The real installer's links, absolute under the mount: uv's minor-version alias and the venv's interpreter.
            for name, target in [
                (f"nhx-agent-installer/python/cpython-3.12-linux-{_MACHINES[platform]}-gnu", f"python/{cpython}"),
                ("nhx-agent-installer/venv/bin/python", f"python/{cpython}/bin/python3"),
            ]:
                link = tarfile.TarInfo(name)
                link.type, link.linkname = tarfile.SYMTYPE, f"/opt/nhx-agent-installer/{target}"
                archive.addfile(link)
    return directory


@pytest.fixture(autouse=True)
def _amd64_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Job's build step runs on an amd64 node, whatever machine runs the tests."""
    monkeypatch.setattr("nemo_evals.agent_layers.runner.machine", lambda: "x86_64")


class _Files:
    """The Files calls the runner makes: one fileset per build, holding the context archive."""

    def __init__(self) -> None:
        self.create_fileset = AsyncMock()
        self.uploads: dict[tuple[str, str], bytes] = {}
        self.upload_calls = 0

    async def upload_file(self, *, workspace: str, name: str, path: str, content: bytes) -> Mock:
        self.uploads[(name, path)] = content
        self.upload_calls += 1
        return Mock()


def _links(upload: bytes) -> dict[str, str]:
    with tarfile.open(fileobj=io.BytesIO(upload), mode="r:gz") as archive:
        return {member.name: member.linkname for member in archive.getmembers() if member.issym()}


def _context(upload: bytes) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(upload), mode="r:gz") as archive:
        for member in archive.getmembers():
            handle = archive.extractfile(member) if member.isfile() else None
            if handle is not None:
                files[member.name] = handle.read()
    return files


_ENV = {
    "task.toml": b'[agent]\nuser = "agent"\n',
    "environment/Dockerfile": b"FROM ubuntu:24.04\nCOPY setup.sh /setup.sh\nUSER agent\n",
    "environment/setup.sh": b"echo hi\n",
}


async def _requested(entity_store, store_task, name: str = "sort-task") -> tuple[AgentLayerBuildSpec, _Jobs]:
    jobs = _Jobs()
    digest = await store_task(name, config={"agent": {"user": "agent"}})
    # The environment's Dockerfile ends `USER agent`, so its image runs as agent.
    layer = await _request(
        AgentLayerService(entity_store, jobs, _allow), name, digest, environment=_prepared(user="agent")
    )
    assert layer is not None
    spec = AgentLayerBuildSpec(
        workspace="default", task=name, revision_digest=digest, agent_key=layer.agent_key, attempt=1
    )
    return spec, jobs


async def _run(
    job_runtime,
    spec: AgentLayerBuildSpec,
    builder: _Builder,
    files: _Files,
    tmp_path: Path,
    installers: tuple[str, ...] = ("linux/amd64", "linux/arm64"),
    *,
    sleep=None,
):
    """Run the layer as its Job does: its record read and written through the job-runtime routes."""
    return await run_agent_layer_build(
        RuntimeLayerRecords(job_runtime.client, spec),
        files=cast(AsyncFilesClient, files),
        builder=builder,
        installers=_installers(tmp_path, installers),
        sleep=sleep or AsyncMock(),
    )


async def test_the_layer_builds_the_environment_with_the_agent_installed(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path
) -> None:
    _serve_archive(monkeypatch, {**_ENV, "instruction.md": b"Sort.\n"})
    spec, _ = await _requested(entity_store, store_task)
    builder, files = _Builder(), _Files()

    layer = await _run(job_runtime, spec, builder, files, tmp_path)

    assert layer.status == "ready" and layer.image is not None
    assert layer.image.image_ref is not None and layer.image.image_ref.endswith("@sha256:" + "d" * 64)
    ((name, source, dockerfile),) = builder.submits
    assert name.startswith("harbor-agent-") and dockerfile == "/opt/nhx-agent-layer/Dockerfile.nhx-agent-layer"
    assert isinstance(source, FileSetSource) and source.fileset == f"default/{name}"
    context = _context(files.uploads[(name, "context.tar.gz")])
    # The environment's own files; nothing else of the task, and nothing of the layer, which a task's `COPY . .` would
    # copy into its image.
    assert set(context) == {"context/setup.sh", "context/Dockerfile"}
    # The agent and the installer are the build's mounts, from an archive of their own.
    (mounts,) = builder.mounts
    assert [(m.source.archive, m.source.context_path, m.target) for m in mounts] == [
        ("mounts.tar.gz", "mounts/nhx-agent-installer", INSTALLER_MOUNT),
        ("mounts.tar.gz", "mounts/nhx-agent-layer", AGENT_MOUNT),
    ]
    mounted = _context(files.uploads[(name, "mounts.tar.gz")])
    assert mounted["mounts/nhx-agent-layer/Dockerfile.nhx-agent-layer"].decode().splitlines()[-1] == "USER agent"
    agent = json.loads(mounted["mounts/nhx-agent-layer/agent.json"])
    assert agent == {"name": "codex", "import_path": None, "kwargs": {"version": "0.162.1"}, "env": {}, "user": "agent"}
    assert "mounts/nhx-agent-installer/python/cpython-3.12.15-linux-x86_64-gnu/bin/python3" in mounted
    # Builder refuses a link to an absolute path: the installer's links are relative, to the same files.
    links = _links(files.uploads[(name, "mounts.tar.gz")])
    assert links == {
        "mounts/nhx-agent-installer/python/cpython-3.12-linux-x86_64-gnu": "cpython-3.12.15-linux-x86_64-gnu",
        "mounts/nhx-agent-installer/venv/bin/python": "../../python/cpython-3.12.15-linux-x86_64-gnu/bin/python3",
    }


async def test_a_prebuilt_images_layer_starts_from_the_digest_the_run_prepared(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path
) -> None:
    """The task names a tag; the layer starts from the image the run's images copied, wherever the tag points now."""
    config = {"agent": {"user": "agent"}, "environment": {"docker_image": "python:3.12"}}
    _serve_archive(monkeypatch, {"task.toml": b'[agent]\nuser = "agent"\n'})
    digest = await store_task("sort-task", config=config)
    layer = await _request(AgentLayerService(entity_store, _Jobs(), _allow), "sort-task", digest)
    assert layer is not None
    spec = AgentLayerBuildSpec(
        workspace="default", task="sort-task", revision_digest=digest, agent_key=layer.agent_key, attempt=1
    )
    builder, files = _Builder(), _Files()

    await _run(job_runtime, spec, builder, files, tmp_path)

    ((name, _, _),) = builder.submits
    mounted = _context(files.uploads[(name, "mounts.tar.gz")])
    dockerfile = mounted["mounts/nhx-agent-layer/Dockerfile.nhx-agent-layer"].decode()
    assert dockerfile.splitlines()[0] == f"FROM docker.io/library/python@{_ENVIRONMENT_DIGEST}"


async def _prebuilt(
    entity_store, store_task, monkeypatch, environment_platform: str | None = None
) -> AgentLayerBuildSpec:
    """A requested layer of a task whose environment is the prebuilt image ``python:3.12``, which the run's image build
    copied for ``environment_platform``."""
    config = {"agent": {"user": "agent"}, "environment": {"docker_image": "python:3.12"}}
    _serve_archive(monkeypatch, {"task.toml": b'[agent]\nuser = "agent"\n'})
    digest = await store_task("sort-task", config=config)
    layer = await _request(
        AgentLayerService(entity_store, _Jobs(), _allow),
        "sort-task",
        digest,
        environment=_prepared(platform=environment_platform),
    )
    assert layer is not None
    return AgentLayerBuildSpec(
        workspace="default", task="sort-task", revision_digest=digest, agent_key=layer.agent_key, attempt=1
    )


def _mounted_python(builder: _Builder, files: _Files) -> str:
    """Where the mounted installer's venv interpreter links, which names the installer's platform."""
    ((name, _, _),) = builder.submits
    return _links(files.uploads[(name, "mounts.tar.gz")])["mounts/nhx-agent-installer/venv/bin/python"]


async def test_an_amd64_only_images_layer_is_built_for_amd64_on_an_arm64_node(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path
) -> None:
    """The run's images copied the image for its only platform: the layer, and the installer run in it, match it.

    From the platform the run's image build recorded, not the registry: one that can't be read now (a network error,
    a rate limit) doesn't fall back to the node's platform.
    """
    monkeypatch.setattr("nemo_evals.agent_layers.runner.machine", lambda: "aarch64")
    spec = await _prebuilt(entity_store, store_task, monkeypatch, environment_platform="linux/amd64")
    # The registry lists no platforms, as when it can't be read.
    builder, files = _Builder(published=()), _Files()

    layer = await _run(job_runtime, spec, builder, files, tmp_path)

    assert layer.platform == "linux/amd64"
    assert layer.status == "ready" and layer.image is not None and layer.image.platform == "linux/amd64"
    assert builder.platforms == ["linux/amd64"]
    assert "linux-x86_64-gnu" in _mounted_python(builder, files)


async def test_a_layer_recorded_without_its_images_platform_reads_it_from_the_registry(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path
) -> None:
    """A layer an earlier version requested carries no platform: its image's only published platform stands in."""
    monkeypatch.setattr("nemo_evals.agent_layers.runner.machine", lambda: "aarch64")
    spec = await _prebuilt(entity_store, store_task, monkeypatch)
    builder, files = _Builder(published=("linux/amd64",)), _Files()

    layer = await _run(job_runtime, spec, builder, files, tmp_path)

    assert layer.platform is None
    assert layer.status == "ready" and layer.image is not None and layer.image.platform == "linux/amd64"
    assert builder.platforms == ["linux/amd64"]
    assert "linux-x86_64-gnu" in _mounted_python(builder, files)


async def test_a_multi_platform_images_layer_is_built_for_the_default_with_the_nodes_installer(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr("nemo_evals.agent_layers.runner.machine", lambda: "aarch64")
    spec = await _prebuilt(entity_store, store_task, monkeypatch)
    builder, files = _Builder(published=("linux/amd64", "linux/arm64")), _Files()

    layer = await _run(job_runtime, spec, builder, files, tmp_path)

    assert layer.status == "ready" and layer.image is not None and layer.image.platform is None
    assert builder.platforms == [None]
    assert "linux-aarch64-gnu" in _mounted_python(builder, files)


async def test_a_layer_of_a_task_pinned_to_a_platform_installs_with_that_platforms_installer(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path
) -> None:
    _serve_archive(monkeypatch, {**_ENV, "environment/Dockerfile": b"FROM --platform=linux/arm64 ubuntu:24.04\n"})
    spec, _ = await _requested(entity_store, store_task)
    builder, files = _Builder(), _Files()

    layer = await _run(job_runtime, spec, builder, files, tmp_path)

    assert layer.status == "ready" and builder.platforms == ["linux/arm64"]
    assert "linux-aarch64-gnu" in _mounted_python(builder, files)


async def test_a_layer_for_a_platform_without_an_installer_fails_before_it_builds(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path
) -> None:
    spec = await _prebuilt(entity_store, store_task, monkeypatch)
    builder, files = _Builder(published=("linux/arm64",)), _Files()

    layer = await _run(job_runtime, spec, builder, files, tmp_path, installers=("linux/amd64",))

    assert layer.status == "failed"
    assert layer.error == (
        "installer_unavailable: the agent installer isn't built for linux/arm64, the environment image's platform"
    )
    assert builder.submits == [] and files.upload_calls == 0


async def test_a_task_without_an_agent_user_installs_as_its_images_user(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path
) -> None:
    """A prebuilt image that runs as `node`: the trial runs as node, so the install does, and the layer stays node."""
    config = {"environment": {"docker_image": "node:22"}}
    _serve_archive(monkeypatch, {"task.toml": b""})
    digest = await store_task("sort-task", config=config)
    service = AgentLayerService(entity_store, _Jobs(), _allow)
    layer = await _request(service, "sort-task", digest, environment=_prepared(user="node:node"))
    assert layer is not None
    spec = AgentLayerBuildSpec(
        workspace="default", task="sort-task", revision_digest=digest, agent_key=layer.agent_key, attempt=1
    )
    builder, files = _Builder(), _Files()

    await _run(job_runtime, spec, builder, files, tmp_path)

    ((name, _, _),) = builder.submits
    mounted = _context(files.uploads[(name, "mounts.tar.gz")])
    assert json.loads(mounted["mounts/nhx-agent-layer/agent.json"])["user"] == "node"
    dockerfile = mounted["mounts/nhx-agent-layer/Dockerfile.nhx-agent-layer"].decode()
    assert dockerfile.splitlines()[-1] == "USER node:node"


async def test_a_task_without_an_agent_user_on_an_image_whose_user_is_unknown_gets_no_layer(
    entity_store, store_task
) -> None:
    """Builder recorded no USER for an image it built before it started to: who trials run as is unknown."""
    digest = await store_task(config={})
    service = AgentLayerService(entity_store, _Jobs(), _allow)

    with pytest.raises(AgentNotLayerableError, match="USER"):
        await _request(service, "sort-task", digest, environment=_prepared(user=None))


@pytest.mark.parametrize(
    ("agent_user", "image_user", "expected"),
    [
        ("agent", "node", "agent"),
        (1001, None, 1001),
        (None, "", None),
        (None, "node", "node"),
        (None, "1000:1000", 1000),
    ],
    ids=["task-names-one", "task-uid", "image-root", "image-name", "image-uid-gid"],
)
def test_the_install_user(agent_user: str | int | None, image_user: str | None, expected: str | int | None) -> None:
    assert install_user(agent_user, image_user) == expected


def test_the_install_user_is_unknown_without_either() -> None:
    with pytest.raises(ImagePlanError, match="USER"):
        install_user(None, None)


async def test_a_layer_on_another_environment_digest_isnt_reused(entity_store, store_task) -> None:
    """A prebuilt image's tag moved and a run prepared the new image: the layer on the old one isn't its layer."""
    jobs = _Jobs()
    digest = await store_task(config={})
    service = AgentLayerService(entity_store, jobs, _allow)
    await _request(service, "sort-task", digest)
    await _make_ready(entity_store, digest)
    moved = "sha256:" + "f" * 64

    layer = await _request(service, "sort-task", digest, environment=_prepared(moved))
    newest = await newest_layer(entity_store, "default", "sort-task", digest, agent_layer_key(_CODEX))

    assert layer is not None and layer.id == "2" and layer.status == "pending"
    assert newest is not None and newest.environment_digest == moved
    assert len(jobs.created) == 2


async def test_tasks_whose_environments_hold_the_same_files_share_one_build(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path
) -> None:
    builder, files = _Builder(), _Files()
    _serve_archive(monkeypatch, {**_ENV, "instruction.md": b"Sort.\n"})
    first, _ = await _requested(entity_store, store_task, "sort-a")
    await _run(job_runtime, first, builder, files, tmp_path)
    _serve_archive(monkeypatch, {**_ENV, "instruction.md": b"Reverse.\n"})
    second, _ = await _requested(entity_store, store_task, "sort-b")

    layer = await _run(job_runtime, second, builder, files, tmp_path)

    assert layer.status == "ready"
    assert len(builder.submits) == 1
    assert files.upload_calls == 2  # the first task's context and mounts; the second task found the build


async def test_a_compose_task_gets_no_layer(job_runtime, entity_store, store_task, monkeypatch, tmp_path) -> None:
    _serve_archive(monkeypatch, {**_ENV, "environment/docker-compose.yaml": b"services:\n  main:\n    build: .\n"})
    spec, _ = await _requested(entity_store, store_task)

    layer = await _run(job_runtime, spec, _Builder(), _Files(), tmp_path)

    assert layer.status == "failed" and "compose" in (layer.error or "")


async def test_a_request_starts_the_layers_job_once(entity_store, store_task) -> None:
    jobs = _Jobs()
    digest = await store_task(config={})
    service = AgentLayerService(entity_store, jobs, _allow)

    first = await _request(service, "sort-task", digest)
    again = await _request(service, "sort-task", digest)

    assert first is not None and again is not None and first.id == again.id == "1"
    assert [request.name for request in jobs.created] == [first.job, first.job]  # the second confirms the same Job
    assert first.agent_key == agent_layer_key(_CODEX)


async def test_the_layers_job_is_granted_its_record(entity_store, store_task) -> None:
    """The grant names the record's immutable ID: a task deleted and stored again restarts at attempt 1."""
    jobs = _Jobs()
    digest = await store_task(config={})

    layer = await _request(AgentLayerService(entity_store, jobs, _allow), "sort-task", digest)

    assert layer is not None
    head = await entity_store.get(TaskEntity, name="sort-task", workspace="default")
    name = layer_entity_name(digest, layer.agent_key, 1)
    stored = await entity_store.get(AgentLayerEntity, name=name, workspace="default", parent=head.id)
    (request,) = jobs.created
    assert request.service_attributes == {
        "agent_layer_build": {
            "workspace": "default",
            "task": "sort-task",
            "revision_digest": digest,
            "agent_key": layer.agent_key,
            "attempt": 1,
            "record_id": stored.id,
        }
    }


async def test_a_layer_whose_job_cant_be_started_is_failed_so_no_run_waits_for_it(entity_store, store_task) -> None:
    class _BrokenJobs(_Jobs):
        async def create(self, request: CreateHelixJobRequest) -> str:
            raise RuntimeError("jobs service unavailable")

    digest = await store_task(config={})
    service = AgentLayerService(entity_store, _BrokenJobs(), _allow)

    with pytest.raises(RuntimeError, match="jobs service unavailable"):
        await _request(service, "sort-task", digest)
    newest = await newest_layer(entity_store, "default", "sort-task", digest, agent_layer_key(_CODEX))

    assert newest is not None and newest.status == "failed"
    assert newest.error is not None and "could not be started" in newest.error


class _JobsIn(_Jobs):
    """Jobs whose every Job is in ``status`` and runs ``owner``'s layer, or no layer without one; records the Jobs
    it reads. With ``error``, a read raises it instead."""

    def __init__(self, status: str, owner: AgentLayerEntity | None = None, *, error: Exception | None = None) -> None:
        super().__init__()
        self.status = status
        self.error = error
        self.reads: list[str] = []
        self.custom_fields = None
        if owner is not None:
            workspace, _, task = owner.task.partition("/")
            spec = AgentLayerBuildSpec(
                workspace=workspace,
                task=task,
                revision_digest=owner.revision_digest,
                agent_key=owner.agent_key,
                attempt=owner.attempt,
            )
            self.custom_fields = agent_layer_build_job_request(spec, name=owner.job, record_id=owner.id).custom_fields

    async def get(self, name: str) -> BuildJob | None:
        self.reads.append(name)
        if self.error is not None:
            raise self.error
        return BuildJob(id=f"id-{name}", status=self.status, custom_fields=self.custom_fields)


async def _requested_layer(entity_store, store_task) -> tuple[str, AgentLayerEntity]:
    """A task revision's digest and its first layer, requested and still pending."""
    digest = await store_task(config={})
    await _request(AgentLayerService(entity_store, _Jobs(), _allow), "sort-task", digest)
    layer = await newest_layer(entity_store, "default", "sort-task", digest, agent_layer_key(_CODEX))
    assert layer is not None and layer.status == "pending"
    return digest, layer


@pytest.mark.parametrize("status", ["completed", "error", "cancelled"])
async def test_a_building_layer_whose_job_ended_without_a_result_is_failed(entity_store, store_task, status) -> None:
    """A Job that couldn't read its record, or whose pod was killed, wrote nothing: no run should wait for it."""
    digest, layer = await _requested_layer(entity_store, store_task)

    settled = await settle_abandoned(entity_store, _JobsIn(status, layer), layer)
    stored = await newest_layer(entity_store, "default", "sort-task", digest, agent_layer_key(_CODEX))

    assert settled.status == "failed"
    assert settled.error == f"agent-layer job {layer.job} ended ({status}) without a result"
    assert stored is not None and stored.status == "failed"


@pytest.mark.parametrize("jobs", [_JobsIn("pending"), _Jobs()], ids=["job-not-ended", "job-not-found"])
async def test_a_building_layer_whose_job_hasnt_ended_is_left_building(entity_store, store_task, jobs) -> None:
    digest, layer = await _requested_layer(entity_store, store_task)

    settled = await settle_abandoned(entity_store, jobs, layer)
    stored = await newest_layer(entity_store, "default", "sort-task", digest, agent_layer_key(_CODEX))

    assert settled.status == "pending"
    assert stored is not None and stored.status == "pending" and stored.db_version == layer.db_version


async def test_a_layer_that_isnt_building_has_its_job_left_unread(entity_store, store_task) -> None:
    digest, _ = await _requested_layer(entity_store, store_task)
    ready = await _make_ready(entity_store, digest)
    jobs = _JobsIn("error")

    settled = await settle_abandoned(entity_store, jobs, ready)

    assert settled.status == "ready"
    assert jobs.reads == []


async def test_a_result_the_job_wrote_after_the_layer_was_read_is_kept(entity_store, store_task) -> None:
    """The Job wrote ready, then ended, between the layer's read and the Job's: the failure isn't written over it."""
    digest, read = await _requested_layer(entity_store, store_task)
    await _make_ready(entity_store, digest)

    settled = await settle_abandoned(entity_store, _JobsIn("completed", read), read)

    assert settled.status == "ready" and settled.error is None


async def test_a_request_for_a_layer_whose_job_ended_without_a_result_starts_a_new_attempt(
    entity_store, store_task
) -> None:
    digest, first = await _requested_layer(entity_store, store_task)
    jobs = _JobsIn("error", first)

    layer = await _request(AgentLayerService(entity_store, jobs, _allow), "sort-task", digest)
    abandoned = await entity_store.get(AgentLayerEntity, name=first.name, workspace="default", parent=first.parent)

    assert layer is not None and layer.id == "2" and layer.status == "pending"
    assert abandoned.status == "failed" and abandoned.error is not None and "without a result" in abandoned.error
    assert [request.name for request in jobs.created] == [layer.job]


async def test_the_run_controllers_layer_read_fails_a_layer_whose_job_ended(entity_store, store_task) -> None:
    """A run waiting on a layer whose Job died stops waiting at its next cycle, not at its 30-minute deadline."""
    digest, layer = await _requested_layer(entity_store, store_task)
    jobs = _JobsIn("error", layer)
    workspaces: list[str] = []
    breaker = JobsBreaker()

    def jobs_in(workspace: str) -> _JobsIn:
        workspaces.append(workspace)
        return jobs

    lookup = agent_layer_lookup(entity_store, jobs_in)
    read = await lookup("default/sort-task", digest, agent_layer_key(_CODEX), breaker)

    assert read is not None and read.status == "failed"
    assert jobs.reads == [layer.job] and workspaces == ["default"]
    assert breaker.reads == 1


async def test_the_run_controllers_layer_read_of_a_missing_task_reads_no_job(entity_store) -> None:
    jobs = _JobsIn("error")

    read = await agent_layer_lookup(entity_store, lambda workspace: jobs)("default/gone", "0" * 64, "k", JobsBreaker())

    assert read is None and jobs.reads == []


async def test_a_job_under_the_layers_name_that_isnt_its_job_leaves_it_building(entity_store, store_task) -> None:
    """The name was reused by a Job that doesn't run this layer: its ending says nothing about the layer."""
    digest, layer = await _requested_layer(entity_store, store_task)

    settled = await settle_abandoned(entity_store, _JobsIn("completed"), layer)
    stored = await newest_layer(entity_store, "default", "sort-task", digest, agent_layer_key(_CODEX))

    assert settled.status == "pending"
    assert stored is not None and stored.status == "pending" and stored.db_version == layer.db_version


@pytest.mark.parametrize("tripped", [False, True], ids=["no-breaker", "tripped-breaker"])
async def test_the_run_controllers_layer_read_skips_the_job_without_a_working_breaker(
    entity_store, store_task, tripped
) -> None:
    """Past the run's wait (no breaker), or once a Jobs call timed out this cycle: the layer is read, its Job isn't."""
    digest, layer = await _requested_layer(entity_store, store_task)
    jobs = _JobsIn("error", layer)
    breaker = None
    if tripped:
        breaker = JobsBreaker()
        breaker.trip()

    read = await agent_layer_lookup(entity_store, lambda workspace: jobs)(
        "default/sort-task", digest, agent_layer_key(_CODEX), breaker
    )

    assert read is not None and read.status == "pending"
    assert jobs.reads == []


@pytest.mark.parametrize(
    ("error", "trips"), [(TimeoutError(), True), (RuntimeError("jobs 403"), False)], ids=["timeout", "refused"]
)
async def test_a_failed_job_read_returns_the_layer_as_read(entity_store, store_task, error, trips) -> None:
    """The layer read still counts, so a ready image is never lost to Jobs; a timeout stops this cycle's Job reads."""
    digest, layer = await _requested_layer(entity_store, store_task)
    jobs = _JobsIn("error", layer, error=error)
    breaker = JobsBreaker()
    lookup = agent_layer_lookup(entity_store, lambda workspace: jobs)

    first = await lookup("default/sort-task", digest, agent_layer_key(_CODEX), breaker)
    await lookup("default/sort-task", digest, agent_layer_key(_CODEX), breaker)

    assert first is not None and first.status == "pending"
    assert breaker.tripped is trips
    assert len(jobs.reads) == (1 if trips else 2)


class _LostWrite:
    """``entity_store``, except a layer's update conflicts (the Job wrote first) and its reread raises ``error``."""

    def __init__(self, entity_store, error: Exception) -> None:
        self._store = entity_store
        self._error = error

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    async def update(self, entity: Any) -> Any:
        raise NemoEntityConflictError(f"stale update for {entity.name}")

    async def get(self, entity_type: Any, **kwargs: Any) -> Any:
        if entity_type is AgentLayerEntity:
            raise self._error
        return await self._store.get(entity_type, **kwargs)


async def test_a_failure_write_whose_outcome_is_unknown_leaves_the_layer_as_read(entity_store, store_task) -> None:
    """The Job may have stored ready: the read layer, not a failure that may not be stored, comes back."""
    _, layer = await _requested_layer(entity_store, store_task)

    with pytest.raises(TimeoutError):
        await settle_abandoned(
            cast(EntityClient, _LostWrite(entity_store, TimeoutError())), _JobsIn("error", layer), layer
        )

    assert layer.status == "pending" and layer.error is None


async def test_the_run_controllers_layer_read_keeps_waiting_when_the_failure_write_is_lost(
    entity_store, store_task
) -> None:
    """An Entity Store timeout isn't a Jobs timeout: the layer comes back as read, and the breaker stays closed."""
    digest, layer = await _requested_layer(entity_store, store_task)
    jobs = _JobsIn("error", layer)
    breaker = JobsBreaker()

    read = await agent_layer_lookup(
        cast(EntityClient, _LostWrite(entity_store, TimeoutError())), lambda workspace: jobs
    )("default/sort-task", digest, agent_layer_key(_CODEX), breaker)

    assert read is not None and read.status == "pending"
    assert not breaker.tripped


async def _make_ready(entity_store, digest: str, attempt: int = 1) -> AgentLayerEntity:
    head = await entity_store.get(TaskEntity, name="sort-task", workspace="default")
    stored = await entity_store.get(
        AgentLayerEntity,
        name=layer_entity_name(digest, agent_layer_key(_CODEX), attempt),
        workspace="default",
        parent=head.id,
    )
    stored.status = "ready"
    return await entity_store.update(stored)


async def test_a_ready_layer_is_returned_without_a_job(entity_store, store_task) -> None:
    jobs = _Jobs()
    digest = await store_task(config={})
    service = AgentLayerService(entity_store, jobs, _allow)
    await _request(service, "sort-task", digest)
    await _make_ready(entity_store, digest)
    jobs.created.clear()

    again = await _request(service, "sort-task", digest)
    newest = await newest_layer(entity_store, "default", "sort-task", digest, agent_layer_key(_CODEX))

    assert again is not None and again.status == "ready" and again.id == "1"
    assert newest is not None and newest.status == "ready" and newest.attempt == 1
    assert jobs.created == []


async def test_a_layer_expires_after_its_runs_timeout_and_the_next_run_starts_another(entity_store, store_task) -> None:
    jobs = _Jobs()
    digest = await store_task(config={})
    service = AgentLayerService(entity_store, jobs, _allow)
    start = datetime(2026, 10, 30, 12, tzinfo=timezone.utc)
    first = await _request(service, "sort-task", digest, now=start)
    await _make_ready(entity_store, digest)

    assert first is not None and first.expires_at == start + _TTL
    before = await _request(service, "sort-task", digest, now=start + _TTL - timedelta(seconds=1))
    after = await _request(service, "sort-task", digest, now=start + _TTL)

    assert before is not None and before.id == "1"
    assert after is not None and after.id == "2" and after.status == "pending"
    second = await newest_layer(entity_store, "default", "sort-task", digest, agent_layer_key(_CODEX))
    # The new attempt reuses no Builder build older than one TTL.
    assert second is not None and second.built_after == start


async def test_a_builder_build_older_than_the_layers_cutoff_is_rebuilt(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path
) -> None:
    _serve_archive(monkeypatch, {**_ENV, "instruction.md": b"Sort.\n"})
    spec, _ = await _requested(entity_store, store_task)
    builder, files = _Builder(), _Files()
    await _run(job_runtime, spec, builder, files, tmp_path)
    ((name, _, _),) = builder.submits
    builder.rows[f"{name}-1"] = _ready(f"{name}-1", created_at=datetime.now(timezone.utc) - 2 * _TTL)
    await _make_ready(entity_store, spec.revision_digest)
    later, _ = await _requested_again(entity_store, spec, now=datetime.now(timezone.utc) + _TTL)

    layer = await _run(job_runtime, later, builder, files, tmp_path)

    assert layer.status == "ready" and layer.image is not None and layer.image.builder_image == f"{name}-2"
    assert [submitted for submitted, _, _ in builder.submits] == [name, name]


async def _requested_again(
    entity_store, spec: AgentLayerBuildSpec, *, now: datetime
) -> tuple[AgentLayerBuildSpec, AgentLayer | None]:
    layer = await _request(AgentLayerService(entity_store, _Jobs(), _allow), spec.task, spec.revision_digest, now=now)
    assert layer is not None
    return spec.model_copy(update={"attempt": int(layer.id)}), layer


async def test_an_agent_whose_setup_isnt_an_install_is_refused(entity_store, store_task) -> None:
    digest = await store_task(config={})
    service = AgentLayerService(entity_store, _Jobs(), _allow)

    with pytest.raises(AgentNotLayerableError):
        await _request(service, "sort-task", digest, AgentLayerRequest(name="oracle"))


def test_the_job_fetches_the_installer_onto_storage_its_build_step_reads() -> None:
    spec = AgentLayerBuildSpec(workspace="default", task="t", revision_digest="e" * 64, agent_key="k", attempt=1)

    request = agent_layer_build_job_request(spec, name="agent-layer-build-x-1", record_id="layer-1")

    assert request.platform_spec is not None
    fetch, build = request.platform_spec.steps
    assert isinstance(fetch.executor, CPUExecutionProvider) and fetch.executor.container is not None
    assert (fetch.executor.container.image or "").rpartition("/")[2].startswith("nhx-agent-installer")
    assert fetch.executor.container.entrypoint == ["/bin/cp"]
    assert fetch.executor.container.command == ["-r", f"/{INSTALLERS_DIR}", "/var/run/scratch/job/"]
    for step in (fetch, build):
        assert [variable.name for variable in step.environment or []] == [PERSISTENT_JOB_STORAGE_PATH_ENVVAR]
    assert build.config == spec.model_dump(mode="json")
    assert is_job_for(request.custom_fields, spec)
    assert not is_job_for(request.custom_fields, spec.model_copy(update={"attempt": 2}))


def test_the_layers_builder_name_covers_everything_the_layer_holds() -> None:
    name = layer_builder_name(environment="e" * 64, agent_key="k", user="agent", platform=None)

    assert name.startswith("harbor-agent-")
    assert name == layer_builder_name(environment="e" * 64, agent_key="k", user="agent", platform=None)
    others = [
        layer_builder_name(environment="f" * 64, agent_key="k", user="agent", platform=None),
        layer_builder_name(environment="e" * 64, agent_key="k2", user="agent", platform=None),
        layer_builder_name(environment="e" * 64, agent_key="k", user="root", platform=None),
        layer_builder_name(environment="e" * 64, agent_key="k", user="agent", platform="linux/arm64"),
    ]
    assert name not in others and len(set(others)) == len(others)


def test_an_installer_link_outside_its_mount_is_refused() -> None:
    with pytest.raises(ValueError, match="links outside /opt/nhx-agent-installer"):
        relative_link("venv/bin/python", "/usr/bin/python3")


# --- another writer: write-safety rules --------------------------------------------------------------------------


class _PendingBuilder(_Builder):
    """Builder whose builds are still pending when submitted, and ready on the next read."""

    async def submit(self, **kwargs):
        submitted = await super().submit(**kwargs)
        pending = [image.model_copy(update={"status": "pending", "digest": None}) for image in submitted.images]
        return SubmitBuildResponse(job=submitted.job, images=pending)


async def test_a_layer_ended_by_another_writer_keeps_that_ending(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path, stored, another_writer
) -> None:
    _serve_archive(monkeypatch, {**_ENV, "instruction.md": b"Sort.\n"})
    spec, _ = await _requested(entity_store, store_task)
    ending = another_writer(spec, status="failed", error="agent-layer job ended without a result")

    layer = await _run(job_runtime, spec, _PendingBuilder(), _Files(), tmp_path, sleep=ending)

    # The last state the server stored for the Job: never `ready`, so the Job doesn't report `completed`.
    assert layer.status == "running"
    record = await stored(spec)
    assert (record.status, record.error) == ("failed", "agent-layer job ended without a result")
    assert job_runtime.puts == 2  # running, then the refused ready write; no failure write after it


async def test_a_layer_worker_that_loses_the_race_stops_without_failing_the_layer(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path, stored, another_writer
) -> None:
    _serve_archive(monkeypatch, {**_ENV, "instruction.md": b"Sort.\n"})
    spec, _ = await _requested(entity_store, store_task)
    newer = another_writer(spec, then_raise=ValueError("Builder answered nonsense"), error="newer")

    layer = await _run(job_runtime, spec, _PendingBuilder(), _Files(), tmp_path, sleep=newer)

    assert layer.status == "running"
    record = await stored(spec)
    assert (record.status, record.error) == ("running", "newer")
    assert job_runtime.puts == 2  # running, then the refused failure write


async def test_a_layer_whose_revision_cant_be_read_is_failed_so_no_run_waits_for_it(
    job_runtime, entity_store, store_task, tmp_path, stored, modify_revision
) -> None:
    spec, _ = await _requested(entity_store, store_task)
    await modify_revision(spec.revision_digest)

    layer = await _run(job_runtime, spec, _Builder(), _Files(), tmp_path)

    assert layer.status == "failed"
    assert (layer.error or "").startswith("agent-layer error: revision")
    assert "does not match its recorded digest" in (layer.error or "")
    assert (await stored(spec)).status == "failed"
    assert job_runtime.puts == 1


async def test_a_ready_write_whose_response_was_lost_keeps_the_layer_ready(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path, stored
) -> None:
    """The ready write commits but its response is lost: the Job sends it again and reports the stored ending."""
    _serve_archive(monkeypatch, {**_ENV, "instruction.md": b"Sort.\n"})
    spec, _ = await _requested(entity_store, store_task)
    job_runtime.lost_responses = {2}

    layer = await _run(job_runtime, spec, _Builder(), _Files(), tmp_path)

    assert layer.status == "ready"
    assert (await stored(spec)).status == "ready"
    assert job_runtime.puts == 3  # running, the ready write whose response was lost, then the same write again


async def test_a_layer_whose_revision_read_keeps_failing_is_failed_so_no_run_waits_for_it(
    job_runtime, entity_store, store_task, tmp_path, stored, monkeypatch
) -> None:
    """Before, the Job exited on the route's 503 without writing, and the layer stayed pending for the runs' wait."""
    spec, _ = await _requested(entity_store, store_task)

    async def timed_out(*args, **kwargs):
        raise httpx.ReadTimeout("Entity Store timed out")

    monkeypatch.setattr(job_runtime_routes, "get_revision", timed_out)

    layer = await _run(job_runtime, spec, _Builder(), _Files(), tmp_path)

    assert (layer.status, layer.error) == ("failed", "agent-layer error: Entity Store timed out")
    assert (await stored(spec)).status == "failed"
    assert job_runtime.puts == 1


async def test_a_layer_whose_revision_read_hangs_is_failed_so_no_run_waits_for_it(
    job_runtime, entity_store, store_task, tmp_path, stored, monkeypatch
) -> None:
    """Before, the Job's request timed out first, it never had the layer to fail, and the layer stayed pending."""
    spec, _ = await _requested(entity_store, store_task)

    async def hangs(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(job_runtime_routes, "get_revision", hangs)
    monkeypatch.setattr(job_runtime_routes, "LAYER_LOAD_SECONDS", 0.05)

    layer = await _run(job_runtime, spec, _Builder(), _Files(), tmp_path)

    assert (layer.status, layer.error) == (
        "failed",
        "agent-layer error: the task revision wasn't read within 0.05 s of the request",
    )
    assert (await stored(spec)).status == "failed"
    assert job_runtime.puts == 1


async def test_an_error_while_polling_fails_the_layer_the_worker_still_owns(
    job_runtime, entity_store, store_task, monkeypatch, tmp_path, stored
) -> None:
    """Before, an error while polling left the layer running until the next run found its Job ended."""
    _serve_archive(monkeypatch, {**_ENV, "instruction.md": b"Sort.\n"})
    spec, _ = await _requested(entity_store, store_task)

    async def broken(seconds: float) -> None:
        raise ValueError("boom")

    layer = await _run(job_runtime, spec, _PendingBuilder(), _Files(), tmp_path, sleep=broken)

    assert (layer.status, layer.error) == ("failed", "agent-layer error: boom")
    assert (await stored(spec)).status == "failed"
