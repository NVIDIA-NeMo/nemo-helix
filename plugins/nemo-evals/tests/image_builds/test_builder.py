# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Finding or starting the Builder build of one image, and the HTTP calls behind it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import httpx
import pytest
from nemo_builder_plugin.entities import ContainerImage, Provenance
from nemo_builder_plugin.schema import BuildMount, FileSetSource, ImageSource, SubmitBuildResponse
from nemo_evals.image_builds import builder as builder_module
from nemo_evals.image_builds.builder import (
    HttpImageBuilder,
    adopt_or_build,
    archive_source,
    builder_name,
    copy_builder_name,
    ensure_build,
)
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import ConflictError, PermissionDeniedError

_SOURCE = FileSetSource(fileset="default/harbor-tasks", archive="sort/abc/task_archive", context_path="sort/tests")


def _container_image(
    name: str, status: Literal["pending", "ready", "failed"] = "pending", *, detail: str | None = None
) -> ContainerImage:
    return ContainerImage(
        name=name,
        workspace="default",
        status=status,
        status_detail=detail,
        registry="registry.test",
        repository=f"default/{name}",
        digest="sha256:" + "c" * 64 if status == "ready" else None,
        provenance=Provenance(
            build_set=name.rsplit("-", 1)[0],
            revision=int(name.rsplit("-", 1)[1]),
            job=f"default/builder-{name}",
            request_digest="sha256:" + "a" * 64,
        ),
    )


def _submitted(name: str, revision: int) -> SubmitBuildResponse:
    return SubmitBuildResponse(job=f"builder-{name}-{revision}", images=[_container_image(f"{name}-{revision}")])


class _Builder:
    def __init__(
        self,
        revisions: list[Literal["pending", "ready", "failed"]],
        *,
        job: str | None = "active",
        conflicting: frozenset[int] = frozenset(),
        appearing: frozenset[int] = frozenset(),
        written: datetime | None = None,
    ) -> None:
        self.statuses = revisions
        #: When every row was written; None leaves it unrecorded, as if long ago.
        self.written = written
        self.job = job
        #: Revisions Builder holds for another request.
        self.conflicting = conflicting
        #: Revisions another request writes just before this one's submit: a 409, and a pending row to read.
        self.appearing = set(appearing)
        self.submitted: list[int] = []

    async def get_image(self, name: str) -> ContainerImage | None:
        revision = int(name.rsplit("-", 1)[1])
        if revision > len(self.statuses):
            return None
        image = _container_image(name, self.statuses[revision - 1])
        image._created_at = self.written
        return image

    async def job_status(self, job: str) -> str | None:
        return self.job

    async def submit(
        self,
        *,
        name: str,
        revision: int,
        source: FileSetSource | ImageSource,
        dockerfile: str | None,
        platform: str | None,
        mounts: Sequence[BuildMount] = (),
        labels: Mapping[str, str] | None = None,
    ) -> SubmitBuildResponse:
        self.submitted.append(revision)
        if revision in self.appearing:
            self.appearing.discard(revision)
            self.statuses.append("pending")
            raise ConflictError(httpx.Response(409, json={"detail": "submitted by alice"}))
        if revision in self.conflicting:
            raise ConflictError(httpx.Response(409, json={"detail": "a revision names one request"}))
        return _submitted(name, revision)

    async def image_platforms(self, image: str) -> list[str]:
        return []


@pytest.mark.parametrize(
    ("existing", "submitted"),
    [
        ([], 1),
        (["pending"], 1),
        (["ready"], 1),
        (["failed"], 2),
        (["failed", "pending"], 2),
        (["failed", "failed"], 3),
    ],
)
async def test_ensure_build_resubmits_the_newest_revision_unless_it_failed(
    existing: list[Literal["pending", "ready", "failed"]], submitted: int
) -> None:
    builder = _Builder(existing)

    await ensure_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [submitted]


async def test_ensure_build_moves_past_a_revision_builder_holds_for_another_request() -> None:
    """Such as one built for the platform the deployment used to default to."""
    builder = _Builder(["ready"], conflicting=frozenset({1}))

    submitted = await ensure_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [1, 2]
    assert submitted.job == "builder-harbor-env-0123456789ab-2"


async def test_ensure_build_reads_again_after_losing_the_race_for_a_revision() -> None:
    """Another member's submit wrote the row first, and Builder refuses this one until their job exists."""
    builder = _Builder([], appearing=frozenset({1}))

    submitted = await ensure_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [1, 1]
    assert submitted.job == "builder-harbor-env-0123456789ab-1"


