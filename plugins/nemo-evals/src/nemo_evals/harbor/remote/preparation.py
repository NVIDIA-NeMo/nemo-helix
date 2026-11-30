# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Image preparation contract: the state a run member stores per task and the calls that advance it.

``ImageBuildPreparer``: ``check`` rejects what a Kubernetes run can't take. Submit's call reads the task revision's
image build and starts nothing: ``ready`` when it is built, ``pending`` when it isn't. The run controller's calls
then start the build as the run's creator and follow it to ``ready`` or ``failed``. Types change only additively,
and ``FakePreparer`` (tests/conftest.py) changes with them.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol, Self, get_args

from nemo_evals.api.task_definitions.harbor import ResolvedHarborTaskDefinition
from nemo_evals.harbor.compose.models import ComposeError, ComposeTask
from nemo_evals.harbor.compose.spec import check_compose_task
from nemo_evals.harbor.remote.images import PreparedHarborEnvironment, PreparedImage
from nemo_evals.harbor.remote.profile import ResolvedHarborSandboxPolicy, ResourceClass
from nemo_evals.harbor.remote.sandbox_policy import (
    compose_resources_violation,
    task_gpus_violation,
    task_resources_violation,
)
from nemo_evals.image_builds.models import BuildStatus, ImageBuild, ImageBuildRequest
from nemo_evals.image_builds.planning import (
    MAIN_SERVICE,
    SERVICE_TYPE_PREFIX,
    VERIFIER_TYPE,
    ImagePlanError,
    parse_task_config,
)
from nemo_evals.image_builds.runner import read_task_archive
from nemo_evals.image_builds.service import ImageBuildJobConflictError, ImageBuildService
from nemo_evals.jobs.agent_spec import ResolvedTask
from nemo_evals.revisions import RevisionNotFoundError
from nemo_evals.task_identity import UnsupportedTaskKindError
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import (
    BadRequestError,
    NemoHTTPError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableEntityError,
)
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError
from nemo_helix_plugin.files.client import AsyncFilesClient
from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)

ImageType = Literal["agent", "verifier"]
"""``agent`` is ``image_builds``' ``BuildImage.type == "main"`` (Harbor's name for the agent container)."""

ErrorImageType = Literal["agent", "verifier", "service"]
"""The image an error names. ``service`` is one of the task's compose services, which the error's detail names.
Service images are recorded only in ``PreparedHarborEnvironment.compose_images``: a variable number of them can't be
keyed by type, and how their progress is stored is for when preparation can be pending."""

PreparationErrorCode = Literal[
    # Raised by image_builds.planning today (ImagePlanError, #2881)
    "invalid_task_archive",
    "windows_unsupported",
    "invalid_compose_file",
    "registry_not_allowed",
    "main_dockerfile_missing",
    "dockerfile_missing",
    "unsupported_compose_build_option",
    # Task shape (M3 story 1)
    "invalid_task_config",
    "shared_verifier_unsupported",
    "multi_step_separate_verifier_unsupported",
    "verifier_dockerfile_missing",
    "multi_container_not_yet_supported",
    "gpu_unsupported",
    "unsupported_gpu_type",
    "gpu_request_exceeds_policy",
    "gpu_unsupported_by_backend",
    "resources_exceed_policy",
    # Prebuilt images (M3 story 2)
    "image_unavailable",
    # Building (M3 stories 4-5)
    "base_image_unavailable",
    "build_failed",
    "build_timeout",
]
"""Stable strings: they end up on member records and in ``runs tasks`` output. Add codes; never rename one."""

_REFUSALS = (BadRequestError, NotFoundError, UnprocessableEntityError)
"""Answers that a repeated build request gets again, so the task fails instead of trying every cycle."""

_PREPARATION_TYPE_BY_BUILD_TYPE: dict[str, ImageType] = {MAIN_SERVICE: "agent", VERIFIER_TYPE: "verifier"}


class PreparationErrorInfo(BaseModel):
    """Why a task's images can't be prepared. Terminal: the member fails with ``code``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: PreparationErrorCode
    detail: str = Field(description="Human-readable reason, for logs and `runs tasks`.")
    image_type: ErrorImageType | None = Field(
        default=None, description="The image that failed; None for task-level errors."
    )


class PreparationCheck(BaseModel):
    """What submit learns from checking one task: why a run can't take it, if it can't, and what to tell the user."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    error: PreparationErrorInfo | None = Field(
        default=None, description="Why a run can't take the task; None if it can."
    )
    notices: list[str] = Field(
        default_factory=list,
        description="What the task asks for that the run does differently, for submit to show; the task still runs.",
    )


