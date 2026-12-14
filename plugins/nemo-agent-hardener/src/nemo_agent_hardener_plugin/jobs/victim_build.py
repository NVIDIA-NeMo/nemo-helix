# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Build a manifest's victim image in the cluster from its staged context, and record it on the manifest.

The builder plugin builds the staged archive with kaniko and publishes it to the deployment's registry; the
digest-pinned reference it returns becomes the manifest's ``victim_image``, as ``manifest set --victim-image``
would set it by hand.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import shlex
import time

from nemo_agent_hardener_plugin.jobs.errors import (
    CATEGORY_MANIFEST,
    CATEGORY_PROVISIONING,
    CATEGORY_VICTIM_UNAVAILABLE,
    AgentHardenerRunError,
)
from nemo_builder_plugin.client import AsyncBuilderClient
from nemo_builder_plugin.entities import ContainerImage
from nemo_builder_plugin.schema import BuildSet, BuildSpec, FileSetSource, SubmitBuildResponse
from nemo_helix_plugin.agent_hardener.client import AsyncAgentHardenerClient
from nemo_helix_plugin.agent_hardener.types import ManifestUpdate
from nemo_helix_plugin.client.errors import ConflictError, NotFoundError
from nemo_helix_plugin.client_provider import get_async_task_nemo_client

BUILDER_REMEDIATION = (
    "Enable the builder: set `builder.enabled`, set `platformConfig.builder.registry`, and create the "
    "`builder-registry-username`, `builder-registry-password` and `builder-signing-key` secrets in the workspace."
)

_SET_PREFIX = "ah-victim-"
# The builder names the build's job fileset `job-fileset-builder-<set>-<revision>`, at most 63 characters.
# This leaves room for a four-digit revision.
_MAX_SET_NAME = 63 - len("job-fileset-builder-") - len("-9999")


def victim_build_name(manifest_id: str) -> str:
    """The builder build-set name for *manifest_id*'s victim: ``ah-victim-<manifest id>``, shortened to fit."""
    slug = re.sub(r"[^a-z0-9]+", "-", manifest_id.lower()).strip("-")
    name = f"{_SET_PREFIX}{slug}"
    if slug == manifest_id and len(name) <= _MAX_SET_NAME:
        return name
    # A hash keeps two manifests apart once their ids are cleaned up or cut short.
    digest = hashlib.sha256(manifest_id.encode()).hexdigest()[:8]
    kept = slug[: _MAX_SET_NAME - len(_SET_PREFIX) - len(digest) - 1].rstrip("-")
    return f"{_SET_PREFIX}{kept}-{digest}" if kept else f"{_SET_PREFIX}{digest}"


async def build_in_cluster(*, workspace: str, manifest_id: str, context_ref: str, project_fileset: str) -> str:
    """Build the victim from the staged archive at *context_ref*, as the job's submitter; return its image."""
    async with get_async_task_nemo_client("agent-hardener") as client:
        return await build_victim_image(
            AsyncBuilderClient.from_client(client),
            AsyncAgentHardenerClient.from_client(client),
            workspace=workspace,
            manifest_id=manifest_id,
            context_ref=context_ref,
            project_fileset=project_fileset,
        )


async def build_victim_image(
    builder: AsyncBuilderClient,
    hardener: AsyncAgentHardenerClient,
    *,
    workspace: str,
    manifest_id: str,
    context_ref: str,
    project_fileset: str,
    poll_interval: float = 10.0,
    timeout: float = 60 * 60,
) -> str:
    """Build the staged context, wait for the image, and set it as the manifest's ``victim_image`` once ready.

    *project_fileset* is the upload the context was staged from: the image is recorded only while the
    manifest still points at it.
    """
    if context_ref.startswith("file://"):
        raise AgentHardenerRunError(
            CATEGORY_PROVISIONING,
            "Building the victim image needs the staging job submitted to the platform, not run locally.",
            remediation="Run `nemo agent-hardener stage --build` against a NeMo Helix deployment with the builder.",
        )
    try:
        submitted = await _submit(builder, workspace, victim_build_name(manifest_id), context_ref)
    except ConflictError as exc:
        raise AgentHardenerRunError(
            CATEGORY_PROVISIONING,
            f"The builder refused to build the victim image: {exc.detail}",
            remediation=BUILDER_REMEDIATION,
        ) from exc
    job_hint = f"Read the logs of builder job {submitted.job}, fix the victim's build context, then stage again."
    try:
        image = await _wait(builder, workspace, submitted.images[0].name, poll_interval=poll_interval, timeout=timeout)
    except (TimeoutError, NotFoundError) as exc:
        raise AgentHardenerRunError(CATEGORY_VICTIM_UNAVAILABLE, str(exc), remediation=job_hint) from exc
    if image.status != "ready" or not image.image_ref:
        detail = image.status_detail or "its job ended without publishing the image"
        raise AgentHardenerRunError(
            CATEGORY_VICTIM_UNAVAILABLE,
            f"Building the victim image failed (builder job {submitted.job}): {detail}",
            remediation=job_hint,
        )
    await _record_victim_image(
        hardener,
        workspace=workspace,
        manifest_id=manifest_id,
        image_ref=image.image_ref,
        project_fileset=project_fileset,
    )
    return image.image_ref


