# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import cast

import pytest
from cluster import Cluster, ClusterWriteError, GymCluster, JobView
from controller import _step_jobs
from gym_runner import _gym_step_jobs
from names import job_name, step_prefix

RUN_KEY = "gym-profile-x"
STEP_ID = "gym-1000"
PREFIX = step_prefix(RUN_KEY, STEP_ID)


def _name(index: int) -> str:
    return job_name(RUN_KEY, STEP_ID, index, 1000)


class _Listing:
    """Stands in for one workspace's job listing. Each call returns the same views."""

    def __init__(self, views: list[JobView]) -> None:
        self._views = views

    def gym_jobs(self, prefix: str) -> list[JobView]:
        return list(self._views)

    def jobs(self, prefix: str) -> list[JobView]:
        return list(self._views)


def _clock() -> float:
    return 0.0


def _as_gym_owners(owners: dict[str, _Listing]) -> dict[str, GymCluster]:
    # The fake implements only the listing method the code under test calls.
    return cast(dict[str, GymCluster], owners)


def _as_owners(owners: dict[str, _Listing]) -> dict[str, Cluster]:
    return cast(dict[str, Cluster], owners)


def test_gym_job_repeated_in_one_listing_is_counted_once() -> None:
    views = [
        JobView(name=_name(1), status="running"),
        JobView(name=_name(2), status="queued"),
        JobView(name=_name(1), status="running"),
    ]

    found = _gym_step_jobs(_as_gym_owners({"stressr-x": _Listing(views)}), PREFIX, _clock)

    assert sorted(found) == [_name(1), _name(2)]
    assert found[_name(1)][0] == "stressr-x"


def test_gym_job_in_two_workspaces_still_raises() -> None:
    owners = {
        "ws-a": _Listing([JobView(name=_name(1), status="running")]),
        "ws-b": _Listing([JobView(name=_name(1), status="running")]),
    }

    with pytest.raises(ClusterWriteError, match="multiple workspaces"):
        _gym_step_jobs(_as_gym_owners(owners), PREFIX, _clock)


def test_standard_job_repeated_in_one_listing_is_counted_once() -> None:
    views = [
        JobView(name=_name(3), status="running"),
        JobView(name=_name(3), status="running"),
    ]

    found = _step_jobs(_as_owners({"stressr-x": _Listing(views)}), PREFIX, _clock)

    assert list(found) == [_name(3)]


def test_standard_job_in_two_workspaces_still_raises() -> None:
    owners = {
        "ws-a": _Listing([JobView(name=_name(3), status="running")]),
        "ws-b": _Listing([JobView(name=_name(3), status="running")]),
    }

    with pytest.raises(ClusterWriteError, match="multiple workspaces"):
        _step_jobs(_as_owners(owners), PREFIX, _clock)