class ImagePreparation(BaseModel):
    """Progress of one image (agent or verifier).

    TODO(M3 stories 4-5): add optional ``staged`` / ``build`` fields.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: ImageType
    preparation_key: str = Field(min_length=1)
    source: Literal["prebuilt", "built"]
    prepared: PreparedImage | None = Field(default=None, description="Set once verified; never replaced.")


class TaskPreparation(BaseModel):
    """Everything the next ``prepare_task_images`` call needs. Stored on the run member while its images build."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["pending", "ready", "failed"]
    resource_class: ResourceClass | None = None
    images: dict[ImageType, ImagePreparation] = Field(default_factory=dict)
    environment: PreparedHarborEnvironment | None = None
    error: PreparationErrorInfo | None = None
    build: str | None = Field(
        default=None, description="Id of the task revision's image build the task follows; None until one is started."
    )
    build_status: BuildStatus | None = Field(default=None, description="That build's status when last read.")
    retried: bool = Field(
        default=False,
        description=(
            "Whether the task's build was started again after it failed, or its Job ended or vanished without a "
            "result. It is started again at most once."
        ),
    )

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.status == "ready") != (self.environment is not None):
            raise ValueError("environment is set exactly when status is 'ready'")
        if (self.status == "failed") != (self.error is not None):
            raise ValueError("error is set exactly when status is 'failed'")
        if self.status == "ready" and "agent" not in self.images:
            raise ValueError("a ready task has an agent image")
        for image_type, image in self.images.items():
            if image.type != image_type:
                raise ValueError(f"images[{image_type!r}] has type {image.type!r}")
        return self


class ImagePreparationUnavailableError(Exception):
    """A service preparation depends on failed transiently; the submit can be retried as is."""


@dataclass(frozen=True)
class PreparationClients:
    """Clients acting for the run's caller. M3 may add fields with defaults.

    TODO(M4): build them with ``clients_for(run)``.
    """

    client: AsyncNemoClient  # reads and Jobs on the caller's behalf
    files: AsyncFilesClient  # task archive reads
    image_builds: Callable[[str], ImageBuildService] | None = None  # the build service for a task's workspace


class ImagePreparer(Protocol):
    """Prepares one task's images in bounded steps. Never waits; safe to repeat after a crash."""

    async def check(
        self, task: ResolvedTask, *, policy: ResolvedHarborSandboxPolicy, clients: PreparationClients
    ) -> PreparationCheck:
        """Why a run can't take the task, if it can't, and notices for submit. No side effects: submit checks every
        task before any build."""
        ...

    async def __call__(
        self,
        task: ResolvedTask,
        recorded: TaskPreparation | None,
        *,
        policy: ResolvedHarborSandboxPolicy,
        caller: str,
        clients: PreparationClients,
        deadline: datetime,
    ) -> TaskPreparation:
        """Advance a checked task's preparation by one step.

        ``recorded=None`` is step A: decide images and keys. Otherwise step B: advance each unprepared image.
        Transient errors return ``recorded`` unchanged, or raise ``ImagePreparationUnavailableError`` before any
        state is recorded.
        """
        ...


