# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The NeMo Gym versions a deployment offers, and the image a job's chosen version runs in.

The operator lists the versions in ``evals.gym_versions``. A job names one, and never an image or a commit.
"""

from collections.abc import Mapping
from typing import Annotated, Literal, Self

from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from pydantic import BaseModel, ConfigDict, Field, model_validator

#: The name an operator gives an approved Gym version, such as ``0.7.1`` or ``0.7.1+fix.1``. Matched exactly.
GymVersionName = Annotated[str, Field(max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")]
GymImageRole = Literal["tasks_image", "host_image", "docker_host_image"]

_RUNS_GYM_IN: dict[GymImageRole, str] = {
    "tasks_image": "in the job container",
    "host_image": "in a sandbox",
    "docker_host_image": "in a Docker-enabled sandbox",
}


class GymVersionError(HelixJobCompilationError, ValueError):
    """The Gym version a job names can't run here. At submission, the job is rejected with 422."""


class ApprovedGymVersion(BaseModel):
    """One Gym build jobs may choose: its commit, and an image for each way this deployment runs Gym."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    gym_revision: str = Field(
        pattern=r"^[0-9a-f]{40}$",
        description="Full commit of the NeMo Gym build in these images. A job that chooses this version stops "
        "before its first rollout when the running Gym reports any other commit.",
    )
    tasks_image: str | None = Field(
        default=None,
        pattern=r"^\S+$",
        description="Fully qualified `nhx-gym-tasks` image, for Gym in the job container.",
    )
    host_image: str | None = Field(
        default=None, pattern=r"^\S+$", description="Fully qualified `nhx-gym-host` image, for Gym in a sandbox."
    )
    docker_host_image: str | None = Field(
        default=None,
        pattern=r"^\S+$",
        description="Fully qualified `nhx-gym-host-podman` image, for sandboxed jobs that set `docker: true`.",
    )

    @model_validator(mode="after")
    def _has_an_image(self) -> Self:
        if self.tasks_image is None and self.host_image is None and self.docker_host_image is None:
            raise ValueError("set at least one of tasks_image, host_image and docker_host_image")
        return self


def approved_gym_version(versions: Mapping[str, ApprovedGymVersion], name: str) -> ApprovedGymVersion:
    """The deployment's entry for ``name``, or a refusal that lists the names it does offer."""
    approved = versions.get(name)
    if approved is None:
        offered = f"It offers {', '.join(sorted(versions))}." if versions else "It offers none."
        raise GymVersionError(
            f"This deployment does not offer `gym_version` {name!r}. {offered} "
            "Choose an offered version, or omit `gym_version` to use the default Gym."
        )
    return approved


def gym_version_image(versions: Mapping[str, ApprovedGymVersion], name: str, role: GymImageRole) -> str:
    """The image that runs version ``name`` the way ``role`` says this job runs Gym."""
    image = getattr(approved_gym_version(versions, name), role)
    if image is None:
        raise GymVersionError(
            f"`gym_version` {name!r} can't run {_RUNS_GYM_IN[role]}, which is how this job runs Gym: "
            f"its `evals.gym_versions` entry has no `{role}`. Choose another version or execution profile, or ask "
            "your operator to add the image."
        )
    return image


def require_approved_gym(name: str | None, *, approved: str | None, running: str | None) -> None:
    """Stop a job that chose version ``name`` when its image runs another build than the operator approved.

    ``approved`` is ``None`` for a job that chose no version, which has nothing to check.
    """
    if approved is None or running == approved:
        return
    ask = "ask your operator to correct the image or `gym_revision` of this version in `evals.gym_versions`."
    if running is None:
        problem = "does not report a commit"
        fix = f"If the job sets `PYTHONPATH`, remove any entry that has another copy of Gym. Otherwise, {ask}"
    else:
        problem = f"is commit {running}"
        fix = f"To fix this, {ask}"
    raise GymVersionError(
        f"`gym_version` {name!r} is approved at Gym commit {approved}, but the Gym in its image {problem}. "
        f"No rollouts were run. {fix}"
    )
