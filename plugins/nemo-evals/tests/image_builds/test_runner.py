# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The task-builder Job's work: plan, submit and follow every image of one build."""

from __future__ import annotations

import hashlib
import io
import tarfile
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import Mock

import httpx
import pytest
from nemo_builder_plugin.entities import ContainerImage, ImageRuntimeConfig, Provenance
from nemo_builder_plugin.schema import BuildMount, FileSetSource, ImageSource, SubmitBuildResponse
from nemo_evals.api.task_definitions.harbor import HarborArchiveSource, HarborTaskDefinition
from nemo_evals.entities import TaskEntity, TaskRevisionEntity
from nemo_evals.image_builds import runner
from nemo_evals.image_builds.builder import builder_name, copy_builder_name
from nemo_evals.image_builds.models import (
    BuildImage,
    ImageBuildRequest,
    TaskImageBuildEntity,
    build_job_name,
)
from nemo_evals.image_builds.runner import TaskImageBuildSpec, read_task_archive, run_task_image_build
from nemo_evals.image_builds.runtime import RuntimeBuildRecords
from nemo_evals.image_builds.service import BuildJob, ImageBuildService
from nemo_evals.jobs.task_image_build import is_job_for, task_image_build_job_request
from nemo_evals.revisions import apply_tag, get_revision, publish_revision
from nemo_helix_plugin.client.errors import ConflictError, PermissionDeniedError
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest

Outcome = Literal["ready", "failed"]
_SEPARATE_VERIFIER = {"verifier": {"environment_mode": "separate"}}


# How every ready image starts, as Builder records it from the image's config.
RUNTIME_CONFIG = ImageRuntimeConfig(entrypoint=["/bin/bash", "-l", "-c"], working_dir="/app")


def _container_image(
    name: str,
    status: Literal["pending", "ready", "failed"] = "pending",
    *,
    detail: str | None = None,
    helper: bool = False,
) -> ContainerImage:
    return ContainerImage(
        name=name,
        workspace="default",
        status=status,
        status_detail=detail,
        labels={"role": "helper"} if helper else {},
        registry="registry.test",
        repository=f"default/{name}",
        digest="sha256:" + "c" * 64 if status == "ready" else None,
        runtime_config=RUNTIME_CONFIG if status == "ready" else None,
        provenance=Provenance(
            build_set=name.rsplit("-", 1)[0],
            revision=int(name.rsplit("-", 1)[1]),
            job=f"default/builder-{name}",
            request_digest="sha256:" + "a" * 64,
        ),
    )


def _submitted(name: str, revision: int) -> SubmitBuildResponse:
    return SubmitBuildResponse(job=f"builder-{name}-{revision}", images=[_container_image(f"{name}-{revision}")])


class _Jobs:
    async def create(self, request: CreateHelixJobRequest) -> str:
        return f"id-{request.name}"

    async def get(self, name: str) -> BuildJob | None:
        return None

    async def cancel(self, job_id: str) -> None:
        pass


class _Builder:
    """Builder whose images finish with ``outcomes[context_path]`` on the first read after submit."""

    def __init__(
        self,
        outcomes: dict[str, Outcome],
        *,
        refuse: bool = False,
        job: str = "active",
        published: dict[str, list[str]] | None = None,
    ) -> None:
        self.outcomes = outcomes
        self.refuse = refuse
        self.job = job
        #: The platforms each prebuilt image is published for, by fully qualified reference.
        self.published = published or {}
        self.images: dict[str, str] = {}
        self.submits: list[FileSetSource | ImageSource] = []
        #: The platform each submit named, by Builder name.
        self.platforms: dict[str, str | None] = {}
        #: The role each submit named, by Builder name; and the images built as a helper, as Builder records them.
        self.roles: dict[str, str | None] = {}
        self.helpers: set[str] = set()

    async def get_image(self, name: str) -> ContainerImage | None:
        context = self.images.get(name)
        if context is None:
            return None
        outcome = self.outcomes[context]
        return _container_image(
            name, outcome, detail="kaniko exited 1" if outcome == "failed" else None, helper=name in self.helpers
        )

    async def submit(
        self,
        *,
        name: str,
        revision: int,
        source: FileSetSource | ImageSource,
        dockerfile: str | None,
        platform: str | None,
        mounts: Sequence[BuildMount] = (),
        role: str | None = None,
    ) -> SubmitBuildResponse:
        self.platforms[name] = platform
        self.roles[name] = role
        if self.refuse:
            raise PermissionDeniedError(httpx.Response(403, json={"detail": "not allowed to build"}))
        what = source.image if isinstance(source, ImageSource) else source.context_path
        assert what is not None
        self.submits.append(source)
        self.images[f"{name}-{revision}"] = what
        if role == "helper":
            self.helpers.add(f"{name}-{revision}")
        return _submitted(name, revision)

    async def job_status(self, job: str) -> str | None:
        return self.job

    async def image_platforms(self, image: str) -> list[str]:
        return self.published.get(image, ["linux/amd64", "linux/arm64"])