class ImageBuildPreparer:
    """M2 story 0's preparer: images come from the task revision's image build (#2881, #2986)."""

    async def check(
        self, task: ResolvedTask, *, policy: ResolvedHarborSandboxPolicy, clients: PreparationClients
    ) -> PreparationCheck:
        """Reject non-Harbor tasks, tasks whose sandboxes (agent or separate verifier) ask for GPUs the profile
        doesn't have or exceed its ceilings, and compose files that can't run as a pod. A compose file's notices
        are returned with an accepted task.

        Build roles can't show compose: a compose file whose only service is ``main`` builds just ``main``.
        So the archive is still read, for its compose file only.

        Raises:
            PermissionDeniedError: Files refused the archive read.
            ImagePreparationUnavailableError: Another archive HTTP failure prevents preparation.
        """
        if not isinstance(task.spec, ResolvedHarborTaskDefinition):
            return _rejected(code="invalid_task_config", detail=f"task {task.id} is not a Harbor task")
        try:
            task_config = parse_task_config(task.spec.config)
            if (refusal := task_gpus_violation(task_config, policy)) is not None:
                code, detail = refusal
                return _rejected(code=code, detail=detail)
            if (violation := task_resources_violation(task_config, policy)) is not None:
                return _rejected(code="resources_exceed_policy", detail=violation)
            archive = await read_task_archive(clients.files, task.spec.source)
        except ImagePlanError as exc:
            return PreparationCheck(error=_plan_error(exc))
        except PermissionDeniedError:
            raise
        except NemoHTTPError as exc:
            raise ImagePreparationUnavailableError(f"could not read task {task.id}'s archive: {exc}") from exc
        if archive.compose_task is not None:
            return _check_compose(archive.compose_task, policy)
        return PreparationCheck()

    async def __call__(
        self,
        task: ResolvedTask,
        recorded: TaskPreparation | None,
        *,
        policy: ResolvedHarborSandboxPolicy,
        caller: str,
        clients: PreparationClients,
        deadline: datetime,
    ) -> TaskPreparation:
        """Submit's call (``recorded=None``) reads the build; the controller's calls build.

        Images are for the deployment's default platform; a build for another platform, ready or failed, does not count.
        Submit's call starts nothing and needs no Builder permission: ``ready`` when the revision's newest build is,
        else ``pending``. Each later call starts or follows the build (``clients.image_builds`` creates its Job as
        the run's creator): ``ready`` with its images, ``failed`` with its error, or ``pending`` while it runs. A
        build whose Job ended without a result is started once more.

        Raises:
            ImagePreparationUnavailableError: Reading the task's builds failed transiently on submit's call.
        """
        if recorded is not None and recorded.status != "pending":
            return recorded
        if not isinstance(task.spec, ResolvedHarborTaskDefinition):
            return _failed("invalid_task_config", f"task {task.id} is not a Harbor task")
        if clients.image_builds is None:
            raise ValueError("PreparationClients.image_builds is required to prepare Harbor task images")
        definition = task.spec
        workspace, _, name = definition.provenance.entity_name.partition("/")
        revision = definition.provenance.revision_digest
        service = clients.image_builds(workspace)
        try:
            if recorded is None:
                build = await service.newest_build(workspace, name, revision)
                if build is not None and build.status == "ready":
                    return _from_build(build, definition)
                return TaskPreparation(status="pending")
            return await _advance(service, recorded, definition)
        except NemoEntityNotFoundError:
            return _failed("invalid_task_config", f"task {definition.provenance.entity_name} no longer exists")
        except RevisionNotFoundError as exc:
            return _failed("invalid_task_config", str(exc))
        except ImagePlanError as exc:
            return TaskPreparation(status="failed", error=_plan_error(exc))
        except UnsupportedTaskKindError as exc:
            return _failed("invalid_task_config", str(exc))
        except PermissionDeniedError as exc:
            verb = "read" if recorded is None else "start or read"
            return _failed("image_unavailable", f"could not {verb} the image builds: {exc}")
        except ImageBuildJobConflictError as exc:
            if recorded is None:
                raise
            logger.info("Image build of %s isn't startable yet: %s", definition.provenance.entity_name, exc)
            return recorded
        except NemoHTTPError as exc:
            if recorded is None:
                raise ImagePreparationUnavailableError(
                    f"could not read the image builds of task {task.id}: {exc}"
                ) from exc
            if isinstance(exc, _REFUSALS):
                return _failed("image_unavailable", f"could not start or read the image build: {exc}")
            logger.info("Image build of %s: %s; trying again next cycle", definition.provenance.entity_name, exc)
            return recorded


async def _advance(
    service: ImageBuildService, recorded: TaskPreparation, definition: ResolvedHarborTaskDefinition
) -> TaskPreparation:
    """Start the task's build, or follow the one ``recorded`` names, by one step.

    A build that failed, or whose Job ended or vanished without a result, is requested once more: that starts the
    next attempt, or returns one another run already started.
    """
    entity_name, revision = definition.provenance.entity_name, definition.provenance.revision_digest
    workspace, _, name = entity_name.partition("/")
    if recorded.build is None:
        return await _request(service, definition, retried=False)
    build = await service.get_build(workspace, name, revision, recorded.build)
    if build is not None and build.status in ("pending", "running"):
        if not await service.job_ended(build):
            return _following(build, definition, retried=recorded.retried)
        build = await service.get_build(workspace, name, revision, recorded.build)
    if build is None:
        return _failed("invalid_task_config", f"task {entity_name} no longer exists")
    if build.status == "ready" or (build.status == "failed" and recorded.retried):
        return _following(build, definition, retried=recorded.retried)
    if not recorded.retried:
        return await _request(service, definition, retried=True)
    failed = _failed(
        "build_failed",
        f"image build {build.id} of {entity_name}#{revision}: its Job {build.job} ended without a result",
    )
    return failed.model_copy(update={"build": build.id, "build_status": "failed", "retried": True})


