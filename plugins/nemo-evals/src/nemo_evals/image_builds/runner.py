# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Carry one image build of a task revision from ``pending`` to ``ready`` or ``failed``."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

from nemo_builder_plugin.entities import ContainerImage
from nemo_builder_plugin.identity import Platform, normalize_reference
from nemo_builder_plugin.schema import ImageSource
from nemo_evals.api.task_definitions.harbor import HarborArchiveSource, HarborTaskDefinition
from nemo_evals.entities import TaskRevisionEntity
from nemo_evals.harbor.archive import MAX_ARCHIVE_BYTES, extract_task, run_blocking_archive_operation
from nemo_evals.harbor.archive_io import download_verified_async
from nemo_evals.harbor.compose.models import ComposeError
from nemo_evals.harbor.compose.parser import parse_compose
from nemo_evals.image_builds.builder import (
    ImageBuilder,
    adopt_or_build,
    archive_source,
    builder_name,
    copy_builder_name,
    ensure_build,
    job_gone,
    published_platform,
)
from nemo_evals.image_builds.models import (
    TERMINAL_BUILD_STATUSES,
    TERMINAL_IMAGE_STATUSES,
    BuildImage,
    TaskImageBuildEntity,
)
from nemo_evals.image_builds.planning import (
    ImagePlanError,
    TaskArchive,
    builder_labels,
    plan_images,
    task_artifacts,
)
from nemo_evals.job_records import JobRecords, RecordConflictError
from nemo_helix_plugin.client.errors import ConflictError, InternalServerError, NemoClientError, NemoTransportError
from nemo_helix_plugin.files.client import AsyncFilesClient
from pydantic import BaseModel, ConfigDict

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_SECONDS = 15.0
DEFAULT_TIMEOUT_SECONDS = 4 * 60 * 60
JOB_BINDING_TIMEOUT_SECONDS = 60
#: The 409 detail code a read gets while the build is not yet bound to the Job that reads it.
BINDING_PENDING_CODE = "task_image_build_binding_pending"


class TaskImageBuildSpec(BaseModel):
    """Which build of which task revision a task-builder Job runs."""

    model_config = ConfigDict(extra="forbid")

    workspace: str
    task: str
    revision_digest: str
    attempt: int


#: A build's record, and the revision it builds.
BuildRecords = JobRecords[TaskImageBuildEntity, TaskRevisionEntity]


async def run_task_image_build(
    records: BuildRecords,
    *,
    files: AsyncFilesClient,
    builder: ImageBuilder,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    job_uid: str | None = None,
) -> TaskImageBuildEntity:
    """Plan, submit and follow every image of one build, recording progress on its record.

    With ``job_uid``, the Job's own ID, the build must be bound to this Job: the worker waits while the binding is
    pending and refuses a build bound to another Job. Returns the record as last stored. When a write is refused
    because the record changed since, the build stops without writing again.
    """
    deadline = clock() + JOB_BINDING_TIMEOUT_SECONDS
    while True:
        try:
            build, revision = await records.load()
        except ConflictError as exc:
            if job_uid is None or not _binding_pending(exc):
                raise
        else:
            if job_uid is None or build.job_id is not None:
                break
        if clock() >= deadline:
            raise TimeoutError("Task image build has no trusted Job binding")
        await sleep(1)
    if job_uid is not None and build.job_id != job_uid:
        raise PermissionError("Job does not own this task image build")
    if build.status in TERMINAL_BUILD_STATUSES:
        return build
    try:
        return await _build(
            build,
            revision,
            records=records,
            files=files,
            builder=builder,
            poll_interval=poll_interval,
            timeout=timeout,
            sleep=sleep,
            clock=clock,
        )
    except RecordConflictError as exc:
        logger.info("Image build %s of %s changed since this Job read it; stopping: %s", build.name, build.task, exc)
        return records.acknowledged
    except Exception as exc:
        logger.exception("Image build %s of %s raised", build.name, build.task)
        try:
            # A write whose response was lost may have committed: settle it first, so the failure is written at the
            # version stored and an ending it already recorded is kept.
            await records.resend_unconfirmed()
            if records.acknowledged.status in TERMINAL_BUILD_STATUSES:
                return records.acknowledged
            # At the version last stored: refused if anyone has written or ended the record since.
            return await _fail(records, records.acknowledged.model_copy(deep=True), f"task-builder error: {exc}")
        except RecordConflictError:
            return records.acknowledged


def _binding_pending(exc: ConflictError) -> bool:
    """Whether a 409 says only that Evals has not bound the build to its Job yet."""
    detail = exc.body.get("detail") if isinstance(exc.body, dict) else None
    return isinstance(detail, dict) and detail.get("code") == BINDING_PENDING_CODE