async def _no_sleep(seconds: float) -> None:
    pass


async def _allow(workspace: str) -> None:
    pass


def _serve_archive(monkeypatch, files: dict[str, bytes]) -> None:
    """Serve a task archive holding ``files`` as the task's download, through the runner's own temporary file."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(f"sort-task/{name}")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))

    async def download(files_client, ref, output, **kwargs) -> None:
        output.write(buffer.getvalue())

    monkeypatch.setattr("nemo_evals.image_builds.runner.download_verified_async", download)


@pytest.fixture
def archive(monkeypatch) -> None:
    _serve_archive(
        monkeypatch, {"environment/Dockerfile": b"FROM python:3.12\n", "tests/Dockerfile": b"FROM python:3.12-slim\n"}
    )


async def _start(
    entity_store, store_task, *, config: dict, allowed: list[str] | None = None, platform: str | None = None
) -> TaskImageBuildSpec:
    digest = await store_task(config=config)
    service = ImageBuildService(entity_store, _Jobs(), _allow)
    request = ImageBuildRequest(allowed_registries=allowed or [], platform=platform)
    await service.request_build("default", "sort-task", digest, request)
    return TaskImageBuildSpec(workspace="default", task="sort-task", revision_digest=digest, attempt=1)


async def _stored_task_definition(entity_store, spec: TaskImageBuildSpec) -> HarborTaskDefinition:
    head = await entity_store.get(TaskEntity, name="sort-task", workspace="default")
    revision = await get_revision(entity_store, TaskRevisionEntity, head, spec.revision_digest)
    assert isinstance(revision.spec, HarborTaskDefinition)
    return revision.spec


async def _run(
    job_runtime, spec: TaskImageBuildSpec, builder: _Builder, *, sleep=_no_sleep, **kwargs
) -> TaskImageBuildEntity:
    """Run the build as its Job does: its record read and written through the job-runtime routes."""
    return await run_task_image_build(
        RuntimeBuildRecords(job_runtime.client, spec), files=Mock(), builder=builder, sleep=sleep, **kwargs
    )


@pytest.mark.parametrize("binding", ["ready", "delayed", "missing", "replacement"])
async def test_worker_requires_its_trusted_job_binding(job_runtime, entity_store, store_task, stored, binding) -> None:
    spec = await _start(entity_store, store_task, config={})
    build = await stored(spec)
    job_uid = build.job_id
    assert job_uid
    if binding in {"delayed", "missing"}:
        build.job_id = None
        await entity_store.update(build)
    builder = _Builder({})
    elapsed = 0

    async def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds
        if binding == "delayed":
            current = await stored(spec)
            current.job_id = job_uid
            await entity_store.update(current)

    async def run() -> TaskImageBuildEntity:
        return await _run(
            job_runtime,
            spec,
            builder,
            job_uid="replacement-id" if binding == "replacement" else job_uid,
            sleep=sleep,
            clock=lambda: elapsed,
        )

    if binding in {"missing", "replacement"}:
        with pytest.raises(TimeoutError if binding == "missing" else PermissionError):
            await run()
        assert builder.submits == []
        assert (await stored(spec)).status == "pending"
    else:
        await run()
        assert elapsed == (1 if binding == "delayed" else 0)


class _RefusingRecords:
    """Records whose loads raise what ``refuse`` returns for the load's number, else read through."""

    def __init__(self, records: RuntimeBuildRecords, refuse) -> None:
        self._records = records
        self._refuse = refuse
        self.loads = 0

    @property
    def acknowledged(self) -> TaskImageBuildEntity:
        return self._records.acknowledged

    async def load(self):
        self.loads += 1
        if (error := self._refuse(self.loads)) is not None:
            raise error
        return await self._records.load()

    async def save(self, build: TaskImageBuildEntity) -> TaskImageBuildEntity:
        return await self._records.save(build)

    async def resend_unconfirmed(self) -> None:
        await self._records.resend_unconfirmed()


