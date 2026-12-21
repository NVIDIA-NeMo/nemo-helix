# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The submit path: rows first, then the job, so every image the job pushes already has a row."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from nemo_builder_plugin.backend import Backend, BackendRejectedError
from nemo_builder_plugin.entities import ContainerImage, Provenance, UpstreamImage
from nemo_builder_plugin.identity import ImageReference
from nemo_builder_plugin.plan import BuildPlan, PlannedImage
from nemo_builder_plugin.schema import BuildSet, FileSetSource
from nemo_builder_plugin.upstream import UpstreamError, UpstreamNotFound
from nemo_helix_plugin.client.errors import ConflictError, NotFoundError, PermissionDeniedError
from nemo_helix_plugin.entities import EntityConflictError, EntityNotFoundError
from nemo_helix_plugin.jobs.spec import HelixJobSpec
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nemo_helix_plugin.log_utils import sanitize_for_log
from nemo_helix_plugin.refs import parse_entity_ref

logger = logging.getLogger(__name__)

JOB_SOURCE = "builder.build"


class _EntityWriter(Protocol):
    async def create(self, entity: ContainerImage) -> ContainerImage: ...

    async def get(self, entity_type: type[ContainerImage], *, name: str, workspace: str) -> ContainerImage: ...

    async def update(self, entity: ContainerImage) -> ContainerImage: ...


CreateJob = Callable[[CreateHelixJobRequest], Awaitable[object]]
#: Whether the caller can read the platform secret ``(workspace, name)``.
SecretReadable = Callable[[str, str], Awaitable[bool]]
FilesetReadable = Callable[[str, str], Awaitable[bool]]
#: Whether the caller may read the named image in the request's workspace.
ImageReadable = Callable[[str], Awaitable[bool]]

#: The manifest digest an image reference names for a platform. Raises :class:`UpstreamNotFound` or
#: :class:`UpstreamError`.
ResolveUpstream = Callable[[ImageReference, str], Awaitable[str]]


class InvalidBuildRequest(Exception):
    """The request contradicts itself or names something unusable (400).

    Not a ``ValueError``: a route catching those would also catch the platform's own errors.
    """


class BuildConflict(Exception):
    """This ``(name, revision)`` was submitted with a different request, or its job name is taken (409)."""


class UpstreamUnavailable(Exception):
    """An image to copy couldn't be resolved because its registry failed (502)."""


class MissingSecrets(Exception):
    """The job would read platform secrets that don't exist, or that the caller can't read (409)."""


@dataclass(frozen=True, slots=True)
class ExistingJob:
    """What submit reads of a job already under the request's job name."""

    #: The request digest its creator recorded. Anyone creating a job sets this, so it alone can't show the job is
    #: this request's.
    request_digest: str | None
    #: Whom Jobs records as creating it, and so whom its push step acts for: the only submitter whose rows that
    #: push step may complete.
    created_by: str | None


#: Reads the job already under a name; raises ``NotFoundError`` when there's none.
GetJob = Callable[[str], Awaitable[ExistingJob]]


class JobsRefused(Exception):
    """Jobs refused the job, and not because this request's name is taken by another (502). The rows already
    written stay pending, so the same request can be retried; left alone, they fail once a read finds no job."""


class UnreadableFilesets(Exception):
    """The request names filesets that don't exist, or that the caller can't read (409)."""


class UnreadableImages(Exception):
    """The request's images were submitted by someone else, and the caller may not read images (403)."""


def referenced_filesets(plan: BuildPlan) -> list[tuple[str, str]]:
    """``(workspace, name)`` of each fileset the plan's builds read, contexts and mounts alike, once each."""
    found: list[tuple[str, str]] = []
    for image in plan.images:
        sources = [mount.source for mount in image.mounts]
        if isinstance(image.spec.source, FileSetSource):
            sources.insert(0, image.source)
        for source in sources:
            workspace, _, name = source.fileset.partition("/")
            if (ref := (workspace, name)) not in found:
                found.append(ref)
    return found


