# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Submitting and following NeMo Builder builds for task images."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol

from filesets import parse_fileset_ref
from nemo_builder_plugin.client import AsyncBuilderClient
from nemo_builder_plugin.entities import ContainerImage
from nemo_builder_plugin.identity import ImageIdentityError, normalize_reference
from nemo_builder_plugin.schema import BuildMount, BuildSet, BuildSpec, FileSetSource, ImageSource, SubmitBuildResponse
from nemo_builder_plugin.upstream import UpstreamError, UpstreamRegistry
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import ConflictError, NotFoundError
from nemo_helix_plugin.jobs.client import AsyncJobsClient

logger = logging.getLogger(__name__)

_BUILDER_NAME_PREFIX = "harbor-env-"
_COPY_NAME_PREFIX = "harbor-img-"
#: Builder job statuses after which the job writes nothing more to its images.
ENDED_JOB_STATUSES = frozenset({"completed", "error", "cancelled"})
#: How long a pending image may have no job before it counts as abandoned. Builder writes an image's row first and
#: creates its job after, so a request that reads the row in between (any of many tasks sharing one build) sees no
#: job yet. Longer than any submit takes; short enough that a submit that died between the two is retried soon.
JOB_GRACE = timedelta(minutes=2)


class ImageBuilder(Protocol):
    """The Builder operations a task image build needs."""

    async def get_image(self, name: str) -> ContainerImage | None:
        """The Builder image record ``name``, or None when there is none."""
        ...

    async def submit(
        self,
        *,
        name: str,
        revision: int,
        source: FileSetSource | ImageSource,
        dockerfile: str | None,
        platform: str | None,
        mounts: Sequence[BuildMount] = (),
        role: Literal["helper"] | None = None,
    ) -> SubmitBuildResponse:
        """Submit (or rejoin) one build, or copy, of one image; for the deployment's platform when ``platform`` is None."""
        ...

    async def image_platforms(self, image: str) -> list[str]:
        """The platforms a published image has, or none when they can't be read."""
        ...

    async def job_status(self, job: str) -> str | None:
        """The status of Builder's job ``job``, or None when there is none."""
        ...


async def published_platform(builder: ImageBuilder, image: str) -> str | None:
    """The Linux platform ``image`` is published for when it is published for just one, else None."""
    published = [p for p in await builder.image_platforms(image) if p.startswith("linux/")]
    return published[0] if len(published) == 1 else None


def builder_name(*, context_digest: str, dockerfile: str, platform: str | None = None) -> str:
    """Builder build-set name for an image built from a context holding ``context_digest``'s files, for one platform.

    Keyed by content, not by which task archive holds it: tasks whose build contexts hold the same files share
    one build (see :func:`adopt_or_build`). A build for the deployment's default platform leaves ``platform``
    out of the key. The role an image is built as is no part of it either: a name's revisions may hold builds of
    either role, told apart by the labels Builder records on each.
    """
    key = {"v": 3, "context": context_digest, "dockerfile": dockerfile}
    return f"{_BUILDER_NAME_PREFIX}{_key_hash(key, platform)}"


def copy_builder_name(image: str, platform: str | None = None) -> str:
    """Builder build-set name for a copy of ``image``, by its fully qualified reference, for one platform."""
    return f"{_COPY_NAME_PREFIX}{_key_hash({'v': 1, 'image': image}, platform)}"


