# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import threading
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nhx.common.controller import Heartbeat, Loop, TimedLoopWaiter, TrackLastExecutionTime
from nhx.core.jobs.controllers import main
from nhx.core.jobs.controllers.job_group_controller import JobGroupController


def test_group_controller_reuses_loop_and_closes_clients_before_loop():
    controller = JobGroupController(threading.Event())
    loops = []
    heartbeat = Heartbeat()
    controller.attach_heartbeat(heartbeat)
    before = heartbeat.last()

    @asynccontextmanager
    async def client(**kwargs):
        loop = asyncio.get_running_loop()
        loops.append(loop)
        yield MagicMock()
        assert not loop.is_closed()

    store = MagicMock()
    store.list = AsyncMock(return_value=MagicMock(data=[], pagination=MagicMock(total_pages=1)))
    with (
        patch("nhx.core.jobs.controllers.job_groups.get_async_nemo_client", client),
        patch("nhx.core.jobs.controllers.job_groups.EntityClient", return_value=store),
    ):
        assert not controller.is_healthy
        controller.step()
        controller.step()
        assert controller.is_healthy
        controller.close()
        controller.close()
    assert len(loops) == 2 and loops[0] is loops[1]
    assert loops[0].is_closed()
    assert not controller.is_healthy
    # TrackLastExecutionTime covers empty pages; explicit progress covers real work.
    assert heartbeat.last() >= before


def test_group_controller_health_recovers_after_failure():
    controller = JobGroupController(threading.Event())
    controller._reconciler.step = AsyncMock(side_effect=[RuntimeError("list failed"), None])
    try:
        with pytest.raises(RuntimeError, match="list failed"):
            controller.step()
        assert not controller.is_healthy
        controller.step()
        assert controller.is_healthy
    finally:
        controller.close()


def test_group_controller_stop_drains_work_on_owned_thread():
    stop = threading.Event()
    controller = JobGroupController(stop)
    started, closed = threading.Event(), threading.Event()
    observed = []

    async def blocked(**kwargs) -> None:
        observed.append((threading.get_ident(), asyncio.get_running_loop()))
        started.set()
        try:
            await asyncio.Future()
        finally:
            assert threading.get_ident() == observed[0][0]
            closed.set()

    controller._reconciler.step = AsyncMock(side_effect=blocked)
    loop = Loop(TimedLoopWaiter(0.01, stop), TrackLastExecutionTime(controller), controller.close, stop)
    loop.start()
    try:
        assert started.wait(2)
    finally:
        loop.stop()
        loop.join(3)
    assert not loop.is_alive()
    assert closed.is_set()
    assert observed[0][0] != threading.get_ident()
    assert observed[0][1].is_closed()
    assert not loop.is_healthy


def test_stopped_group_controller_does_not_allocate_event_loop():
    stop = threading.Event()
    stop.set()
    controller = JobGroupController(stop)
    controller.step()
    assert controller._runner is None
    controller.close()


def test_main_registers_starts_and_closes_independent_group_loop():
    stop = threading.Event()
    manager = MagicMock()
    loops = [MagicMock() for _ in range(3)]
    loops[-1].start.side_effect = stop.set
    with (
        patch.object(main, "get_nemo_client"),
        patch.object(main.BackendRegistry, "from_config"),
        patch.object(main, "wait_for_service_ready", return_value=True),
        patch.object(main, "ConcurrencyAdmission"),
        patch.object(main, "JobGroupAdmission"),
        patch.object(main, "SyncEntityClient"),
        patch.object(main, "JobScheduler"),
        patch.object(main, "JobReconciler") as reconciler,
        patch.object(main, "JobGroupController") as groups,
        patch.object(main, "Loop", side_effect=loops) as loop_factory,
        patch.object(main.ControllerManager, "get_instance", return_value=manager),
    ):
        main.run(stop)
    assert [call.args[0] for call in manager.register.call_args_list] == [
        "job_scheduler",
        "job_reconciler",
        "job_groups",
    ]
    assert "job_groups" not in reconciler.call_args.kwargs
    groups.assert_called_once_with(stop)
    group_call = loop_factory.call_args_list[2]
    assert group_call.args[0].sleep_secs == main.jobs_config.group_reconcile_interval_seconds
    assert group_call.kwargs["shutdown_func"] == groups.return_value.close
    for loop in loops:
        loop.start.assert_called_once()
        loop.stop.assert_called_once()
        loop.join.assert_called_once()