async def _build(
    build: TaskImageBuildEntity,
    revision: TaskRevisionEntity,
    *,
    records: BuildRecords,
    files: AsyncFilesClient,
    builder: ImageBuilder,
    poll_interval: float,
    timeout: float,
    sleep: Callable[[float], Awaitable[None]],
    clock: Callable[[], float],
) -> TaskImageBuildEntity:
    if not isinstance(revision.spec, HarborTaskDefinition):
        return await _fail(records, build, f"task {build.task} is not a Harbor task")
    definition = revision.spec

    try:
        images = await _plan(files, definition, build)
    except ImagePlanError as exc:
        return await _fail(records, build, str(exc))

    build.status = "running"
    build.images = images
    for image in images:
        await _submit(builder, image, definition, rebuild=build.rebuild)
    build = await records.save(build)

    started = clock()
    while not _settled(build.images):
        if clock() - started > timeout:
            for image in build.images:
                if image.status not in TERMINAL_IMAGE_STATUSES:
                    image.status = "failed"
                    image.error = f"no result from Builder within {int(timeout)} seconds"
            break
        await sleep(poll_interval)
        if await refresh_images(builder, build.images):
            build = await records.save(build)

    failed = [image for image in build.images if image.status == "failed"]
    build.status = "failed" if failed else "ready"
    build.error = f"{failed[0].type}: {failed[0].error}" if failed else None
    logger.info("Image build %s of %s finished %s", build.name, build.task, build.status)
    return await records.save(build)


def _choose_platforms(images: list[BuildImage], requested: str | None) -> None:
    """Give each image the request's platform, or keep the one its task pins; the two must agree."""
    if requested is None:
        return
    requested = str(Platform.parse(requested))
    for image in images:
        if image.platform is not None and image.platform != requested:
            raise ImagePlanError(
                "platform_conflict",
                f"{image.type} is pinned to {image.platform} by the task, and the request asks for {requested}",
            )
        image.platform = requested


def _settled(images: list[BuildImage]) -> bool:
    return all(image.status in TERMINAL_IMAGE_STATUSES for image in images) or any(
        image.status == "failed" for image in images
    )


async def read_task_archive(files: AsyncFilesClient, source: HarborArchiveSource) -> TaskArchive:
    """Download a task archive, check its digest, and list its files, with its compose file parsed.

    The download is gone once this returns, so the archive keeps no path to it: ``text`` reads nothing.

    Raises:
        ImagePlanError: The archive is unsafe, or its compose file can't run as sandbox services.
    """
    async with downloaded_archive(files, source) as path:
        return replace(await read_archive(path), path=None)


async def _plan(
    files: AsyncFilesClient, definition: HarborTaskDefinition, build: TaskImageBuildEntity
) -> list[BuildImage]:
    """The task's images, planned while its downloaded archive still exists: planning reads Dockerfiles from it."""

    def plan(archive: TaskArchive) -> list[BuildImage]:
        images = plan_images(definition.config, archive, allowed_registries=build.allowed_registries)
        _choose_platforms(images, build.platform)
        return images

    async with downloaded_archive(files, definition.source) as path:
        return await asyncio.to_thread(plan, await read_archive(path))


async def read_archive(path: Path) -> TaskArchive:
    """List a downloaded archive's files; a task with a compose file is also extracted next to it and parsed.

    The compose file is parsed once, here, so everything downstream reads it as the parser does.
    """
    archive = await asyncio.to_thread(TaskArchive.read, path)
    if archive.compose is None:
        return archive
    contents = path.parent / "contents"
    contents.mkdir(mode=0o700)
    try:
        root, _ = await run_blocking_archive_operation(extract_task, path, contents)
        # Planning needs main's build, not its ENTRYPOINT, so a missing Dockerfile is the planner's to report.
        compose_task = await asyncio.to_thread(parse_compose, root, read_entrypoint=False)
    except ComposeError as exc:
        raise ImagePlanError("invalid_compose_file", str(exc)) from exc
    except ValueError as exc:
        raise ImagePlanError("invalid_task_archive", str(exc)) from exc
    return replace(archive, compose_task=compose_task)


@asynccontextmanager
async def downloaded_archive(files: AsyncFilesClient, source: HarborArchiveSource) -> AsyncGenerator[Path]:
    """A task archive downloaded to a scratch file, its digest checked, for as long as the context lasts."""
    with tempfile.TemporaryDirectory(prefix="task-image-build-") as scratch:
        path = Path(scratch) / "task_archive"
        with path.open("wb") as output:
            await download_verified_async(
                files,
                source.fileset_ref,
                output,
                limit=MAX_ARCHIVE_BYTES,
                expected_digest=source.files_hash,
            )
        yield path