@pytest.mark.parametrize("response", ["pending-then-bound", "pending-timeout", "unrelated-conflict", "forbidden"])
async def test_worker_retries_only_binding_pending_reads(
    job_runtime, entity_store, store_task, archive, stored, response
) -> None:
    spec = await _start(entity_store, store_task, config={})
    bound = await stored(spec)
    assert bound.job_id is not None
    elapsed = 0
    builder = _Builder({"sort-task/environment": "ready"})

    def refuse(load: int) -> Exception | None:
        if response == "forbidden":
            return PermissionDeniedError(httpx.Response(403))
        if response != "pending-then-bound" or load == 1:
            code = "other_conflict" if response == "unrelated-conflict" else "task_image_build_binding_pending"
            return ConflictError(httpx.Response(409, json={"detail": {"code": code}}))
        return None

    async def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    records = _RefusingRecords(RuntimeBuildRecords(job_runtime.client, spec), refuse)

    async def run() -> TaskImageBuildEntity:
        return await run_task_image_build(
            records,
            files=Mock(),
            builder=builder,
            job_uid=bound.job_id,
            sleep=sleep,
            clock=lambda: elapsed,
            poll_interval=0,
        )

    if response == "pending-then-bound":
        result = await run()
        assert result.status == "ready"
        assert records.loads == 2 and elapsed == 1
    else:
        expected = {
            "pending-timeout": TimeoutError,
            "unrelated-conflict": ConflictError,
            "forbidden": PermissionDeniedError,
        }
        with pytest.raises(expected[response]):
            await run()
        assert builder.submits == []
        assert (await stored(spec)).status == "pending"
        if response != "pending-timeout":
            assert records.loads == 1 and elapsed == 0


async def test_main_and_verifier_built_makes_the_build_ready(
    job_runtime, entity_store, store_task, archive, stored
) -> None:
    spec = await _start(entity_store, store_task, config=_SEPARATE_VERIFIER)
    builder = _Builder({"sort-task/environment": "ready", "sort-task/tests": "ready"})

    build = await _run(job_runtime, spec, builder)

    assert build.status == "ready"
    assert build.error is None
    assert [(image.type, image.status) for image in build.images] == [("main", "ready"), ("verifier", "ready")]
    assert all(image.image_ref and image.builder_image and image.build_job for image in build.images)
    # How each image starts comes with it, so the task Job can restore its ENTRYPOINT.
    assert all(image.runtime_config == RUNTIME_CONFIG for image in build.images)
    assert await stored(spec) == build


async def test_one_failed_image_fails_the_build_with_its_reason(job_runtime, entity_store, store_task, archive) -> None:
    spec = await _start(entity_store, store_task, config=_SEPARATE_VERIFIER)
    builder = _Builder({"sort-task/environment": "ready", "sort-task/tests": "failed"})

    build = await _run(job_runtime, spec, builder)

    assert build.status == "failed"
    assert build.error == "verifier: kaniko exited 1"


async def test_a_prebuilt_image_is_copied_alongside_built_ones(job_runtime, entity_store, store_task, archive) -> None:
    config = {"environment": {"docker_image": "ghcr.io/org/sort:1"}, "verifier": {"environment": {"cpus": 1}}}
    spec = await _start(entity_store, store_task, config=config)
    builder = _Builder({"ghcr.io/org/sort:1": "ready", "sort-task/tests": "ready"})

    build = await _run(job_runtime, spec, builder)

    assert build.status == "ready"
    assert builder.submits[0] == ImageSource(image="ghcr.io/org/sort:1")
    main = build.images[0]
    assert (main.source, main.status) == ("prebuilt", "ready")
    assert main.builder_image is not None and main.builder_image.startswith("harbor-img-")


async def test_a_copy_is_submitted_by_its_fully_qualified_reference(
    job_runtime, entity_store, store_task, archive
) -> None:
    """Two spellings of one image share a Builder name, so they must send the same request."""
    spec = await _start(entity_store, store_task, config={"environment": {"docker_image": "ubuntu:24.04"}})
    builder = _Builder({"docker.io/library/ubuntu:24.04": "ready"})

    await _run(job_runtime, spec, builder)

    assert builder.submits == [ImageSource(image="docker.io/library/ubuntu:24.04")]