class _JobComing(_Builder):
    """Revision 1 is another member's, written moments ago: Builder refuses this request's submit of it until its
    job exists, which it does after ``checks`` reads of the job, or never when None. Once it exists, a submit of the
    same request joins it, and one of ``different`` is refused as another request's."""

    def __init__(self, *, checks: int | None, different: bool = False) -> None:
        super().__init__(["pending"], job=None, written=datetime.now(timezone.utc))
        self.checks = checks
        self.different = different

    async def job_status(self, job: str) -> str | None:
        if self.checks is not None:
            if self.checks == 0:
                self.job = "active"
            self.checks -= 1
        return self.job

    async def submit(
        self,
        *,
        name: str,
        revision: int,
        source: FileSetSource | ImageSource,
        dockerfile: str | None,
        platform: str | None,
        mounts: Sequence[BuildMount] = (),
        labels: Mapping[str, str] | None = None,
    ) -> SubmitBuildResponse:
        if revision == 1 and (self.job is None or self.different):
            self.submitted.append(revision)
            raise ConflictError(httpx.Response(409, json={"detail": "refused"}))
        return await super().submit(
            name=name, revision=revision, source=source, dockerfile=dockerfile, platform=platform, mounts=mounts
        )


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(builder_module, "_JOB_WAITS", (0.0, 0.0, 0.0))


async def test_ensure_build_joins_a_revision_once_its_job_appears(no_waiting: None) -> None:
    """Another member's submit wrote it moments ago and is creating its job: a build of the next revision would
    build the same image twice."""
    builder = _JobComing(checks=2)

    submitted = await ensure_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [1, 1]
    assert submitted.job == "builder-harbor-env-0123456789ab-1"


async def test_ensure_build_joins_a_revision_whose_job_appeared_just_after_the_refusal(no_waiting: None) -> None:
    builder = _JobComing(checks=1)

    submitted = await ensure_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [1, 1]
    assert submitted.job == "builder-harbor-env-0123456789ab-1"


async def test_ensure_build_moves_on_when_the_revisions_job_never_appears(no_waiting: None) -> None:
    """Its submit died, or Jobs refused the job: a revision whose job won't come would fail once JOB_GRACE is up."""
    builder = _JobComing(checks=None)

    submitted = await ensure_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [1, 2]
    assert submitted.job == "builder-harbor-env-0123456789ab-2"


async def test_ensure_build_moves_on_when_the_revision_whose_job_appears_is_another_requests(
    no_waiting: None,
) -> None:
    """Such as one built for the platform the deployment defaulted to moments ago."""
    builder = _JobComing(checks=2, different=True)

    submitted = await ensure_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [1, 1, 2]
    assert submitted.job == "builder-harbor-env-0123456789ab-2"


async def test_ensure_build_moves_past_a_pending_revision_whose_job_is_another_requests() -> None:
    """Its job may have appeared only since the refusal, so the same revision is tried once more before moving on."""
    builder = _Builder(["pending"], conflicting=frozenset({1}), written=datetime.now(timezone.utc))

    submitted = await ensure_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [1, 1, 2]
    assert submitted.job == "builder-harbor-env-0123456789ab-2"


async def test_ensure_build_raises_builders_refusal_when_no_revision_appeared() -> None:
    builder = _Builder([], conflicting=frozenset({1}))

    with pytest.raises(ConflictError):
        await ensure_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [1]


def test_builder_name_depends_on_the_contexts_contents_and_dockerfile() -> None:
    base: dict[str, Any] = {"context_digest": "a" * 64, "dockerfile": "Dockerfile"}
    name = builder_name(**base)

    assert name == builder_name(**base)
    assert name.startswith("harbor-env-") and len(name) == len("harbor-env-") + 12
    for field, other in [("context_digest", "b" * 64), ("dockerfile", "D2")]:
        changed: dict[str, Any] = {**base, field: other}
        assert builder_name(**changed) != name


@pytest.mark.parametrize(
    ("existing", "submitted", "revision"),
    [
        ([], [1], 1),
        (["pending"], [], 1),
        (["ready"], [], 1),
        (["failed"], [2], 2),
        (["failed", "ready"], [], 2),
        (["ready", "failed"], [3], 3),
    ],
    ids=["none", "pending", "ready", "failed", "failed-then-ready", "newest-failed"],
)
async def test_adopt_or_build_uses_a_usable_build_and_submits_only_without_one(
    existing: list[Literal["pending", "ready", "failed"]], submitted: list[int], revision: int
) -> None:
    builder = _Builder(existing)

    image = await adopt_or_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == submitted
    assert image.name == f"harbor-env-0123456789ab-{revision}"


async def test_adopt_or_build_resubmits_a_pending_build_whose_job_ended() -> None:
    builder = _Builder(["pending"], job="error")

    await adopt_or_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [2]