def _key_hash(key: dict[str, object], platform: str | None) -> str:
    if platform is not None:
        key = {**key, "platform": platform}
    return hashlib.sha256(json.dumps(key, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:12]


def archive_source(fileset_ref: str, context_path: str) -> FileSetSource:
    """Builder source for ``context_path`` inside the archive at ``workspace/fileset#path``."""
    workspace, fileset, path = parse_fileset_ref(fileset_ref, workspace_fallback=None)
    return FileSetSource(fileset=f"{workspace}/{fileset}", archive=path, context_path=context_path)


async def ensure_build(
    builder: ImageBuilder,
    *,
    name: str,
    source: FileSetSource | ImageSource,
    dockerfile: str | None,
    platform: str | None = None,
    role: Literal["helper"] | None = None,
) -> SubmitBuildResponse:
    """Submit the newest revision of ``name`` built as ``role`` again, or the next one when that one failed.

    A pending revision whose job has ended, or has none, counts as failed: Builder leaves it pending for good.
    So does one Builder refuses as another request's: the same name can mean another platform once the
    deployment's default changes. A revision built as the other role is another request too, so it is passed over.
    """
    builds = await _revisions(builder, name)
    newest = _newest_built_as(builds, helper=role == "helper")
    if newest is not None and not await _abandoned(builder, builds[newest]):
        try:
            return await builder.submit(
                name=name, revision=newest, source=source, dockerfile=dockerfile, platform=platform, role=role
            )
        except ConflictError:
            logger.info("Builder holds %s-%d for another request; submitting the next revision", name, newest)
    return await builder.submit(
        name=name, revision=len(builds) + 1, source=source, dockerfile=dockerfile, platform=platform, role=role
    )


#: Submits that may each lose a race for the next revision before :func:`adopt_or_build` gives up.
_ADOPT_ATTEMPTS = 3


async def adopt_or_build(
    builder: ImageBuilder,
    *,
    name: str,
    source: FileSetSource | ImageSource,
    dockerfile: str | None,
    mounts: Sequence[BuildMount] = (),
    platform: str | None = None,
    built_after: datetime | None = None,
    role: Literal["helper"] | None = None,
) -> ContainerImage:
    """The newest usable build of ``name``, submitting one only when there is none.

    ``name`` is keyed by content (:func:`builder_name`), so another task, run or user may already have built it:
    a ready build, or a pending one whose job still runs, is used as it is. A failed or abandoned one, or one made
    before ``built_after``, gets the next revision. Builder refuses a revision another request holds, so a submit
    that loses that race reads the winner's build instead.

    A main image never uses a build made as a helper: a remote build service checks only a main image, so it may
    refuse to run a helper build as one. With only such a build there, the main image gets the next revision. A
    helper uses a build of either role.
    """
    for _ in range(_ADOPT_ATTEMPTS):
        usable, revision = await _usable(builder, name, built_after, role)
        if usable is not None:
            return usable
        try:
            submitted = await builder.submit(
                name=name,
                revision=revision,
                source=source,
                dockerfile=dockerfile,
                platform=platform,
                mounts=mounts,
                role=role,
            )
        except ConflictError as exc:
            # Builder also answers 409 when it refuses the request before writing anything (no registry, unusable
            # execution profiles, missing secrets). A lost race leaves the winner's revision behind; a refusal doesn't.
            if await builder.get_image(f"{name}-{revision}") is None:
                raise RuntimeError(f"Builder refused build {name}-{revision}: {exc.detail}") from exc
            logger.info("Another request submitted %s-%d first; reading the builds again", name, revision)
            continue
        return submitted.images[0]
    raise RuntimeError(f"Builder build {name} kept being submitted by other requests; try again")


async def usable_build(
    builder: ImageBuilder, name: str, *, built_after: datetime | None = None
) -> ContainerImage | None:
    """The newest build of ``name`` made as a main image that is ready, or still building; None when there is none.

    What :func:`adopt_or_build` would use for a main image without submitting, so a caller can skip preparing a
    source it won't need.
    """
    usable, _ = await _usable(builder, name, built_after, None)
    return usable


async def _usable(
    builder: ImageBuilder, name: str, built_after: datetime | None, role: Literal["helper"] | None
) -> tuple[ContainerImage | None, int]:
    """The build of ``name`` an image of ``role`` uses, when there is one, and the next revision number.

    The newest revision built as a role speaks for that role, as the newest revision does for a name built as one
    role only. A helper goes by its own role's first: a main build still pending may yet fail a check that a helper
    build skips. Without a usable one, a helper uses a main build, ready or still pending, so a service that
    shares its task's main context shares that build; if a pending one then fails, the helper's image fails with
    it and its next attempt builds its own.
    """
    builds = await _revisions(builder, name)
    for helper in (True, False) if role == "helper" else (False,):
        newest = _newest_built_as(builds, helper=helper)
        if newest is not None and not await _unusable(builder, builds[newest], built_after):
            return builds[newest], len(builds) + 1
    return None, len(builds) + 1


async def _revisions(builder: ImageBuilder, name: str) -> dict[int, ContainerImage]:
    """Every revision of ``name`` by its number, oldest first."""
    builds: dict[int, ContainerImage] = {}
    while (image := await builder.get_image(f"{name}-{len(builds) + 1}")) is not None:
        builds[len(builds) + 1] = image
    return builds


def _newest_built_as(builds: dict[int, ContainerImage], *, helper: bool) -> int | None:
    """The newest revision built as a helper, or as a main image; None when there is none."""
    return next((revision for revision in reversed(builds) if _built_as_helper(builds[revision]) is helper), None)


def _built_as_helper(image: ContainerImage) -> bool:
    """Whether Builder recorded ``role: helper`` on the image; one it recorded no labels on was built as main."""
    return image.labels.get("role") == "helper"


async def _unusable(builder: ImageBuilder, image: ContainerImage, built_after: datetime | None) -> bool:
    if built_after is not None and (image.created_at is None or _utc(image.created_at) < built_after):
        return True
    return await _abandoned(builder, image)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


async def _abandoned(builder: ImageBuilder, image: ContainerImage) -> bool:
    if image.status != "pending":
        return image.status == "failed"
    return await job_gone(builder, image)


async def job_gone(builder: ImageBuilder, image: ContainerImage, *, now: datetime | None = None) -> bool:
    """Whether a pending image's job has ended, or never appeared within :data:`JOB_GRACE` of its row."""
    status = await builder.job_status(image.provenance.job.rpartition("/")[2])
    if status is not None:
        return status in ENDED_JOB_STATUSES
    created = image.created_at
    if created is None:
        return True
    return (now or datetime.now(timezone.utc)) - _utc(created) > JOB_GRACE


class HttpImageBuilder:
    """:class:`ImageBuilder` over Builder's and Jobs' APIs, acting as ``client``'s caller."""

    def __init__(self, client: AsyncNemoClient, *, workspace: str) -> None:
        self._builder = AsyncBuilderClient.from_client(client)
        self._jobs = AsyncJobsClient.from_client(client)
        self._workspace = workspace

    async def get_image(self, name: str) -> ContainerImage | None:
        try:
            response = await self._builder.get_container_image(workspace=self._workspace, name=name)
        except NotFoundError:
            return None
        return response.data()

    async def submit(
        self,
        *,
        name: str,
        revision: int,
        source: FileSetSource | ImageSource,
        dockerfile: str | None,
        platform: str | None,
        mounts: Sequence[BuildMount] = (),
        role: Literal["helper"] | None = None,
    ) -> SubmitBuildResponse:
        # Only what is set: the client serializes with `exclude_unset`, and a copy takes no dockerfile or mounts.
        options: dict[str, object] = {}
        if dockerfile is not None:
            options["dockerfile"] = dockerfile
        if platform is not None:
            options["platform"] = platform
        if mounts:
            options["mounts"] = list(mounts)
        if role is not None:
            options["labels"] = {"role": role}
        spec = BuildSpec.model_validate({"source": source, **options})
        build_set = BuildSet(name=name, revision=revision, build_specs=[spec])
        return (await self._builder.submit_build(workspace=self._workspace, body=build_set)).data()

    async def image_platforms(self, image: str) -> list[str]:
        registry = UpstreamRegistry()
        try:
            return await asyncio.to_thread(registry.platforms, normalize_reference(image))
        except (UpstreamError, ImageIdentityError) as exc:
            logger.warning("Can't read the platforms of %s: %s", image, exc)
            return []
        finally:
            registry.close()

    async def job_status(self, job: str) -> str | None:
        try:
            response = await self._jobs.get_job_status(workspace=self._workspace, name=job)
        except NotFoundError:
            return None
        return response.data().status.value