async def test_an_image_whose_builder_job_ended_without_it_fails(
    job_runtime, entity_store, store_task, archive
) -> None:
    """Builder leaves a failed build's image pending, so its ended job is what says it won't finish."""
    spec = await _start(entity_store, store_task, config={})

    class _Abandoned(_Builder):
        async def get_image(self, name: str) -> ContainerImage | None:
            return None if name not in self.images else _container_image(name)

    ticks = iter(range(0, 10_000, 100))
    build = await _run(job_runtime, spec, _Abandoned({}, job="error"), timeout=250, clock=lambda: next(ticks))

    assert build.status == "failed"
    assert build.error is not None and build.error.startswith("main: Builder job builder-harbor-env-")
    assert build.error.endswith("ended (error) without the image")


async def test_an_unbuildable_task_fails_with_the_plan_error(
    job_runtime, entity_store, store_task, monkeypatch
) -> None:
    _serve_archive(monkeypatch, {"environment/Dockerfile": b"FROM python:3.12\n"})
    spec = await _start(entity_store, store_task, config=_SEPARATE_VERIFIER)

    build = await _run(job_runtime, spec, _Builder({}))

    assert build.status == "failed"
    assert build.error is not None and build.error.startswith("verifier_dockerfile_missing")


async def test_builder_refusing_a_build_fails_the_image(job_runtime, entity_store, store_task, archive) -> None:
    spec = await _start(entity_store, store_task, config={})

    build = await _run(job_runtime, spec, _Builder({}, refuse=True))

    assert build.status == "failed"
    assert build.error is not None and "not allowed to build" in build.error


async def test_an_unexpected_error_fails_the_build_instead_of_leaving_it_running(
    job_runtime, entity_store, store_task, monkeypatch, stored
) -> None:
    spec = await _start(entity_store, store_task, config={})

    async def corrupt(files_client, ref, output, **kwargs) -> None:
        raise ValueError("Downloaded object checksum mismatch")

    monkeypatch.setattr("nemo_evals.image_builds.runner.download_verified_async", corrupt)

    build = await _run(job_runtime, spec, _Builder({}))

    assert build.status == "failed"
    assert build.error == "task-builder error: Downloaded object checksum mismatch"
    assert (await stored(spec)).status == "failed"


async def test_a_build_that_never_finishes_times_out(job_runtime, entity_store, store_task, archive) -> None:
    spec = await _start(entity_store, store_task, config={})

    class _Stuck(_Builder):
        async def get_image(self, name: str) -> ContainerImage | None:
            return None if name not in self.images else _container_image(name)

    ticks = iter(range(0, 10_000, 100))
    build = await _run(job_runtime, spec, _Stuck({}), timeout=250, clock=lambda: next(ticks))

    assert build.status == "failed"
    assert build.error == "main: no result from Builder within 250 seconds"


async def test_a_finished_build_is_left_alone(job_runtime, entity_store, store_task, archive) -> None:
    spec = await _start(entity_store, store_task, config={})
    first = await _run(job_runtime, spec, _Builder({"sort-task/environment": "ready"}))
    builder = _Builder({"sort-task/environment": "failed"})

    again = await _run(job_runtime, spec, builder)

    assert again == first
    assert builder.submits == []


class _RecordingJobs(_Jobs):
    def __init__(self) -> None:
        self.created: list[CreateHelixJobRequest] = []

    async def create(self, request: CreateHelixJobRequest) -> str:
        self.created.append(request)
        return f"id-{request.name}"

    async def get(self, name: str) -> BuildJob | None:
        return next(
            (
                BuildJob(id=f"id-{name}", status="active", custom_fields=job.custom_fields)
                for job in self.created
                if job.name == name
            ),
            None,
        )


async def _republish(entity_store, harbor_digest: str) -> None:
    """Publish the task again with different contents, as Harbor hashes them."""
    head = await entity_store.get(TaskEntity, name="sort-task", workspace="default")
    harbor_hash = head.spec.harbor_hash.model_copy(update={"digest": harbor_digest})
    head.spec = head.spec.model_copy(update={"harbor_hash": harbor_hash})
    await publish_revision(entity_store, entity_store, head, TaskRevisionEntity)


