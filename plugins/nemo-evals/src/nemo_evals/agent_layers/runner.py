# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The agent-layer Job's work: make the layer's build context, have Builder build it, and record the result.

The context is the task's environment context, or nothing for a prebuilt image. The generated Dockerfile, the agent
to install, and the agent installer for the layer's platform, from those the Job's first step put on job storage, are
the build's mounts, apart from the context. Each goes up as a tar archive in a fileset of its own. Builder's name for
the build is keyed by what the layer holds (the environment's files or image, the agent install, the installer and the
platform), so tasks with the same environment share one build.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import posixpath
import tarfile
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path, PurePosixPath
from platform import machine

from nemo_builder_plugin.identity import normalize_reference
from nemo_builder_plugin.schema import BuildMount, FileSetSource
from nemo_evals.agent_layers.dockerfile import (
    AGENT_DIR,
    AGENT_FILE,
    AGENT_MOUNT,
    INSTALLER_DIR,
    INSTALLER_MOUNT,
    LAYER_DOCKERFILE,
    layer_dockerfile,
)
from nemo_evals.agent_layers.models import AgentLayerEntity
from nemo_evals.api.task_definitions.harbor import HarborTaskDefinition
from nemo_evals.entities import TaskRevisionEntity
from nemo_evals.image_builds.builder import ImageBuilder, adopt_or_build, published_platform, usable_build
from nemo_evals.image_builds.models import TERMINAL_BUILD_STATUSES, TERMINAL_IMAGE_STATUSES, BuildImage
from nemo_evals.image_builds.planning import MAIN_SERVICE, ImagePlanError, TaskArchive, parse_task_config, plan_images
from nemo_evals.image_builds.runner import apply_builder_image, downloaded_archive, refresh_images
from nemo_evals.job_records import JobRecords, RecordConflictError
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest
from pydantic import BaseModel, ConfigDict

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_SECONDS = 10.0
DEFAULT_TIMEOUT_SECONDS = 60 * 60
CONTEXT_ARCHIVE = "context.tar.gz"
CONTEXT_ROOT = "context"
#: The installer and the agent to install, which the build mounts rather than holding them in its context.
MOUNTS_ARCHIVE = "mounts.tar.gz"
MOUNTS_ROOT = "mounts"
#: The generated Dockerfile, where the build reads it: in the agent's mount.
MOUNTED_DOCKERFILE = f"{AGENT_MOUNT}/{LAYER_DOCKERFILE}"
_BUILDER_NAME_PREFIX = "harbor-agent-"
_ARCHITECTURES = {"x86_64": "amd64", "aarch64": "arm64"}


class AgentLayerBuildSpec(BaseModel):
    """Which attempt at which agent layer an agent-layer Job runs."""

    model_config = ConfigDict(extra="forbid")

    workspace: str
    task: str
    revision_digest: str
    agent_key: str
    attempt: int


#: A layer's record, and the revision it builds on or why that revision can't be read.
LayerRecords = JobRecords[AgentLayerEntity, TaskRevisionEntity | str]


