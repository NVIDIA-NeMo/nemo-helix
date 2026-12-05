# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.config import JobsServiceConfig
from nhx.core.jobs.controllers.backends import JobUpdate
from nhx.core.jobs.controllers.delegation_cleanup import JobDelegationCleanup
from nhx.core.jobs.controllers.reconciler import JobReconciler

from services.core.jobs.tests.controllers.client_mocks import paginated_response


def _empty_list(**_kwargs):
    return paginated_response([])


def _steps(test_step_active, count: int):
    return [test_step_active.model_copy(update={"name": f"step-{i}", "id": f"step-id-{i}"}) for i in range(count)]


def _backend_registry_running(sync) -> MagicMock:
    backend = MagicMock()
    backend.sync.side_effect = sync
    registry = MagicMock()
    registry.get_backend.return_value = backend
    registry.get_all_backends.return_value = []
    return registry


@pytest.fixture
def housekeeping_mocks():
    """Replace the housekeeping passes and storage reclaim with mocks so only scheduling is under test."""
    with (
        patch.object(JobReconciler, "_recover_unstarted_reruns") as recover,
        patch.object(JobReconciler, "_cleanup_pending_jobs") as cleanup_pending,
        patch.object(JobReconciler, "_reclaim_queued_storage") as reclaim,
        patch.object(JobDelegationCleanup, "sweep") as sweep,
    ):
        yield SimpleNamespace(recover=recover, cleanup_pending=cleanup_pending, reclaim=reclaim, sweep=sweep)


def test_housekeeping_runs_once_per_interval(backend_registry, mock_nemo_client, mock_jobs_client, housekeeping_mocks):
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(backend_registry, mock_nemo_client, housekeeping_interval_seconds=30)

    reconciler.step()
    reconciler.step()
    reconciler.step()

    assert housekeeping_mocks.recover.call_count == 1
    assert housekeeping_mocks.sweep.call_count == 1
    assert housekeeping_mocks.cleanup_pending.call_count == 1


def test_zero_housekeeping_interval_runs_every_tick(
    backend_registry, mock_nemo_client, mock_jobs_client, housekeeping_mocks
):
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(backend_registry, mock_nemo_client, housekeeping_interval_seconds=0)

    reconciler.step()
    reconciler.step()

    assert housekeeping_mocks.recover.call_count == 2
    assert housekeeping_mocks.sweep.call_count == 2
    assert housekeeping_mocks.cleanup_pending.call_count == 2


def test_storage_reclaim_is_not_throttled_by_housekeeping(
    backend_registry, mock_nemo_client, mock_jobs_client, housekeeping_mocks
):
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(backend_registry, mock_nemo_client, housekeeping_interval_seconds=3600)

    reconciler.step()
    reconciler.step()
    reconciler.step()

    assert housekeeping_mocks.reclaim.call_count == 3
    assert housekeeping_mocks.cleanup_pending.call_count == 1


def test_housekeeping_due_after_interval_elapses(backend_registry, mock_nemo_client):
    reconciler = JobReconciler(backend_registry, mock_nemo_client, housekeeping_interval_seconds=30)

    assert reconciler._housekeeping_due() is True
    assert reconciler._housekeeping_due() is False

    reconciler._last_housekeeping_at = time.monotonic() - 31
    assert reconciler._housekeeping_due() is True


def test_default_mode_syncs_steps_on_the_calling_thread(
    mock_nemo_client, mock_jobs_client, housekeeping_mocks, test_step_active
):
    seen_threads: set[int] = set()

    def sync(step):
        seen_threads.add(threading.get_ident())
        return JobUpdate(status=HelixJobStatus.COMPLETED)

    registry = _backend_registry_running(sync)
    mock_jobs_client.list_steps.side_effect = [
        paginated_response(_steps(test_step_active, 4)),
        paginated_response([]),
        paginated_response([]),
    ]
    reconciler = JobReconciler(registry, mock_nemo_client, max_concurrent_step_syncs=1)

    reconciler.step()

    assert seen_threads == {threading.get_ident()}
    assert mock_jobs_client.update_job_step_status.call_count == 4


def test_concurrent_mode_syncs_steps_in_parallel(
    mock_nemo_client, mock_jobs_client, housekeeping_mocks, test_step_active
):
    # The barrier only releases once all four syncs are in flight at the same time.
    # A serial loop would break it after the timeout, and the thread assertion would fail.
    barrier = threading.Barrier(4, timeout=5)
    seen_threads: set[int] = set()
    lock = threading.Lock()

    def sync(step):
        barrier.wait()
        with lock:
            seen_threads.add(threading.get_ident())
        return JobUpdate(status=HelixJobStatus.COMPLETED)

    registry = _backend_registry_running(sync)
    mock_jobs_client.list_steps.side_effect = [
        paginated_response(_steps(test_step_active, 4)),
        paginated_response([]),
        paginated_response([]),
    ]
    reconciler = JobReconciler(registry, mock_nemo_client, max_concurrent_step_syncs=4)

    reconciler.step()

    assert len(seen_threads) == 4
    assert mock_jobs_client.update_job_step_status.call_count == 4


def test_concurrent_mode_isolates_a_failing_step(
    mock_nemo_client, mock_jobs_client, housekeeping_mocks, test_step_active
):
    def sync(step):
        if step.id == "step-id-0":
            raise RuntimeError("backend unavailable for this step")
        return JobUpdate(status=HelixJobStatus.COMPLETED)

    registry = _backend_registry_running(sync)
    mock_jobs_client.list_steps.side_effect = [
        paginated_response(_steps(test_step_active, 4)),
        paginated_response([]),
        paginated_response([]),
    ]
    reconciler = JobReconciler(registry, mock_nemo_client, max_concurrent_step_syncs=4)

    reconciler.step()

    assert mock_jobs_client.update_job_step_status.call_count == 3
    assert reconciler.is_healthy


def test_jobs_service_config_defaults_keep_serial_reconciliation_with_housekeeping_throttle():
    fields = JobsServiceConfig.model_fields
    assert fields["housekeeping_interval_seconds"].default == 30
    assert fields["max_concurrent_step_syncs"].default == 1