def referenced_secrets(spec: HelixJobSpec, workspace: str) -> list[tuple[str, str]]:
    """Each platform secret ``spec`` reads, as ``(workspace, name)``. A bare name is in the job's workspace."""
    found: list[tuple[str, str]] = []
    for step in spec.steps:
        for variable in step.environment or []:
            if variable.from_secret is None:
                continue
            # Parsed as Jobs parses it, so this check and the job read the same secret.
            parsed = parse_entity_ref(variable.from_secret.name, default_workspace=workspace)
            if (ref := (parsed.workspace, parsed.name)) not in found:
                found.append(ref)
    return found


def request_digest(build_set: BuildSet) -> str:
    """sha256 of the request's canonical JSON, defaults included, so two spellings of one request match."""
    canonical = json.dumps(build_set.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class SubmitResult:
    job: str
    images: list[ContainerImage]


def _rows_for(plan: BuildPlan, digest: str) -> list[ContainerImage]:
    return [
        ContainerImage(
            name=image.name,
            workspace=plan.workspace,
            status="pending",
            registry=image.placed.registry,
            repository=image.placed.repository,
            provenance=Provenance(
                build_set=plan.build_set.name,
                revision=plan.build_set.revision,
                spec=image.spec.name,
                job=f"{plan.workspace}/{plan.job_name}",
                request_digest=digest,
                upstream=_upstream_image(image),
            ),
            labels=dict(image.spec.labels),
        )
        for image in plan.images
    ]


def _upstream_image(image: PlannedImage) -> UpstreamImage | None:
    if image.upstream is None or image.upstream_digest is None:
        return None
    return UpstreamImage(image=str(image.upstream), manifest_digest=image.upstream_digest)


async def _resolve_copies(
    plan: BuildPlan, entity_client: _EntityWriter, resolve_upstream: ResolveUpstream, build_set: BuildSet, digest: str
) -> BuildPlan:
    """Pin each copy to a manifest digest: the one its row already holds, or the registry's now.

    A resubmit of the same request is the same build, so it keeps the digest pinned first, without asking the
    registry again: a tag that moved since then, or a registry that refuses (a rate limit, say), changes nothing.
    """
    digests: dict[str, str] = {}
    for image in plan.copies:
        upstream = image.upstream
        assert upstream is not None
        pinned = await _pinned_digest(entity_client, image.name, plan.workspace, build_set, digest)
        if pinned is not None:
            digests[image.name] = pinned
            continue
        try:
            digests[image.name] = await resolve_upstream(upstream, image.platform)
        except UpstreamNotFound as exc:
            raise InvalidBuildRequest(f"{image.name}: {exc}") from exc
        except UpstreamError as exc:
            raise UpstreamUnavailable(f"{image.name}: {exc}") from exc
    return plan.with_upstream(digests)


async def _pinned_digest(
    entity_client: _EntityWriter, name: str, workspace: str, build_set: BuildSet, digest: str
) -> str | None:
    """The manifest digest the copy's row already pinned, if it has a row.

    A row written for a different request makes the submit a conflict, whatever the registry would say.
    """
    try:
        row = await entity_client.get(ContainerImage, name=name, workspace=workspace)
    except EntityNotFoundError:
        return None
    if row.provenance.request_digest != digest:
        raise _different_request(build_set)
    upstream = row.provenance.upstream
    return upstream.manifest_digest if upstream is not None else None


async def submit_build_set(
    build_set: BuildSet,
    *,
    backend: Backend,
    workspace: str,
    entity_client: _EntityWriter,
    create_job: CreateJob,
    get_job: GetJob,
    submitter: str | None,
    secret_readable: SecretReadable,
    fileset_readable: FilesetReadable,
    image_readable: ImageReadable,
    resolve_upstream: ResolveUpstream,
    default_platform: str,
) -> SubmitResult:
    """Resolve, check, place, compile; then write the rows and create the job. In that order."""
    # Filled in before anything reads the set, the request digest included: a spec that names no platform is the
    # same request as one naming the default, as it was when the default was fixed at linux/amd64.
    build_set = build_set.with_default_platform(default_platform)
    digest = request_digest(build_set)
    # Everything that can refuse the request runs before anything is written.
    try:
        plan = BuildPlan.resolve(build_set, workspace=workspace)
        backend.check(plan)
        plan = await _resolve_copies(plan, entity_client, resolve_upstream, build_set, digest)
        plan = plan.with_destinations(backend.destination)
        platform_spec = backend.compile(plan)
    except BackendRejectedError:
        raise
    except ValueError as exc:
        raise InvalidBuildRequest(str(exc)) from exc
    # Jobs checks these too, but only once the rows exist, and its refusal looks like a taken job name.
    missing = [
        f"{secret_workspace}/{name}"
        for secret_workspace, name in referenced_secrets(platform_spec, workspace)
        if not await secret_readable(secret_workspace, name)
    ]
    if missing:
        raise MissingSecrets(
            "the push step needs platform secrets that don't exist, or that you can't read: " + ", ".join(missing)
        )
    # A resubmit of a request whose job exists returns that job and creates none, so nothing it does reads a
    # fileset; only a submit that creates the job needs the filesets checked.
    existing_job = await _this_requests_job(plan.job_name, digest, get_job)
    if existing_job is None:
        # `fetch` reads them as the builder, acting for the caller, and Files then checks only that the caller has
        # a role in the fileset's workspace; so check here, as the caller, that they may read each one.
        unreadable = [
            f"{fileset_workspace}/{name}"
            for fileset_workspace, name in referenced_filesets(plan)
            if not await fileset_readable(fileset_workspace, name)
        ]
        if unreadable:
            raise UnreadableFilesets(
                "the build reads filesets that don't exist, or that you can't read: " + ", ".join(unreadable)
            )

    images: list[ContainerImage] = []
    created: list[ContainerImage] = []
    adopted: list[ContainerImage] = []
    moved: list[str] = []
    for row in _rows_for(plan, digest):
        try:
            created.append(await entity_client.create(row))
            images.append(created[-1])
        except EntityConflictError:
            try:
                adopted.append(await _adopt(entity_client, row, digest, build_set, workspace))
            except BuildConflict as exc:
                await fail_rows(entity_client, created, f"not built: {exc}")
                raise
            images.append(adopted[-1])
            if (reason := _moved(images[-1], row)) is not None:
                moved.append(reason)

    # Another member's rows reach the caller only here, so check, as the caller, that they may read images: they
    # may submit builds without that. Their own rows were returned to them when first submitted.
    if submitter is not None and (theirs := [image for image in adopted if image.created_by != submitter]):
        if not await image_readable(theirs[0].name):
            await fail_rows(entity_client, created, "not built: the caller may not read this request's images")
            raise UnreadableImages(
                "this request's images were submitted by someone else, and you may not read images here"
            )

    if existing_job is not None:
        # Its push step acts for its creator, so it can complete only that person's waiting rows, and skips ready
        # ones: as when another member resubmits a build that's done or under way. A job someone else created under
        # this name can't. Nor did it fail a row someone else submitted: one this check failed, which the client's
        # retry of the 409 would otherwise find no longer waiting.
        if submitter is not None and any(
            image.status != "ready" and image.created_by != existing_job.created_by for image in images
        ):
            await fail_rows(entity_client, created, f"not built: {_held_by_another(plan.job_name)}")
            raise BuildConflict(_held_by_another(plan.job_name))
        # Never created here: if the job was deleted since, creating it again would skip the fileset check.
        logger.info("job %s already exists for this request; adopting it", sanitize_for_log(plan.job_name))
        return SubmitResult(job=plan.job_name, images=images)
    # Built already: a new job would only rebuild them, and its push step can complete only the caller's rows.
    if not created and all(image.status == "ready" for image in images):
        logger.info("build set %s is already built; creating no job", sanitize_for_log(build_set.name))
        return SubmitResult(job=plan.job_name, images=images)
    # A job is created below. Refuse, while the caller can choose, rows it couldn't build: one waiting at a
    # destination the builder no longer publishes to would be refused at push, and some can't be built at all.
    if (reason := moved[0] if moved else _unbuildable(adopted, submitter)) is not None:
        await fail_rows(entity_client, created, f"not built: {reason}")
        raise BuildConflict(reason)

    request = CreateHelixJobRequest(
        name=plan.job_name,
        description=f"Container image build for {build_set.name} revision {build_set.revision}",
        source=JOB_SOURCE,
        spec=build_set.model_dump(mode="json"),
        platform_spec=platform_spec,
        custom_fields={"images": [image.name for image in images], "request_digest": digest},
    )
    try:
        await create_job(request)
    except ConflictError as exc:
        try:
            existing = await get_job(plan.job_name)
        except (NotFoundError, PermissionDeniedError):
            # No job holds the name, or none the caller may read, so this may be its own live job. Say what Jobs
            # said, and write nothing: a retry of the same request may yet succeed.
            raise JobsRefused(f"Jobs refused the job: {exc.detail}") from None
        if existing.request_digest != digest or (submitter is not None and existing.created_by != submitter):
            # Only the rows this attempt wrote: an earlier attempt's are its submitter's to retry.
            await fail_rows(entity_client, created, f"not built: {_held_by_another(plan.job_name)}")
            raise BuildConflict(_held_by_another(plan.job_name)) from None
        logger.info("job %s already exists for this request; adopting it", sanitize_for_log(plan.job_name))

    logger.info(
        "submitted build set %s revision %s as job %s with %d image(s)",
        sanitize_for_log(build_set.name),
        build_set.revision,
        sanitize_for_log(plan.job_name),
        len(images),
    )
    return SubmitResult(job=plan.job_name, images=images)


async def _this_requests_job(job_name: str, digest: str, get_job: GetJob) -> ExistingJob | None:
    """The job already under this request's name and digest, if there is one."""
    try:
        job = await get_job(job_name)
    except (NotFoundError, PermissionDeniedError):
        # A caller who may create jobs but not read them has none to reuse: the submit then checks the filesets
        # and creates the job, as a first submit does.
        return None
    return job if job.request_digest == digest else None


def _unbuildable(adopted: list[ContainerImage], submitter: str | None) -> str | None:
    """Why a job created now couldn't build one of the rows this request already has, if it couldn't."""
    for image in adopted:
        if image.status == "failed":
            return f"{image.name} already failed. Submit a new revision."
        # The new job's push step acts for this submitter, and may complete only their waiting rows. A ready one
        # needs no completing, whoever submitted it.
        if submitter is not None and _waiting(image) and image.created_by != submitter:
            return (
                f"{image.name} was submitted by {image.created_by}, and only a job they create can complete it. "
                "Submit a new revision."
            )
    return None


def _waiting(image: ContainerImage) -> bool:
    """Still to be completed by a job's push step."""
    return image.status in ("queued", "pending")


def _held_by_another(job_name: str) -> str:
    return f"job {job_name!r} is held by a job this request did not create. Submit a new revision."


async def fail_rows(entity_client: _EntityWriter, rows: list[ContainerImage], detail: str) -> bool:
    """Fail each of ``rows`` still waiting, rather than leave it waiting on a job this submit didn't create.

    One that changed since it was read, or can't be written, is logged and left. True if none was left.
    """
    settled = True
    for row in rows:
        if row.status != "pending":
            continue
        row.status = "failed"
        row.status_detail = detail
        try:
            await entity_client.update(row)
        except EntityConflictError:
            settled = False
            logger.warning(
                "image %s/%s changed while being failed; leaving it as it is",
                sanitize_for_log(row.workspace),
                sanitize_for_log(row.name),
            )
        except Exception:
            settled = False
            logger.exception(
                "image %s/%s could not be failed, and stays pending",
                sanitize_for_log(row.workspace),
                sanitize_for_log(row.name),
            )
    return settled


async def _adopt(
    entity_client: _EntityWriter, row: ContainerImage, digest: str, build_set: BuildSet, workspace: str
) -> ContainerImage:
    existing = await entity_client.get(ContainerImage, name=row.name, workspace=workspace)
    if existing.provenance.request_digest != digest:
        raise _different_request(build_set)
    return existing


def _moved(existing: ContainerImage, row: ContainerImage) -> str | None:
    """Why a job compiled now couldn't publish ``existing``, if it's still waiting at a destination ``row`` isn't at.

    The push step refuses an image whose compiled refs aren't where its row is.
    """
    was, now = f"{existing.registry}/{existing.repository}", f"{row.registry}/{row.repository}"
    if existing.status not in ("queued", "pending") or was == now:
        return None
    return (
        f"{existing.name} is waiting to be published to {was}, but the builder now publishes to {now}. "
        "Submit a new revision."
    )


def _different_request(build_set: BuildSet) -> BuildConflict:
    return BuildConflict(
        f"build set {build_set.name!r} revision {build_set.revision} was already submitted with a "
        "different request. Submit a new revision; a revision names one request."
    )