async def run_agent_layer_build(
    records: LayerRecords,
    *,
    files: AsyncFilesClient,
    builder: ImageBuilder,
    installers: Path,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> AgentLayerEntity:
    """Build one attempt's layer, recording progress on its record; ``installers`` holds an installer archive per
    platform, ``<os>-<arch>.tar.gz``.

    Returns the record as last stored. When a write is refused because the record changed since, the build stops
    without writing again.
    """
    layer, revision = await records.load()
    if layer.status in TERMINAL_BUILD_STATUSES:
        return layer
    try:
        return await _build(
            layer,
            revision,
            records=records,
            files=files,
            builder=builder,
            installers=installers,
            poll_interval=poll_interval,
            timeout=timeout,
            sleep=sleep,
            clock=clock,
        )
    except RecordConflictError as exc:
        logger.info("Agent layer %s of %s changed since this Job read it; stopping: %s", layer.name, layer.task, exc)
        return records.acknowledged
    except Exception as exc:
        logger.exception("Agent layer %s of %s raised", layer.name, layer.task)
        try:
            # A write whose response was lost may have committed: settle it first, so the failure is written at the
            # version stored and an ending it already recorded is kept.
            await records.resend_unconfirmed()
            if records.acknowledged.status in TERMINAL_BUILD_STATUSES:
                return records.acknowledged
            # At the version last stored: refused if anyone has written or ended the record since.
            return await _fail(records, records.acknowledged.model_copy(deep=True), f"agent-layer error: {exc}")
        except RecordConflictError:
            return records.acknowledged


async def _build(
    layer: AgentLayerEntity,
    revision: TaskRevisionEntity | str,
    *,
    records: LayerRecords,
    files: AsyncFilesClient,
    builder: ImageBuilder,
    installers: Path,
    poll_interval: float,
    timeout: float,
    sleep: Callable[[float], Awaitable[None]],
    clock: Callable[[], float],
) -> AgentLayerEntity:
    if isinstance(revision, str):
        return await _fail(records, layer, f"agent-layer error: {revision}")
    if not isinstance(revision.spec, HarborTaskDefinition):
        return await _fail(records, layer, f"task {layer.task} is not a Harbor task")
    try:
        image = await _submit(layer, revision.spec, files=files, builder=builder, installers=installers)
    except ImagePlanError as exc:
        return await _fail(records, layer, str(exc))
    layer.status = "running"
    layer.image = image
    layer = await records.save(layer)
    started = clock()
    while layer.image is not None and layer.image.status not in TERMINAL_IMAGE_STATUSES:
        if clock() - started > timeout:
            layer.image.status = "failed"
            layer.image.error = f"no result from Builder within {int(timeout)} seconds"
            break
        await sleep(poll_interval)
        if await refresh_images(builder, [layer.image]):
            layer = await records.save(layer)
    assert layer.image is not None
    layer.status = "ready" if layer.image.status == "ready" else "failed"
    layer.error = layer.image.error if layer.status == "failed" else None
    logger.info("Agent layer %s of %s finished %s", layer.name, layer.task, layer.status)
    return await records.save(layer)


async def _submit(
    layer: AgentLayerEntity,
    definition: HarborTaskDefinition,
    *,
    files: AsyncFilesClient,
    builder: ImageBuilder,
    installers: Path,
) -> BuildImage:
    """Use the build of the same layer another task made, or make the layer's context and have Builder build it.

    The build's name comes from the task's plan alone, so a task whose layer another task already built or is
    building uploads nothing: across a taskset, one task per environment does.
    """
    user = install_user(parse_task_config(definition.config).agent.user, layer.image_user)
    with tempfile.TemporaryDirectory(prefix="nemo-agent-layer-") as scratch:
        context = Path(scratch) / CONTEXT_ROOT
        async with downloaded_archive(files, definition.source) as path:
            # The listing alone: a compose task, which ``read_archive`` would extract and parse, gets no layer.
            archive = await asyncio.to_thread(TaskArchive.read, path)
            main = await asyncio.to_thread(_plan_main, definition, archive)
            base_image = _base_image(main.image, layer.environment_digest) if main.image is not None else None
            environment = main.context_digest if base_image is None else base_image
            # The platform the run's image build chose for the environment image, so the layer matches the image the
            # run prepared; asking the registry again could fail and fall back to the node's platform. The registry
            # only for a layer recorded without one, before the run carried it.
            platform = layer.platform or main.platform
            if platform is None and base_image is not None:
                platform = await published_platform(builder, base_image)
            name = layer_builder_name(
                environment=environment or "", agent_key=layer.agent_key, user=user, platform=platform
            )
            built = await usable_build(builder, name, built_after=layer.built_after)
            if built is None:
                environment_dockerfile = await asyncio.to_thread(_stage_environment, main, archive, context)
        if built is None:
            installer = installer_archive(installers, platform)
            mounted = Path(scratch) / MOUNTS_ROOT
            (mounted / AGENT_DIR).mkdir(parents=True)
            # In the agent's mount, not the context: a task's `COPY . .` would copy it into the image.
            (mounted / AGENT_DIR / LAYER_DOCKERFILE).write_text(
                layer_dockerfile(
                    environment_dockerfile=environment_dockerfile, base_image=base_image, image_user=layer.image_user
                ),
                encoding="utf-8",
            )
            agent = {**layer.agent.model_dump(mode="json"), "user": user}
            (mounted / AGENT_DIR / AGENT_FILE).write_text(json.dumps(agent), encoding="utf-8")
            await asyncio.to_thread(_unpack, installer, mounted / INSTALLER_DIR)
            source, mounts = await _upload_context(files, layer.workspace, name, Path(scratch))
            built = await adopt_or_build(
                builder,
                name=name,
                source=source,
                dockerfile=MOUNTED_DOCKERFILE,
                mounts=mounts,
                platform=platform,
                built_after=layer.built_after,
            )
    image = BuildImage(
        type=MAIN_SERVICE,
        source="dockerfile",
        context_path=CONTEXT_ROOT,
        dockerfile=MOUNTED_DOCKERFILE,
        context_digest=main.context_digest,
        platform=platform,
        builder_image=built.name,
        build_job=built.provenance.job.rpartition("/")[2],
    )
    apply_builder_image(image, built)
    return image


def _base_image(image: str, digest: str | None) -> str:
    """The prebuilt ``image`` a layer starts from: at ``digest``, the one the run's images copied, when known.

    Builder's copy of a prebuilt image keeps its manifest, so the copy's digest names the same image upstream.
    """
    reference = normalize_reference(image)
    return str(replace(reference, tag=None, digest=digest) if digest is not None else reference)


def installer_archive(installers: Path, platform: str | None) -> Path:
    """The installer in ``installers`` for a layer built for ``platform``, or for None, the deployment's default, which
    is the nodes' own platform.

    Raises:
        ImagePlanError: There is no installer for that platform.
    """
    if platform is None:
        architecture = machine().lower()
        platform = f"linux/{_ARCHITECTURES.get(architecture, architecture)}"
    path = installers / f"{platform.replace('/', '-')}.tar.gz"
    if not path.is_file():
        raise ImagePlanError(
            "installer_unavailable", f"the agent installer isn't built for {platform}, the environment image's platform"
        )
    return path


def install_user(agent_user: str | int | None, image_user: str | None) -> str | int | None:
    """Who a trial runs the agent as, so who installs it: the task's ``agent.user``, or else the image's ``USER``.

    None is root. A ``USER`` of ``name:group`` or ``uid:gid`` is its user part; a uid is an int.

    Raises:
        ImagePlanError: The task names no agent user and the image's ``USER`` wasn't recorded.
    """
    if agent_user is not None:
        return agent_user
    if image_user is None:
        raise ImagePlanError("image_user_unknown", "the task names no agent user, and its image's USER wasn't recorded")
    name = image_user.partition(":")[0]
    if not name:
        return None
    return int(name) if name.isdigit() else name


def layer_builder_name(*, environment: str, agent_key: str, user: str | int | None, platform: str | None) -> str:
    """Builder build-set name for a layer: keyed by the environment it builds on, the agent install, the task's agent
    user (installs write into that user's home) and the platform."""
    # v3: the installer, agent and generated Dockerfile are mounted, not in the context, where a task's `COPY . .`
    # copied them.
    document = {"v": 3, "environment": environment, "agent": agent_key, "user": user, "platform": platform}
    key = json.dumps(document, sort_keys=True)
    return f"{_BUILDER_NAME_PREFIX}{hashlib.sha256(key.encode()).hexdigest()[:12]}"


def _plan_main(definition: HarborTaskDefinition, archive: TaskArchive) -> BuildImage:
    """The task's main image as its image build plans it; a compose task gets no layer."""
    if archive.compose is not None:
        raise ImagePlanError("compose_unsupported", "a task with a compose file isn't given an agent layer")
    images = plan_images(definition.config, archive, allowed_registries=[])
    return next(image for image in images if image.type == MAIN_SERVICE)


def _stage_environment(main: BuildImage, archive: TaskArchive, context: Path) -> str | None:
    """Copy the main image's build context into ``context``; returns its Dockerfile, or None for a prebuilt image."""
    context.mkdir(parents=True)
    if main.source == "prebuilt":
        return None
    assert main.context_path is not None and main.dockerfile is not None and archive.path is not None
    prefix = f"{main.context_path}/"
    with tarfile.open(archive.path, "r:*") as tar:
        for member in tar.getmembers():
            if not member.name.startswith(prefix) or not (member.isfile() or member.isdir() or member.issym()):
                continue
            member.name = member.name.removeprefix(prefix)
            tar.extract(member, context, filter="data")
    return (context / main.dockerfile).read_text(encoding="utf-8")


def _unpack(installer: Path, target: Path) -> None:
    """The installer archive holds ``nhx-agent-installer/``; unpack its contents into ``target``.

    Builder refuses a context with a link to an absolute path, and the installer's venv links its interpreter by
    one under :data:`INSTALLER_MOUNT`. Such links become relative, which resolve the same once the build mounts the
    installer there. A link anywhere else is refused.
    """
    with tarfile.open(installer, "r:*") as tar:
        for member in tar.getmembers():
            top, _, rest = member.name.partition("/")
            if top != INSTALLER_DIR or not rest:
                continue
            member.name = rest
            if member.issym() and member.linkname.startswith("/"):
                member.linkname = relative_link(rest, member.linkname)
            tar.extract(member, target, filter="data")


def relative_link(member: str, link: str) -> str:
    """``link``, an absolute path under the installer's mount, relative to ``member``'s directory in the installer."""
    mount = PurePosixPath(INSTALLER_MOUNT)
    target = PurePosixPath(link)
    if not target.is_relative_to(mount):
        raise ValueError(f"the agent installer's {member} links outside {INSTALLER_MOUNT}: {link}")
    return posixpath.relpath(str(target.relative_to(mount)), str(PurePosixPath(member).parent))


async def _upload_context(
    files: AsyncFilesClient, workspace: str, name: str, scratch: Path
) -> tuple[FileSetSource, list[BuildMount]]:
    """Upload the context and the mounts, each a tar archive, to a fileset named for the build; returns Builder's
    source and mounts for them."""
    await files.create_fileset(workspace=workspace, body=CreateFilesetRequest(name=name), exist_ok=True)
    for root, archive in ((CONTEXT_ROOT, CONTEXT_ARCHIVE), (MOUNTS_ROOT, MOUNTS_ARCHIVE)):
        await asyncio.to_thread(_pack, scratch / root, scratch / archive, root)
        content = await asyncio.to_thread((scratch / archive).read_bytes)
        await files.upload_file(workspace=workspace, name=name, path=archive, content=content)
    fileset = f"{workspace}/{name}"
    mounts = [
        BuildMount(
            source=FileSetSource(fileset=fileset, archive=MOUNTS_ARCHIVE, context_path=f"{MOUNTS_ROOT}/{directory}"),
            target=target,
        )
        for directory, target in ((INSTALLER_DIR, INSTALLER_MOUNT), (AGENT_DIR, AGENT_MOUNT))
    ]
    return FileSetSource(fileset=fileset, archive=CONTEXT_ARCHIVE, context_path=CONTEXT_ROOT), mounts


def _pack(directory: Path, archive: Path, arcname: str) -> None:
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(directory, arcname=arcname)


async def _fail(records: LayerRecords, layer: AgentLayerEntity, error: str) -> AgentLayerEntity:
    layer.status = "failed"
    layer.error = error
    logger.info("Agent layer %s of %s failed: %s", layer.name, layer.task, error)
    return await records.save(layer)
