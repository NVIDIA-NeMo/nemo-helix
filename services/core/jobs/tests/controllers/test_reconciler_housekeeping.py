# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from kubernetes import client
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.config import JobsServiceConfig
from nhx.core.jobs.controllers.backends import JobUpdate
from nhx.core.jobs.controllers.backends.kubernetes import common as k8s_common
from nhx.core.jobs.controllers.delegation_cleanup import JobDelegationCleanup
from nhx.core.jobs.controllers.reconciler import JobReconciler
from nhx.core.jobs.entities import HelixJob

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


def test_unfinished_scans_continue_on_ticks_between_intervals(
    backend_registry, mock_nemo_client, mock_jobs_client, housekeeping_mocks
):
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(backend_registry, mock_nemo_client, housekeeping_interval_seconds=3600)
    reconciler.step()
    for mock in (housekeeping_mocks.recover, housekeeping_mocks.sweep, housekeeping_mocks.cleanup_pending):
        mock.reset_mock()

    # Each scan stopped partway, as it does after reading a full page.
    reconciler._unstarted_rerun_page = 2
    reconciler._pending_job_page = 2
    reconciler._delegation_cleanup._page = 2
    reconciler.step()

    assert housekeeping_mocks.recover.call_count == 1
    assert housekeeping_mocks.sweep.call_count == 1
    assert housekeeping_mocks.cleanup_pending.call_count == 1


def test_only_the_unfinished_scan_continues_between_intervals(
    backend_registry, mock_nemo_client, mock_jobs_client, housekeeping_mocks
):
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(backend_registry, mock_nemo_client, housekeeping_interval_seconds=3600)
    reconciler.step()
    for mock in (housekeeping_mocks.recover, housekeeping_mocks.sweep, housekeeping_mocks.cleanup_pending):
        mock.reset_mock()

    reconciler._pending_job_page = 3
    reconciler.step()

    assert housekeeping_mocks.cleanup_pending.call_count == 1
    assert housekeeping_mocks.recover.call_count == 0
    assert housekeeping_mocks.sweep.call_count == 0


def test_pending_job_scan_reaches_later_pages_without_waiting_for_the_interval(
    backend_registry, mock_nemo_client, mock_jobs_client
):
    # Two full pages of fresh creations sit ahead of the last page. A real interval of an hour must not
    # make the scan take an hour per page.
    created_at = datetime.datetime.now(datetime.timezone.utc)
    fresh = [
        SimpleNamespace(id=f"job-{i}", status=HelixJobStatus.CREATION_PENDING, created_at=created_at)
        for i in range(100)
    ]
    pages = {1: fresh, 2: fresh, 3: fresh[:1]}
    job_pages_requested: list[int] = []

    def list_entities(entity_type, **kwargs):
        if entity_type is HelixJob:
            job_pages_requested.append(kwargs["page"])
            return SimpleNamespace(data=pages[kwargs["page"]])
        return SimpleNamespace(data=[])

    entities = MagicMock()
    entities.list.side_effect = list_entities
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(
        backend_registry, mock_nemo_client, system_entity_client=entities, housekeeping_interval_seconds=3600
    )

    with patch.object(JobReconciler, "_reclaim_queued_storage"):
        for _ in range(5):
            reconciler.step()

    # The scan covers all three pages on consecutive ticks, then waits out the interval before starting again.
    assert job_pages_requested == [1, 2, 3]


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


def test_get_steps_for_reconciliation_deduplicates_by_step_id_keeping_latest_snapshot(
    mock_nemo_client, mock_jobs_client, housekeeping_mocks, test_step_active
):
    stale_dup = test_step_active.model_copy(update={"id": "step-dup", "name": "dup", "status": HelixJobStatus.PENDING})
    other = test_step_active.model_copy(update={"id": "step-other", "name": "other", "status": HelixJobStatus.ACTIVE})
    fresh_dup = test_step_active.model_copy(update={"id": "step-dup", "name": "dup", "status": HelixJobStatus.ACTIVE})
    terminal_dup = test_step_active.model_copy(
        update={
            "id": "step-other",
            "name": "other",
            "status": HelixJobStatus.CANCELLED,
            "status_details": {"task_cleanup_pending": True},
        }
    )

    synced_steps: list[tuple[str, HelixJobStatus]] = []
    lock = threading.Lock()

    def sync(step):
        with lock:
            synced_steps.append((step.id, step.status))
        return JobUpdate(status=HelixJobStatus.COMPLETED)

    registry = _backend_registry_running(sync)
    mock_jobs_client.list_steps.side_effect = [
        paginated_response([stale_dup, other, fresh_dup]),
        paginated_response([terminal_dup]),
        paginated_response([]),
    ]
    reconciler = JobReconciler(registry, mock_nemo_client, max_concurrent_step_syncs=4)

    reconciler.step()

    # step-dup was returned twice in the active listing; only its newer ACTIVE snapshot is synced once.
    # step-other transitioned to CANCELLED in the cleanup listing, so its newer terminal snapshot wins
    # and skips backend.sync() in favor of terminal status projection.
    assert synced_steps == [("step-dup", HelixJobStatus.ACTIVE)]
    assert mock_jobs_client.update_job_step_status.call_count == 2


def test_kubernetes_connection_pool_floor_raises_small_default_without_shrinking_larger_pool(monkeypatch):
    original_default = client.Configuration.get_default_copy()
    monkeypatch.setattr(k8s_common, "_load_kubernetes_config_once", False)
    monkeypatch.setattr(
        k8s_common,
        "_min_kubernetes_connection_pool_maxsize",
        k8s_common._DEFAULT_MIN_KUBERNETES_CONNECTION_POOL_MAXSIZE,
    )
    monkeypatch.setattr(k8s_common, "load_incluster_config", lambda: None)
    try:
        small_cfg = client.Configuration()
        small_cfg.connection_pool_maxsize = 5
        client.Configuration.set_default(small_cfg)

        k8s_common.set_min_kubernetes_connection_pool_size(24)
        k8s_common.load_kubernetes_config()
        assert client.Configuration.get_default_copy().connection_pool_maxsize == 24

        large_cfg = client.Configuration()
        large_cfg.connection_pool_maxsize = 64
        client.Configuration.set_default(large_cfg)

        k8s_common.load_kubernetes_config()
        assert client.Configuration.get_default_copy().connection_pool_maxsize == 64
    finally:
        client.Configuration.set_default(original_default)


def test_jobs_service_config_defaults_keep_serial_reconciliation_with_internal_concurrency_knob():
    fields = JobsServiceConfig.model_fields
    assert fields["housekeeping_interval_seconds"].default == 30
    assert fields["max_concurrent_step_syncs"].default == 1
    assert fields["max_concurrent_step_syncs"].json_schema_extra == {"exclude_from_docs": True}