async def test_revisions_with_the_same_contents_share_one_build(job_runtime, entity_store, store_task, archive) -> None:
    """Publishing A, B, then A again makes revisions 1, 2 and 3; 1 and 3 hold the same contents, so the same images."""
    digest = await store_task(config={})
    head = await entity_store.get(TaskEntity, name="sort-task", workspace="default")
    await apply_tag(entity_store, entity_store, TaskRevisionEntity, head, "v1", digest)
    await _republish(entity_store, "c" * 64)
    await _republish(entity_store, "b" * 64)
    jobs = _RecordingJobs()
    service = ImageBuildService(entity_store, jobs, _allow)

    first = await service.request_build("default", "sort-task", "v1", ImageBuildRequest())
    again = await service.request_build("default", "sort-task", "latest", ImageBuildRequest())
    assert first is not None and again == first
    # The service creates the Job each time and relies on Jobs refusing a name it already holds.
    assert len({job.name for job in jobs.created}) == 1
    job = jobs.created[0]

    build = await _run(
        job_runtime, TaskImageBuildSpec.model_validate(job.spec), _Builder({"sort-task/environment": "ready"})
    )

    assert build.status == "ready"
    for fragment in ("v1", "latest", digest):
        page = await service.list_builds("default", "sort-task", fragment)
        assert page is not None
        [listed] = page.data
        assert listed.status == "ready"


@pytest.mark.parametrize(("status", "job_status"), [("ready", "completed"), ("failed", "failed")])
def test_job_fails_when_the_build_fails(monkeypatch, status: str, job_status: str) -> None:
    """The Job's exit status is what Jobs shows, so a failed build must not exit as success."""
    from nemo_evals.jobs.task_image_build import TaskImageBuildJob
    from nemo_helix_plugin.client.client import AsyncNemoClient

    async def run(records, **clients):
        return Mock(status=status)

    monkeypatch.setattr("nemo_evals.jobs.task_image_build.run_task_image_build", run)
    config = TaskImageBuildSpec(workspace="default", task="t", revision_digest="a" * 64, attempt=1)

    result = TaskImageBuildJob().run(
        config.model_dump(), ctx=Mock(), async_client=AsyncNemoClient(base_url="http://platform.test")
    )

    assert result["status"] == job_status


def test_a_job_left_by_a_build_kept_under_its_revision_is_never_adopted() -> None:
    """Builds used to be kept under a revision; a Job one of them left must not stand in for a build kept by contents.

    Adopted, the old Job would never write the new record, and the next request would fail it as abandoned.
    """
    digest = "a" * 64
    spec = TaskImageBuildSpec(workspace="default", task="sort-task", revision_digest=digest, attempt=1)
    old_name = f"task-image-build-{hashlib.sha256(f'default/sort-task#{digest}'.encode()).hexdigest()[:16]}-1"

    assert build_job_name("default/sort-task", digest, 1) != old_name
    assert not is_job_for({"task_image_build": f"default/sort-task#{digest}/1"}, spec)
    assert is_job_for(task_image_build_job_request(spec, name="any", record_id="build-1").custom_fields, spec)


@pytest.fixture
def pinned_archive(monkeypatch) -> None:
    """A task whose environment Dockerfile pins linux/amd64."""
    _serve_archive(
        monkeypatch,
        {
            "environment/Dockerfile": b"FROM --platform=linux/amd64 python:3.12\n",
            "tests/Dockerfile": b"FROM python:3.12\n",
        },
    )


async def test_the_requested_platform_builds_every_image(job_runtime, entity_store, store_task, archive) -> None:
    spec = await _start(entity_store, store_task, config=_SEPARATE_VERIFIER, platform="linux/arm64")
    builder = _Builder({"sort-task/environment": "ready", "sort-task/tests": "ready"})

    build = await _run(job_runtime, spec, builder)

    assert build.status == "ready"
    assert [image.platform for image in build.images] == ["linux/arm64", "linux/arm64"]
    assert list(builder.platforms.values()) == ["linux/arm64", "linux/arm64"]


async def test_without_a_platform_builder_builds_for_its_default(
    job_runtime, entity_store, store_task, archive
) -> None:
    """A build for the deployment's default platform is named by its context's contents and Dockerfile alone."""
    spec = await _start(entity_store, store_task, config=_SEPARATE_VERIFIER)
    builder = _Builder({"sort-task/environment": "ready", "sort-task/tests": "ready"})

    build = await _run(job_runtime, spec, builder)

    assert builder.platforms == {
        builder_name(context_digest=image.context_digest or "", dockerfile="Dockerfile"): None for image in build.images
    }


