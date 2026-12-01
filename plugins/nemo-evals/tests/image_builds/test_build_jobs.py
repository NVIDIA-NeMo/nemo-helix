# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec

import pytest
from nemo_evals.image_builds.service import JobsServiceBuildJobs
from nemo_helix_plugin.jobs.client import AsyncJobsClient


def _jobs(*, status: str, age: timedelta, attempt_id: str | None, steps: int, naive: bool) -> AsyncJobsClient:
    created_at = datetime.now(UTC) - age
    job = SimpleNamespace(
        id="job-1",
        status=SimpleNamespace(value=status),
        custom_fields=None,
        created_at=created_at.replace(tzinfo=None) if naive else created_at,
        attempt_id=attempt_id,
    )
    page = SimpleNamespace(items=[object()] * steps)
    jobs = create_autospec(AsyncJobsClient, instance=True)
    jobs.get_job = AsyncMock(return_value=SimpleNamespace(data=lambda: job))
    jobs.list_attempt_steps = AsyncMock(return_value=SimpleNamespace(page=lambda: page))
    return jobs


@pytest.mark.parametrize("naive", [False, True], ids=["aware", "naive"])
@pytest.mark.parametrize(
    ("status", "age", "attempt_id", "steps", "stalled"),
    [
        ("created", timedelta(minutes=5), "a-1", 0, True),
        ("created", timedelta(minutes=5), None, 0, True),
        ("created", timedelta(minutes=5), "a-1", 1, False),
        ("created", timedelta(seconds=5), "a-1", 0, False),
        ("active", timedelta(minutes=5), "a-1", 0, False),
    ],
)
async def test_a_build_job_is_stalled_only_when_created_long_ago_without_a_step(
    status: str, age: timedelta, attempt_id: str | None, steps: int, stalled: bool, naive: bool
) -> None:
    """Jobs schedules only steps, so a Job left without one by a half-failed create stays ``created`` forever.

    A young stepless Job may still be mid-create, so it isn't stalled yet. Jobs returns naive UTC timestamps.
    """
    jobs = _jobs(status=status, age=age, attempt_id=attempt_id, steps=steps, naive=naive)

    job = await JobsServiceBuildJobs(jobs, workspace="default").get("job-1")

    assert job is not None
    assert job.stalled is stalled
    assert job.ended is stalled
