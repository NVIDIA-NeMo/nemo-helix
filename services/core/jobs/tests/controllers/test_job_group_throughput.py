# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nhx.common.controller import Loop, TimedLoopWaiter, TrackLastExecutionTime
from nhx.core.jobs.controllers import job_groups
from nhx.core.jobs.controllers.job_group_controller import JobGroupController
from nhx.core.jobs.controllers.job_groups import JobGroupReconciler
from nhx.core.jobs.controllers.reconciler import JobReconciler
from nhx.core.jobs.job_groups import (
    HelixJobGroup,
    JobGroupControllerState,
    JobGroupMember,
    JobGroupStatus,
    JobGroupSubmission,
)

# Hang guard only. The pass budgets below are what these tests exercise; this guard just turns a
# step that never returns into a failure before pytest-timeout's thread method os._exits the worker.
# Keep it far above the budgets: a long-lived xdist worker can stall its event loop for over a
# second (a cyclic GC pass or a descheduled process), and when the stall outlasts the guard, the
# guard and the pass budget fall due in the same loop iteration and the guard cancels a step that
# was about to return.
HANG_GUARD_SECONDS = 30


@pytest.fixture
def group_page(monkeypatch, sample_platform_job_request):
    groups = []
    for i in range(job_groups.PAGE_SIZE * 2):
        group = HelixJobGroup(
            name=f"group-{i}",
            workspace="default",
            controller_state=JobGroupControllerState(),
            submission=JobGroupSubmission(
                source="test",
                template=sample_platform_job_request.platform_spec,
                members=[JobGroupMember(), JobGroupMember()],
            ),
        )
        group._id = f"group-id-{i}"
        groups.append(group)
    store = MagicMock()
    requested = []

    async def list_groups(*args, page, page_size, **kwargs):
        requested.append(page)
        start = (page - 1) * page_size
        return SimpleNamespace(data=groups[start : start + page_size], pagination=SimpleNamespace(total_pages=2))

    store.list = AsyncMock(side_effect=list_groups)
    client = MagicMock()
    client.update_job_group_members = AsyncMock(
        return_value=MagicMock(data=lambda: SimpleNamespace(results=[], status="active"))
    )

    @asynccontextmanager
    async def connection(**kwargs):
        yield MagicMock()

    monkeypatch.setattr(job_groups, "EntityClient", lambda _: store)
    monkeypatch.setattr(job_groups.AsyncJobsClient, "from_client", lambda _: client)
    monkeypatch.setattr(job_groups, "get_async_nemo_client", connection)
    return groups, store, client, requested