async def test_a_dockerfile_pinned_platform_is_built_for(job_runtime, entity_store, store_task, pinned_archive) -> None:
    spec = await _start(entity_store, store_task, config=_SEPARATE_VERIFIER)
    builder = _Builder({"sort-task/environment": "ready", "sort-task/tests": "ready"})

    build = await _run(job_runtime, spec, builder)

    assert [(image.type, image.platform) for image in build.images] == [("main", "linux/amd64"), ("verifier", None)]


async def test_a_request_for_another_platform_than_the_task_pins_fails(
    job_runtime, entity_store, store_task, pinned_archive
) -> None:
    spec = await _start(entity_store, store_task, config=_SEPARATE_VERIFIER, platform="linux/arm64")
    builder = _Builder({"sort-task/environment": "ready", "sort-task/tests": "ready"})

    build = await _run(job_runtime, spec, builder)

    assert build.status == "failed"
    assert build.error is not None and build.error.startswith("platform_conflict: main is pinned to linux/amd64")
    assert builder.submits == []


async def _submit_db_build(builder: _Builder, image_type: str, *, rebuild: bool = False) -> ContainerImage:
    """Submit an image of ``image_type`` built from one context, the same whichever image it is."""
    image = BuildImage(
        type=image_type, source="dockerfile", context_path="db", dockerfile="Dockerfile", context_digest="d"
    )
    definition = cast(
        HarborTaskDefinition, SimpleNamespace(source=SimpleNamespace(fileset_ref="default/tasks#task.tar.gz"))
    )
    return await runner._submit_build(builder, image, definition, rebuild=rebuild)


@pytest.mark.parametrize("rebuild", [False, True], ids=["build", "rebuild"])
@pytest.mark.parametrize(("image_type", "role"), [("main", None), ("verifier", None), ("service/db", "helper")])
async def test_only_a_compose_service_is_built_as_a_helper(
    image_type: str, role: Literal["helper"] | None, rebuild: bool
) -> None:
    builder = _Builder({"db": "ready"})

    await _submit_db_build(builder, image_type, rebuild=rebuild)

    # The role is no part of the name: Builder records it on the build.
    assert builder.roles == {builder_name(context_digest="d", dockerfile="Dockerfile"): role}


@pytest.mark.parametrize(
    ("image_types", "builds"),
    [(("main", "service/db"), 1), (("service/db", "service/cache"), 1), (("service/db", "main"), 2)],
    ids=["a-service-uses-the-main-build", "services-share-a-build", "main-never-uses-a-services-build"],
)
async def test_images_built_from_one_context_share_a_build_that_suits_their_role(
    image_types: tuple[str, str], builds: int
) -> None:
    """A remote build service checks only a main image, so a build made as a helper may not run as one."""
    builder = _Builder({"db": "ready"})

    used = [(await _submit_db_build(builder, image_type)).name for image_type in image_types]

    assert len(builder.submits) == builds
    assert len(set(used)) == builds


async def test_a_rebuild_takes_each_role_to_its_own_build_of_one_context() -> None:
    """Builder holds a revision for one request, and a role is part of the request: each role rejoins its own."""
    builder = _Builder({"db": "ready"})
    name = builder_name(context_digest="d", dockerfile="Dockerfile")

    used = [
        (await _submit_db_build(builder, image_type, rebuild=True)).name
        for image_type in ("main", "service/db", "main", "service/db")
    ]

    assert used == [f"{name}-1", f"{name}-2", f"{name}-1", f"{name}-2"]
    assert builder.helpers == {f"{name}-2"}


async def test_a_prebuilt_image_published_for_one_platform_is_copied_for_it(
    job_runtime, entity_store, store_task, archive
) -> None:
    spec = await _start(entity_store, store_task, config={"environment": {"docker_image": "ubuntu:24.04"}})
    reference = "docker.io/library/ubuntu:24.04"
    builder = _Builder({reference: "ready"}, published={reference: ["linux/arm64", "unknown/unknown"]})

    build = await _run(job_runtime, spec, builder)

    assert build.images[0].platform == "linux/arm64"
    assert builder.platforms == {copy_builder_name(reference, "linux/arm64"): "linux/arm64"}