async def test_adopt_or_build_uses_the_build_of_a_request_that_won_the_race() -> None:
    """Another task submitted the same content first: Builder refuses ours, and theirs is read and used."""
    builder = _Builder([], conflicting=frozenset({1}))

    async def race(name: str) -> ContainerImage | None:
        # The winner's revision appears once our submit has lost to it.
        revision = int(name.rsplit("-", 1)[1])
        return _container_image(name, "pending") if revision == 1 and builder.submitted else None

    builder.get_image = race  # ty: ignore[invalid-assignment]
    image = await adopt_or_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [1]
    assert image.name == "harbor-env-0123456789ab-1"


async def test_adopt_or_build_reports_a_refusal_that_wrote_no_build() -> None:
    """Builder answers 409 for a deployment it can't build on too; with no winner's build to read, that is not a race."""
    builder = _Builder([], conflicting=frozenset({1}))

    with pytest.raises(RuntimeError, match="a revision names one request"):
        await adopt_or_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [1]


def test_archive_source_splits_a_fileset_reference() -> None:
    assert archive_source("default/harbor-tasks#sort/abc/task_archive", "sort/tests") == _SOURCE


def _http_builder(handler) -> HttpImageBuilder:
    client = AsyncNemoClient(
        base_url="http://platform.test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    return HttpImageBuilder(client, workspace="default")


async def test_http_builder_submits_one_unnamed_spec_per_image() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201, json=_submitted("harbor-env-0123456789ab", 2).model_dump(mode="json"))

    submitted = await _http_builder(handler).submit(
        name="harbor-env-0123456789ab", revision=2, source=_SOURCE, dockerfile="Dockerfile", platform=None
    )

    assert requests[0].method == "POST"
    assert requests[0].url.path == "/apis/builder/v2/workspaces/default/builds"
    assert json.loads(requests[0].content) == {
        "name": "harbor-env-0123456789ab",
        "revision": 2,
        "build_specs": [
            {
                "source": {
                    "fileset": "default/harbor-tasks",
                    "archive": "sort/abc/task_archive",
                    "context_path": "sort/tests",
                },
                "dockerfile": "Dockerfile",
            }
        ],
    }
    assert submitted.job == "builder-harbor-env-0123456789ab-2"
    assert [(image.name, image.status) for image in submitted.images] == [("harbor-env-0123456789ab-2", "pending")]


async def test_http_builder_reads_an_image_and_reports_a_missing_one_as_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/harbor-env-0123456789ab-1"):
            return httpx.Response(
                200, json=_container_image("harbor-env-0123456789ab-1", "ready").model_dump(mode="json")
            )
        return httpx.Response(404, json={"detail": "not found"})

    builder = _http_builder(handler)

    image = await builder.get_image("harbor-env-0123456789ab-1")
    assert image is not None
    assert (image.status, image.image_ref) == (
        "ready",
        f"registry.test/default/harbor-env-0123456789ab-1@sha256:{'c' * 64}",
    )
    assert await builder.get_image("harbor-env-0123456789ab-2") is None


async def test_http_builder_raises_when_builder_refuses_a_read() -> None:
    builder = _http_builder(lambda request: httpx.Response(403, json={"detail": "not yours"}))

    with pytest.raises(PermissionDeniedError):
        await builder.get_image("harbor-env-0123456789ab-1")


async def test_http_builder_submits_a_copy_without_a_dockerfile_for_the_platform_given() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201, json=_submitted("harbor-img-0123456789ab", 1).model_dump(mode="json"))

    await _http_builder(handler).submit(
        name="harbor-img-0123456789ab",
        revision=1,
        source=ImageSource(image="ubuntu:24.04"),
        dockerfile=None,
        platform="linux/arm64",
    )

    spec = json.loads(requests[0].content)["build_specs"][0]
    assert spec["source"] == {"image": "ubuntu:24.04"}
    assert spec["platform"] == "linux/arm64"
    assert "dockerfile" not in spec