async def test_page_concurrency_budget_isolation_and_rotation(group_page, monkeypatch):
    groups, _, _, requested = group_page
    controller = JobGroupReconciler(pass_budget_seconds=0.05)
    active = peak = 0
    finished, cancelled = [], []
    heartbeat = MagicMock()

    async def work(group, *args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if group is groups[1]:
                raise RuntimeError("one bad group")
            if group is groups[0]:
                await asyncio.Future()
            else:
                await asyncio.sleep(0)
                finished.append(group.id)
        except asyncio.CancelledError:
            cancelled.append(group.id)
            raise
        finally:
            active -= 1

    monkeypatch.setattr(controller, "reconcile_group", work)
    async with asyncio.timeout(HANG_GUARD_SECONDS):
        await controller.step(stopped=lambda: False, on_progress=heartbeat)
        assert active == 0
        assert cancelled == [groups[0].id]
        assert len(finished) == job_groups.PAGE_SIZE - 2
        await controller.step(stopped=lambda: False, on_progress=heartbeat)
    assert requested == [1, 2]
    assert controller.page == 1
    assert peak == job_groups.PAGE_SIZE
    assert heartbeat.call_count == 2 * (job_groups.PAGE_SIZE + 1)
    assert active == 0


async def test_budget_flushes_acknowledged_identity_once_before_next_pass(group_page, monkeypatch):
    groups, _, client, _ = group_page
    controller = JobGroupReconciler(pass_budget_seconds=0.03)
    group = groups[0]
    group.controller_state.claim_member(0, "reserved")
    entered, release = asyncio.Event(), asyncio.Event()

    async def members(group, store, jobs, reports, **kwargs):
        if group is groups[0]:
            reports.record_job(0, "acknowledged-job")
            await asyncio.Future()

    async def send(**kwargs):
        entered.set()
        await release.wait()
        return MagicMock(data=lambda: SimpleNamespace(results=[], status="active"))

    monkeypatch.setattr(controller, "_reconcile_members", members)
    client.update_job_group_members.side_effect = send
    task = asyncio.create_task(controller.step(stopped=lambda: False))
    async with asyncio.timeout(HANG_GUARD_SECONDS):
        await entered.wait()
        # Stop during the budget's drain must not cancel an acknowledged report a second time.
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    client.update_job_group_members.assert_awaited_once()
    reports = client.update_job_group_members.call_args.kwargs["body"].root
    assert reports[0].job_id == "acknowledged-job"
    assert controller.page == 2


async def test_report_timeout_drains_before_return(group_page, monkeypatch):
    groups, _, client, _ = group_page
    controller = JobGroupReconciler(pass_budget_seconds=0.02)
    groups[0].controller_state.claim_member(0, "reserved")
    drained = asyncio.Event()

    async def members(group, store, jobs, reports, **kwargs):
        if group is groups[0]:
            reports.record_job(0, "acknowledged-job")

    async def send(**kwargs):
        try:
            await asyncio.Future()
        finally:
            drained.set()

    monkeypatch.setattr(controller, "_reconcile_members", members)
    monkeypatch.setattr(job_groups, "REPORT_TIMEOUT_SECONDS", 0.05)
    client.update_job_group_members.side_effect = send
    async with asyncio.timeout(HANG_GUARD_SECONDS):
        await controller.step(stopped=lambda: False)
    assert drained.is_set()
    assert client.update_job_group_members.await_count == 1


async def test_members_remain_sequential_within_group(group_page, monkeypatch):
    groups, store, client, _ = group_page
    group = groups[0]
    group.controller_state.claim_member(0, "first")
    group.controller_state.claim_member(1, "second")
    observed = []
    active = 0

    async def member(group, index, *args, **kwargs):
        nonlocal active
        assert active == 0
        active += 1
        observed.append(index)
        await asyncio.sleep(0)
        active -= 1

    controller = JobGroupReconciler()
    monkeypatch.setattr(controller, "reconcile_member", member)
    await controller.reconcile_group(group, store, client)
    assert observed == [0, 1]
    assert group.controller_state.status == JobGroupStatus.ACTIVE


@pytest.mark.parametrize("member_count", [2, 4, 8, 16, 19])
async def test_interrupted_members_rotate_and_later_cancellation_progresses(group_page, monkeypatch, member_count):
    groups, store, client, _ = group_page
    group = groups[0]
    group.submission.members = [JobGroupMember() for _ in range(member_count)]
    for index in range(member_count):
        group.controller_state.claim_member(index, f"attempt-{index}")
    group.controller_state.cancel()
    controller = JobGroupReconciler()
    visited = []

    async def member(group, index, *args, stopping, **kwargs):
        assert stopping
        visited.append(index)
        if index == 0:
            await asyncio.Future()  # the same read always outlasts a pass
        await client.cancel_job_attempt(job=f"job-{index}", attempt=f"attempt-{index}", workspace=group.workspace)

    client.cancel_job_attempt = AsyncMock()
    monkeypatch.setattr(controller, "reconcile_member", member)
    for _ in range(3):
        before = len(visited)
        try:
            async with asyncio.timeout(0.02):
                await controller.reconcile_group(group, store, client)
        except TimeoutError:
            pass
        assert len(visited) - before <= job_groups.MEMBERS_PER_PASS
    assert set(visited) == set(range(member_count))
    assert {call.kwargs["job"] for call in client.cancel_job_attempt.await_args_list} == {
        f"job-{index}" for index in range(1, member_count)
    }


async def test_interrupted_member_cursor_survives_shrinking_in_flight_set(group_page, monkeypatch):
    groups, store, client, _ = group_page
    group = groups[0]
    group.submission.members = [JobGroupMember() for _ in range(4)]
    for index in range(4):
        group.controller_state.claim_member(index, f"attempt-{index}")
    group.controller_state.cancel()
    controller = JobGroupReconciler()
    visited = []

    async def member(group, index, *args, **kwargs):
        visited.append(index)
        await asyncio.Future()

    monkeypatch.setattr(controller, "reconcile_member", member)
    for finished in (None, 0, 1):
        if finished is not None:
            group.controller_state.finish_member(finished, job_groups.JobGroupMemberOutcome.CANCELLED)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.02):
                await controller.reconcile_group(group, store, client)
    assert visited == [0, 1, 2]


def test_blocked_group_does_not_block_job_reconciliation(backend_registry, mock_nemo_client, monkeypatch):
    stop = threading.Event()
    started = threading.Event()
    groups = JobGroupController(stop)

    async def blocked(**kwargs):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(groups._reconciler, "step", blocked)
    loop = Loop(TimedLoopWaiter(0.01, stop), TrackLastExecutionTime(groups), groups.close, stop)
    reconciler = JobReconciler(backend_registry, mock_nemo_client)
    progressed = MagicMock()
    monkeypatch.setattr(reconciler, "_reconcile", progressed)
    loop.start()
    try:
        assert started.wait(2)
        reconciler.step()
        progressed.assert_called_once()
    finally:
        loop.stop()
        loop.join(2)
    assert not loop.is_alive()
