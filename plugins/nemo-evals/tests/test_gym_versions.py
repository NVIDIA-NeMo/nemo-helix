# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Gym versions an operator approves, and what a job that names one is told when it can't run there."""

from __future__ import annotations

from typing import Any, get_args

import pytest
from nemo_evals.config import EvaluatorConfig
from nemo_evals.gym_versions import (
    ApprovedGymVersion,
    GymImageRole,
    GymVersionError,
    approved_gym_version,
    gym_version_image,
    require_approved_gym,
)

APPROVED = "a" * 40
ANOTHER = "b" * 40
IMAGE = "registry.example.com/nhx-gym-host:0.7.1"


@pytest.mark.parametrize(
    "entry",
    [
        {"host_image": IMAGE},
        {"gym_revision": "a" * 7, "host_image": IMAGE},
        {"gym_revision": "v0.7.1", "host_image": IMAGE},
        {"gym_revision": APPROVED},
        {"gym_revision": APPROVED, "host_image": ""},
        {"gym_revision": APPROVED, "host_image": f"{IMAGE} "},
        {"gym_revision": APPROVED, "runtime_image": IMAGE},
    ],
    ids=["no-commit", "short-commit", "tag", "no-image", "empty-image", "space-in-image", "unknown-image-field"],
)
def test_an_approved_version_needs_a_full_commit_and_an_image(entry: dict[str, Any]) -> None:
    """A bad entry stops the service at startup, before a job can name it."""
    with pytest.raises(ValueError, match="gym_versions"):
        EvaluatorConfig.model_validate({"gym_versions": {"0.7.1": entry}})


@pytest.mark.parametrize("name", ["", "latest build", "team/gym", "-0.7.1", "gym:0.7.1"])
def test_a_version_name_cannot_look_like_an_image(name: str) -> None:
    with pytest.raises(ValueError, match="gym_versions"):
        EvaluatorConfig.model_validate({"gym_versions": {name: {"gym_revision": APPROVED, "host_image": IMAGE}}})


def test_an_unknown_version_is_refused_with_the_versions_on_offer() -> None:
    entry = ApprovedGymVersion(gym_revision=APPROVED, host_image=IMAGE)

    # Matched exactly: `0.7` names neither of these.
    with pytest.raises(GymVersionError, match=r"`gym_version` '0\.7'\. It offers 0\.7\.1, 0\.7\.1\+fix\.1\."):
        approved_gym_version({"0.7.1+fix.1": entry, "0.7.1": entry}, "0.7")
    with pytest.raises(GymVersionError, match="It offers none"):
        approved_gym_version({}, "0.7.1")


@pytest.mark.parametrize(
    ("role", "place"),
    [
        ("tasks_image", "in the job container"),
        ("host_image", "in a sandbox"),
        ("docker_host_image", "in a Docker-enabled sandbox"),
    ],
)
def test_a_version_runs_only_where_it_has_an_image(role: GymImageRole, place: str) -> None:
    images = {name: f"registry.example.com/{name}:0.7.1" for name in get_args(GymImageRole)}
    complete = ApprovedGymVersion.model_validate({"gym_revision": APPROVED, **images})
    assert gym_version_image({"0.7.1": complete}, "0.7.1", role) == images[role]

    del images[role]
    partial = ApprovedGymVersion.model_validate({"gym_revision": APPROVED, **images})
    with pytest.raises(GymVersionError, match=f"can't run {place}, .* has no `{role}`"):
        gym_version_image({"0.7.1": partial}, "0.7.1", role)


@pytest.mark.parametrize(("running", "report"), [(ANOTHER, f"is commit {ANOTHER}"), (None, "does not report a commit")])
def test_a_gym_that_is_not_the_approved_build_is_refused(running: str | None, report: str) -> None:
    with pytest.raises(GymVersionError, match=f"approved at Gym commit {APPROVED}, .* {report}"):
        require_approved_gym("0.7.1", approved=APPROVED, running=running)


@pytest.mark.parametrize(
    ("name", "approved", "running"),
    [("0.7.1", APPROVED, APPROVED), (None, None, ANOTHER), (None, None, None)],
    ids=["approved-build", "no-version-named", "no-version-named-or-reported"],
)
def test_the_approved_build_and_a_job_that_names_no_version_both_run(
    name: str | None, approved: str | None, running: str | None
) -> None:
    require_approved_gym(name, approved=approved, running=running)