async def test_http_builder_reads_a_builder_jobs_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/apis/jobs/v2/workspaces/default/jobs/builder-harbor-env-0123456789ab-1/status":
            return httpx.Response(
                200,
                json={
                    "id": "job-1",
                    "name": "builder-harbor-env-0123456789ab-1",
                    "status": "error",
                    "status_details": {},
                    "error_details": None,
                    "steps": [],
                    "created_at": "2026-10-15T00:00:00Z",
                    "updated_at": "2026-10-15T00:00:00Z",
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    builder = _http_builder(handler)

    assert await builder.job_status("builder-harbor-env-0123456789ab-1") == "error"
    assert await builder.job_status("builder-gone-1") is None


def test_copy_builder_name_depends_on_the_image() -> None:
    name = copy_builder_name("docker.io/library/ubuntu:24.04")

    assert name.startswith("harbor-img-") and len(name) == len("harbor-img-") + 12
    assert copy_builder_name("docker.io/library/ubuntu:22.04") != name


@pytest.mark.parametrize(("job", "submitted"), [("active", 1), ("completed", 2), ("error", 2), (None, 2)])
async def test_a_pending_revision_whose_job_ended_or_never_ran_is_replaced(job: str | None, submitted: int) -> None:
    """Builder leaves a dead build pending; rejoining it would fail every later request for that image."""
    builder = _Builder(["pending"], job=job)

    await ensure_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == [submitted]


def test_labels_are_part_of_a_build_sets_name_only_when_set() -> None:
    """Builder refuses one revision for two requests, so a labelled build needs its own name; an unlabelled one keeps
    the name it had before labels existed."""
    built: dict[str, Any] = {"context_digest": "a" * 64, "dockerfile": "Dockerfile"}

    assert builder_name(**built, labels={}) == builder_name(**built)
    assert builder_name(**built, labels={"role": "helper"}) != builder_name(**built)
    assert copy_builder_name("docker.io/library/redis:7", labels={"role": "helper"}) != copy_builder_name(
        "docker.io/library/redis:7"
    )


def test_a_platform_is_its_own_builder_build_set() -> None:
    """Builder refuses one revision of a set for two requests, so each platform needs its own name."""
    built: dict[str, Any] = {"context_digest": "a" * 64, "dockerfile": "Dockerfile"}

    assert builder_name(**built, platform="linux/arm64") != builder_name(**built)
    assert builder_name(**built, platform="linux/arm64") != builder_name(**built, platform="linux/amd64")
    assert copy_builder_name("docker.io/library/ubuntu:24.04", "linux/arm64") != copy_builder_name(
        "docker.io/library/ubuntu:24.04"
    )


class _RacingBuilder:
    """Builder's submit as it runs: the row is created atomically, then the job, with a pause in between.

    A request for an existing ``(name, revision)`` with another source is refused (409), as Builder refuses another
    request's revision; the same request rejoins it. A job exists once its submit has created it.
    """

    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, ContainerImage]] = {}
        self.jobs: set[str] = set()
        self.builds: list[str] = []

    async def get_image(self, name: str) -> ContainerImage | None:
        row = self.rows.get(name)
        return row[1] if row is not None else None

    async def job_status(self, job: str) -> str | None:
        return "active" if job in self.jobs else None

    async def submit(
        self,
        *,
        name: str,
        revision: int,
        source: FileSetSource | ImageSource,
        dockerfile: str | None,
        platform: str | None,
        mounts: Sequence[BuildMount] = (),
        labels: Mapping[str, str] | None = None,
    ) -> SubmitBuildResponse:
        image_name, request = f"{name}-{revision}", source.model_dump_json()
        if image_name in self.rows:
            if self.rows[image_name][0] != request:
                raise ConflictError(httpx.Response(409, json={"detail": "belongs to a different request"}))
        else:
            row = _container_image(image_name, "pending")
            row._created_at = datetime.now(timezone.utc)
            self.rows[image_name] = (request, row)
            self.builds.append(image_name)
            await asyncio.sleep(0.01)  # the job is created after the row: concurrent readers see no job yet
        self.jobs.add(f"builder-{image_name}")
        return SubmitBuildResponse(job=f"builder-{image_name}", images=[self.rows[image_name][1]])

    async def image_platforms(self, image: str) -> list[str]:
        return []


async def test_a_hundred_tasks_sharing_one_context_submitted_at_once_make_one_build() -> None:
    """Every task's archive is a different source, so all but one submit are refused; each uses the one build."""
    builder = _RacingBuilder()
    sources = [
        FileSetSource(fileset="default/harbor-tasks", archive=f"task-{i}/abc/task_archive", context_path="env")
        for i in range(100)
    ]

    images = await asyncio.gather(
        *(adopt_or_build(builder, name="harbor-env-0123456789ab", source=s, dockerfile="Dockerfile") for s in sources)
    )

    assert builder.builds == ["harbor-env-0123456789ab-1"]
    assert {image.name for image in images} == {"harbor-env-0123456789ab-1"}


@pytest.mark.parametrize(("age", "submitted"), [(timedelta(seconds=5), []), (timedelta(minutes=10), [2])])
async def test_a_pending_build_without_a_job_yet_is_used_until_its_job_is_overdue(
    age: timedelta, submitted: list[int]
) -> None:
    """Builder creates the job after the row: a young row without one is another submit in flight, not abandoned."""
    builder = _Builder(["pending"], job=None)
    created = datetime.now(timezone.utc) - age

    async def row(name: str) -> ContainerImage | None:
        if name.endswith("-1"):
            image = _container_image(name, "pending")
            image._created_at = created
            return image
        return None

    builder.get_image = row  # ty: ignore[invalid-assignment]
    await adopt_or_build(builder, name="harbor-env-0123456789ab", source=_SOURCE, dockerfile="Dockerfile")

    assert builder.submitted == submitted