async def test_a_prebuilt_image_published_for_several_platforms_follows_the_default(
    job_runtime, entity_store, store_task, archive
) -> None:
    spec = await _start(entity_store, store_task, config={"environment": {"docker_image": "ubuntu:24.04"}})
    reference = "docker.io/library/ubuntu:24.04"
    builder = _Builder({reference: "ready"}, published={reference: ["linux/amd64", "linux/arm64"]})

    await _run(job_runtime, spec, builder)

    assert builder.platforms == {copy_builder_name(reference): None}


async def test_an_archive_read_for_its_listing_does_not_point_at_its_deleted_download(monkeypatch) -> None:
    _serve_archive(monkeypatch, {"environment/Dockerfile": b"FROM python:3.12\n"})

    archive = await read_task_archive(
        Mock(), HarborArchiveSource(fileset_ref="default/f#a/task_archive", files_hash="a" * 64)
    )

    assert archive.has("environment/Dockerfile")
    assert archive.text("environment/Dockerfile") is None


def test_build_recorded_with_role_still_loads() -> None:
    """Builds recorded before `role` was renamed to `type` keep loading, and are saved back with `type`."""
    image = BuildImage.model_validate({"role": "service/db", "source": "prebuilt", "image": "redis:7"})

    assert image.type == "service/db"
    assert "role" not in image.model_dump()


async def _build_named(job_runtime, entity_store, store_task, name: str, builder: _Builder) -> TaskImageBuildEntity:
    """Store task ``name`` and run its first image build over the archive being served."""
    digest = await store_task(name)
    await ImageBuildService(entity_store, _Jobs(), _allow).request_build("default", name, digest, ImageBuildRequest())
    spec = TaskImageBuildSpec(workspace="default", task=name, revision_digest=digest, attempt=1)
    return await _run(job_runtime, spec, builder)


def _two_tasks_archive(instruction: bytes, dockerfile: bytes = b"FROM python:3.12\n") -> dict[str, bytes]:
    return {"instruction.md": instruction, "environment/Dockerfile": dockerfile, "environment/setup.sh": b"echo hi\n"}


async def test_a_task_whose_context_holds_the_same_files_uses_the_existing_build(
    job_runtime, entity_store, store_task, monkeypatch
) -> None:
    """Tasks that differ only outside their build context share one Builder build."""
    builder = _Builder({"sort-task/environment": "ready"})
    _serve_archive(monkeypatch, _two_tasks_archive(b"Sort the list.\n"))
    first = await _build_named(job_runtime, entity_store, store_task, "sort-a", builder)

    _serve_archive(monkeypatch, _two_tasks_archive(b"Sort the list in reverse.\n"))
    second = await _build_named(job_runtime, entity_store, store_task, "sort-b", builder)

    assert len(builder.submits) == 1
    assert first.status == second.status == "ready"
    assert first.images[0].image_ref == second.images[0].image_ref
    assert first.images[0].builder_image == second.images[0].builder_image


async def test_a_rebuild_takes_a_ready_build_to_builder_again(job_runtime, entity_store, store_task, archive) -> None:
    """A ready build may be for the default platform before it changed; only Builder knows the default now."""
    spec = await _start(entity_store, store_task, config=_SEPARATE_VERIFIER)
    builder = _Builder({"sort-task/environment": "ready", "sort-task/tests": "ready"})
    await _run(job_runtime, spec, builder)
    service = ImageBuildService(entity_store, _Jobs(), _allow)
    await service.request_build("default", "sort-task", spec.revision_digest, ImageBuildRequest(rebuild=True))

    rebuilt = await _run(job_runtime, spec.model_copy(update={"attempt": 2}), builder)

    assert rebuilt.status == "ready" and len(builder.submits) == 4


async def test_a_context_with_different_files_gets_its_own_build(
    job_runtime, entity_store, store_task, monkeypatch
) -> None:
    builder = _Builder({"sort-task/environment": "ready"})
    _serve_archive(monkeypatch, _two_tasks_archive(b"Sort.\n"))
    first = await _build_named(job_runtime, entity_store, store_task, "sort-a", builder)

    _serve_archive(monkeypatch, _two_tasks_archive(b"Sort.\n", dockerfile=b"FROM python:3.13\n"))
    second = await _build_named(job_runtime, entity_store, store_task, "sort-b", builder)

    assert len(builder.submits) == 2
    assert first.images[0].context_digest != second.images[0].context_digest