async def _submit(builder: AsyncBuilderClient, workspace: str, name: str, context_ref: str) -> SubmitBuildResponse:
    """Rejoin the newest revision of *name*, or submit the next one when it failed or was a different request."""
    fileset, _, archive = context_ref.partition("#")
    spec = BuildSpec(source=FileSetSource(fileset=fileset, archive=archive or None))

    async def submit(revision: int) -> SubmitBuildResponse:
        body = BuildSet(name=name, revision=revision, build_specs=[spec])
        return (await builder.submit_build(workspace=workspace, body=body)).data()

    newest, revision = None, 1
    while (row := await _image(builder, workspace, f"{name}-{revision}")) is not None:
        newest, revision = row, revision + 1
    if newest is not None and newest.status != "failed":
        # Resubmitting the same request returns its rows; another staged archive at that revision is a 409.
        try:
            return await submit(revision - 1)
        except ConflictError:
            pass
    return await submit(revision)


async def _image(builder: AsyncBuilderClient, workspace: str, name: str) -> ContainerImage | None:
    try:
        return (await builder.get_container_image(workspace=workspace, name=name)).data()
    except NotFoundError:
        return None


async def _wait(
    builder: AsyncBuilderClient, workspace: str, name: str, *, poll_interval: float, timeout: float
) -> ContainerImage:
    """The image row *name* once it is ready or failed; the builder fails a row whose job ended without it."""
    deadline = time.monotonic() + timeout
    while (image := (await builder.get_container_image(workspace=workspace, name=name)).data()).status not in (
        "ready",
        "failed",
    ):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Builder image {name} was still building after {timeout:.0f}s")
        await asyncio.sleep(poll_interval)
    return image


def _reuploaded_error(manifest_id: str, image_ref: str) -> AgentHardenerRunError:
    """The built image is of a project upload the manifest no longer points at, so it must not be recorded."""
    return AgentHardenerRunError(
        CATEGORY_MANIFEST,
        f"The project of manifest {manifest_id!r} was re-uploaded during the build, so the image "
        f"{image_ref} is of the previous upload and was not recorded.",
        remediation=f"Build again: `nemo agent-hardener stage --manifest-id {shlex.quote(manifest_id)} --build`.",
    )


async def _record_victim_image(
    hardener: AsyncAgentHardenerClient, *, workspace: str, manifest_id: str, image_ref: str, project_fileset: str
) -> None:
    """Set the manifest's ``victim_image``, re-reading it once if another edit landed in between.

    Goes through the Hardener service rather than the Entity Store: under workload token exchange a Job cannot call
    the Entity Store, so the service writes for the submitter. ``expected_project_fileset`` makes the service refuse
    the write if the project was re-uploaded since the build started.
    """
    update = ManifestUpdate(victim_image=image_ref, expected_project_fileset=project_fileset)
    for attempt in range(2):
        manifest = (await hardener.get_manifest(workspace=workspace, name=manifest_id)).data()
        if manifest.project_fileset != project_fileset:
            raise _reuploaded_error(manifest_id, image_ref)
        try:
            await hardener.update_manifest(workspace=workspace, name=manifest_id, body=update)
            return
        except ConflictError as exc:
            if attempt:
                # Before suggesting the image be set by hand, check the conflicting edit was not a re-upload:
                # `manifest set` does not check the image's source, so it would record the stale build.
                current = (await hardener.get_manifest(workspace=workspace, name=manifest_id)).data()
                if current.project_fileset != project_fileset:
                    raise _reuploaded_error(manifest_id, image_ref) from exc
                command = (
                    f"nemo agent-hardener manifest set {shlex.quote(manifest_id)} "
                    f"--workspace {shlex.quote(workspace)} --victim-image {shlex.quote(image_ref)}"
                )
                raise AgentHardenerRunError(
                    CATEGORY_MANIFEST,
                    f"Built the victim image {image_ref}, but could not record it on manifest {manifest_id!r}.",
                    remediation=f"The manifest changed during the build; set the image with `{command}`.",
                ) from exc