async def _submit(
    builder: ImageBuilder, image: BuildImage, definition: HarborTaskDefinition, *, rebuild: bool = False
) -> None:
    """Submit ``image``'s build or copy and record Builder's answer on it, or mark it failed if Builder refuses.

    Every image carries labels saying what it is in the task, which a remote build service may act on.
    """
    labels = builder_labels(image.type, task_artifacts(definition.config))
    try:
        if image.image is not None:
            builder_image = await _submit_copy(builder, image, labels)
        else:
            builder_image = await _submit_build(builder, image, definition, labels, rebuild=rebuild)
    except NemoClientError as exc:
        image.status = "failed"
        image.error = f"Builder refused the build: {exc}"
        return
    image.builder_image = builder_image.name
    image.build_job = builder_image.provenance.job.rpartition("/")[2]
    apply_builder_image(image, builder_image)


async def _submit_copy(builder: ImageBuilder, image: BuildImage, labels: dict[str, str]) -> ContainerImage:
    """Submit a copy of a published image, for the one platform it's published for when the task names none."""
    assert image.image is not None
    reference = str(normalize_reference(image.image))
    if image.platform is None:
        # An image published for one platform can only be copied for that one.
        image.platform = await published_platform(builder, reference)
    submitted = await ensure_build(
        builder,
        name=copy_builder_name(reference, image.platform, labels),
        source=ImageSource(image=reference),
        dockerfile=None,
        platform=image.platform,
        labels=labels,
    )
    return submitted.images[0]


async def _submit_build(
    builder: ImageBuilder,
    image: BuildImage,
    definition: HarborTaskDefinition,
    labels: dict[str, str],
    *,
    rebuild: bool,
) -> ContainerImage:
    """Use the build of a context with the same files when there is one, from any task; submit this task's otherwise.

    A rebuild submits this task's request whatever is there: a ready build of a request naming no platform may be for
    the default platform before it changed, and only Builder knows the default now.
    """
    assert image.context_path is not None and image.dockerfile is not None and image.context_digest is not None
    name = builder_name(
        context_digest=image.context_digest, dockerfile=image.dockerfile, platform=image.platform, labels=labels
    )
    source = archive_source(definition.source.fileset_ref, image.context_path)
    if rebuild:
        submitted = await ensure_build(
            builder, name=name, source=source, dockerfile=image.dockerfile, platform=image.platform, labels=labels
        )
        return submitted.images[0]
    return await adopt_or_build(
        builder, name=name, source=source, dockerfile=image.dockerfile, platform=image.platform, labels=labels
    )


async def refresh_images(builder: ImageBuilder, images: list[BuildImage]) -> bool:
    """Read each unfinished image's Builder record; True when any image changed."""
    changed = False
    for image in images:
        if image.status in TERMINAL_IMAGE_STATUSES or image.builder_image is None:
            continue
        try:
            current = await builder.get_image(image.builder_image)
            if current is not None and current.status == "pending" and image.build_job is not None:
                # A build another task submitted may not have its job yet: Builder creates it after the row.
                if await job_gone(builder, current):
                    # Builder never fails a row whose build failed: read it once more, after its job ended.
                    current = await builder.get_image(image.builder_image)
                    if current is not None and current.status == "pending":
                        status = await builder.job_status(image.build_job)
                        image.status = "failed"
                        image.error = f"Builder job {image.build_job} ended ({status or 'gone'}) without the image"
                        changed = True
                        continue
        except (NemoTransportError, InternalServerError) as exc:
            logger.warning("Builder unavailable reading %s; retrying: %s", image.builder_image, exc)
            continue
        except NemoClientError as exc:
            image.status = "failed"
            image.error = f"could not read the Builder image record: {exc}"
            changed = True
            continue
        if current is None:
            image.status = "failed"
            image.error = f"Builder image record {image.builder_image} no longer exists"
            changed = True
            continue
        before = image.status
        apply_builder_image(image, current)
        changed = changed or image.status != before
    return changed


def apply_builder_image(image: BuildImage, builder_image: ContainerImage) -> None:
    """Copy where ``builder_image``'s build stands onto ``image``: its reference and how it starts, once ready."""
    if builder_image.status == "ready":
        image.status = "ready"
        image.image_ref = builder_image.image_ref
        image.runtime_config = builder_image.runtime_config
    elif builder_image.status == "failed":
        image.status = "failed"
        image.error = builder_image.status_detail or "the Builder build failed"
    else:
        image.status = "building"


async def _fail(records: BuildRecords, build: TaskImageBuildEntity, error: str) -> TaskImageBuildEntity:
    build.status = "failed"
    build.error = error
    logger.info("Image build %s of %s failed: %s", build.name, build.task, error)
    return await records.save(build)