async def test_main_and_verifier_with_identical_contexts_share_one_build(
    job_runtime, entity_store, store_task, monkeypatch
) -> None:
    _serve_archive(
        monkeypatch, {"environment/Dockerfile": b"FROM python:3.12\n", "tests/Dockerfile": b"FROM python:3.12\n"}
    )
    builder = _Builder({"sort-task/environment": "ready", "sort-task/tests": "ready"})

    build = await _run(job_runtime, await _start(entity_store, store_task, config=_SEPARATE_VERIFIER), builder)

    assert build.status == "ready"
    assert len(builder.submits) == 1
    assert build.images[0].image_ref == build.images[1].image_ref


# --- another writer: write-safety rules --------------------------------------------------------------------------


async def test_a_build_ended_by_another_writer_keeps_that_ending(
    job_runtime, entity_store, store_task, archive, stored, another_writer
):
    """Evals fails an abandoned build while its Job still runs: the Job's ready write is refused, and it stops."""
    spec = await _start(entity_store, store_task, config={})
    ending = another_writer(spec, status="failed", error="task-builder job ended without a result")

    build = await _run(job_runtime, spec, _Builder({"sort-task/environment": "ready"}), sleep=ending)

    # The last state the server stored for the Job: never `ready`, so the Job doesn't report `completed`.
    assert build.status == "running"
    record = await stored(spec)
    assert (record.status, record.error) == ("failed", "task-builder job ended without a result")
    assert job_runtime.puts == 2  # running, then the refused ready write; no failure write after it


async def test_a_late_write_cannot_undo_a_newer_one(
    job_runtime, entity_store, store_task, archive, stored, another_writer
) -> None:
    spec = await _start(entity_store, store_task, config={})
    newer = another_writer(spec, error="newer")

    build = await _run(job_runtime, spec, _Builder({"sort-task/environment": "ready"}), sleep=newer)

    assert build.status == "running"
    record = await stored(spec)
    assert (record.status, record.error) == ("running", "newer")


async def test_a_worker_that_loses_the_race_stops_without_failing_the_build(
    job_runtime, entity_store, store_task, archive, stored, another_writer
) -> None:
    """An error after another writer changed the record: the failure write is refused too, and nothing follows it."""
    spec = await _start(entity_store, store_task, config={})
    newer = another_writer(spec, then_raise=ValueError("Builder answered nonsense"), error="newer")

    build = await _run(job_runtime, spec, _Builder({"sort-task/environment": "ready"}), sleep=newer)

    assert build.status == "running"
    record = await stored(spec)
    assert (record.status, record.error) == ("running", "newer")
    assert job_runtime.puts == 2  # running, then the refused failure write


async def test_a_ready_write_whose_response_was_lost_keeps_the_build_ready(
    job_runtime, entity_store, store_task, archive, stored
) -> None:
    """The ready write commits but its response is lost: the Job sends it again and reports the stored ending."""
    spec = await _start(entity_store, store_task, config={})
    job_runtime.lost_responses = {3}

    build = await _run(job_runtime, spec, _Builder({"sort-task/environment": "ready"}))

    assert build.status == "ready"
    assert (await stored(spec)).status == "ready"
    # running, the images' progress, the ready write whose response was lost, then the same write again
    assert job_runtime.puts == 4


async def test_a_progress_write_whose_response_was_lost_is_settled_before_the_failure(
    job_runtime, entity_store, store_task, archive, stored
) -> None:
    """The running write commits but its response is lost: the failure is written after it, not refused by it."""
    spec = await _start(entity_store, store_task, config={})
    job_runtime.lost_responses = {1}

    build = await _run(job_runtime, spec, _Builder({"sort-task/environment": "ready"}))

    assert build.status == "failed"
    assert (build.error or "").startswith("task-builder error: ")
    assert (await stored(spec)).status == "failed"
    assert job_runtime.puts == 3  # the running write, the same write again, then the failure


async def test_an_error_while_polling_fails_the_build_the_worker_still_owns(
    job_runtime, entity_store, store_task, archive, stored
) -> None:
    spec = await _start(entity_store, store_task, config={})

    async def broken(seconds: float) -> None:
        raise ValueError("boom")

    build = await _run(job_runtime, spec, _Builder({"sort-task/environment": "ready"}), sleep=broken)

    assert (build.status, build.error) == ("failed", "task-builder error: boom")
    assert (await stored(spec)).status == "failed"