async def _request(
    service: ImageBuildService, definition: ResolvedHarborTaskDefinition, *, retried: bool
) -> TaskPreparation:
    workspace, _, name = definition.provenance.entity_name.partition("/")
    build = await service.request_build(workspace, name, definition.provenance.revision_digest, ImageBuildRequest())
    if build is None:
        return _failed("invalid_task_config", f"task {definition.provenance.entity_name} no longer exists")
    return _following(build, definition, retried=retried)


def _following(build: ImageBuild, definition: ResolvedHarborTaskDefinition, *, retried: bool) -> TaskPreparation:
    """The preparation of a task following ``build``: its images once it ends, else still pending."""
    if build.status in ("ready", "failed"):
        return _from_build(build, definition).model_copy(
            update={"build": build.id, "build_status": build.status, "retried": retried}
        )
    return TaskPreparation(status="pending", build=build.id, build_status=build.status, retried=retried)


def _check_compose(task: ComposeTask, policy: ResolvedHarborSandboxPolicy) -> PreparationCheck:
    """Reject a compose task that can't run as a pod, or whose services declare more than the policy allows.

    The parser's own message is the detail, so users see which key of which file is the problem. An accepted task
    carries the parser's notices.
    """
    try:
        services = check_compose_task(task)
    except ComposeError as exc:
        return _rejected(code="invalid_compose_file", detail=str(exc))
    if (violation := compose_resources_violation(services, policy)) is not None:
        return _rejected(code="resources_exceed_policy", detail=violation)
    return PreparationCheck(notices=task.notices)


def _rejected(*, code: PreparationErrorCode, detail: str) -> PreparationCheck:
    """A check that refuses the task with ``code``."""
    return PreparationCheck(error=PreparationErrorInfo(code=code, detail=detail))


prepare_task_images = ImageBuildPreparer()
"""The deployment's preparer."""


def _from_build(build: ImageBuild, definition: ResolvedHarborTaskDefinition) -> TaskPreparation:
    target = f"{definition.provenance.entity_name}#{definition.provenance.revision_digest}"
    if build.status == "failed":
        return _failed("build_failed", f"image build {build.id} of {target} failed: {build.error or 'no reason given'}")
    images: dict[ImageType, ImagePreparation] = {}
    compose_images: dict[str, PreparedImage] = {}
    for image in build.images:
        image_type = _PREPARATION_TYPE_BY_BUILD_TYPE.get(image.type)
        if image.status != "ready" or image.image_ref is None:
            return _failed(
                "image_unavailable",
                f"image build {build.id} has no ready {image.type} image",
                image_type=image_type or "service",
            )
        built = image.source == "dockerfile"
        prepared = PreparedImage(
            image_ref=image.image_ref,
            preparation_key=image.image_ref.rpartition("@")[2],
            builder_image=image.builder_image,
            build_job=image.build_job,
            source_archive_digest=definition.source.files_hash if built else None,
            runtime_config=image.runtime_config,
        )
        if image_type is None:
            # The task Job looks up a service's image by the service's own name.
            compose_images[image.type.removeprefix(SERVICE_TYPE_PREFIX)] = prepared
            continue
        source: Literal["prebuilt", "built"] = "built" if built else "prebuilt"
        images[image_type] = ImagePreparation(
            type=image_type, preparation_key=prepared.preparation_key, source=source, prepared=prepared
        )
    agent = images["agent"].prepared if "agent" in images else None
    if agent is None:
        return _failed("image_unavailable", f"image build {build.id} of {target} has no main image")
    environment = PreparedHarborEnvironment(
        task_revision_digest=definition.provenance.revision_digest,
        archive_digest=definition.source.files_hash,
        agent=agent,
        verifier=images["verifier"].prepared if "verifier" in images else None,
        compose_images=compose_images,
    )
    return TaskPreparation(status="ready", resource_class="cpu", images=images, environment=environment)


def _plan_error(exc: ImagePlanError) -> PreparationErrorInfo:
    code = exc.code if exc.code in get_args(PreparationErrorCode) else "invalid_task_config"
    return PreparationErrorInfo(code=code, detail=exc.detail)  # ty: ignore[invalid-argument-type]


def _failed(code: PreparationErrorCode, detail: str, *, image_type: ErrorImageType | None = None) -> TaskPreparation:
    """A failed preparation with ``code`` and ``detail``; ``image_type`` names the image that failed, if one did."""
    return TaskPreparation(status="failed", error=PreparationErrorInfo(code=code, detail=detail, image_type=image_type))
