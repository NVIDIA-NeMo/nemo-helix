# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import contextvars
import datetime
import threading
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from nhx.common.auth import WorkloadDelegationEntity
from nhx.common.entities import SYSTEM_WORKSPACE, EntityNotFoundError, SyncEntityClient
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.controllers.backends import JobUpdate
from nhx.core.jobs.controllers.delegation_cleanup import JobDelegationCleanup
from nhx.core.jobs.controllers.reconciler import JobReconciler
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt, HelixJobStorageReclaim, JobStorageTarget

from services.core.jobs.tests.controllers.client_mocks import paginated_response


def _empty_list(**_kwargs):
    return paginated_response([])


def _steps(test_step_active, count: int):
    return [test_step_active.model_copy(update={"name": f"step-{i}", "id": f"step-id-{i}"}) for i in range(count)]


def _registry_returning(backend: MagicMock) -> MagicMock:
    registry = MagicMock()
    registry.get_backend.return_value = backend
    registry.get_all_backends.return_value = []
    return registry


def _backend_registry_running(sync) -> MagicMock:
    backend = MagicMock()
    backend.sync.side_effect = sync
    return _registry_returning(backend)


def _record_status_updates(mock_jobs_client: MagicMock) -> list[str]:
    """Record step names passed to ``update_job_step_status`` with a lock for multi-threaded tests."""
    lock = threading.Lock()
    updated: list[str] = []

    def record(*_args, **kwargs):
        with lock:
            updated.append(kwargs["name"])
        return MagicMock()

    mock_jobs_client.update_job_step_status.side_effect = record
    return updated


def _matches(row, filters: dict) -> bool:
    """Apply the equality and ``$in`` filters the housekeeping passes send."""
    for key, expected in filters.items():
        actual = getattr(row, key, None)
        actual = getattr(actual, "value", actual)
        if isinstance(expected, dict):
            if actual not in expected["$in"]:
                return False
        elif actual != expected:
            return False
    return True


class _SystemEntities:
    """In-memory system entity client for the housekeeping passes.

    Offset pages are read from the rows as they are now, so deleting a row shifts later rows
    backward, as the real store does. Only the entity types the passes touch are modelled.
    Pass it to the reconciler through ``_as_client``.
    """

    def __init__(self, *, grants=(), jobs=(), attempts=None, reclaims=()) -> None:
        self.grants: list[SimpleNamespace] = list(grants)
        self.jobs: list[SimpleNamespace] = list(jobs)
        self.attempts: dict[str, SimpleNamespace] = dict(attempts or {})
        self.reclaims: list[HelixJobStorageReclaim] = list(reclaims)

    def _rows(self, entity_type: type) -> list:
        return {
            WorkloadDelegationEntity: self.grants,
            HelixJob: self.jobs,
            HelixJobStorageReclaim: self.reclaims,
        }.get(entity_type, [])

    def list(self, entity_type, **kwargs):
        filters = kwargs.get("filter_obj") or {}
        matching = [row for row in self._rows(entity_type) if _matches(row, filters)]
        page, page_size = kwargs.get("page", 1), kwargs.get("page_size", 100)
        start = (page - 1) * page_size
        return SimpleNamespace(
            data=matching[start : start + page_size],
            pagination=SimpleNamespace(total_pages=max(1, (len(matching) + page_size - 1) // page_size)),
        )

    def get(self, entity_type, name, *, workspace):
        for row in self._rows(entity_type):
            if row.name == name and row.workspace == workspace:
                return row
        raise EntityNotFoundError(name)

    def get_by_id(self, entity_type, entity_id):
        if entity_type is HelixJobAttempt and entity_id in self.attempts:
            return self.attempts[entity_id]
        for row in self._rows(entity_type):
            if row.id == entity_id:
                return row
        raise EntityNotFoundError(entity_id)

    def update(self, entity):
        rows = self._rows(type(entity))
        rows[:] = [entity if row.id == entity.id else row for row in rows]
        return entity

    def delete_by_id(self, entity_type, entity_id, **_kwargs):
        rows = self._rows(entity_type)
        rows[:] = [row for row in rows if row.id != entity_id]


def _as_client(entities: _SystemEntities) -> SyncEntityClient:
    """The housekeeping passes call only the methods ``_SystemEntities`` implements."""
    return cast(SyncEntityClient, entities)


def _job_grant(i: int) -> SimpleNamespace:
    """A job grant whose attempt is ``attempt-{i}``. Pair it with ``_finished_attempts``."""
    return SimpleNamespace(
        id=f"grant-{i}",
        name=f"grant-{i}",
        workspace=SYSTEM_WORKSPACE,
        db_version=1,
        job_id=f"job-{i}",
        attempt_id=f"attempt-{i}",
        workload_workspace="ws",
        workload_kind="job",
    )


def _finished_attempts(*indexes: int) -> dict[str, SimpleNamespace]:
    return {
        f"attempt-{i}": SimpleNamespace(workspace="ws", job=f"job-{i}", status=HelixJobStatus.COMPLETED)
        for i in indexes
    }


def _deleting_job(job_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=job_id,
        workspace="ws",
        name=job_id,
        parent=None,
        status=HelixJobStatus.DELETION_PENDING,
        platform_spec=SimpleNamespace(steps=[]),
        output_location=None,
        fileset_id=None,
        fileset=None,
        current_attempt_id=None,
        db_version=1,
    )


def _queued_reclaim(job_id: str) -> HelixJobStorageReclaim:
    record = HelixJobStorageReclaim(
        name=HelixJobStorageReclaim.name_for_job(job_id),
        workspace=SYSTEM_WORKSPACE,
        job_id=job_id,
        job_workspace="ws",
        job_name=job_id,
        targets=[JobStorageTarget(provider="cpu", profile="docker")],
    )
    record._id = f"reclaim-{job_id}"
    return record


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


def test_housekeeping_runs_once_per_interval(backend_registry, mock_nemo_client, mock_jobs_client):
    # The first pass revokes the finished grant present at that time. A grant that finishes later
    # waits for the next interval, so it survives the ticks that follow inside the interval.
    entities = _SystemEntities(grants=[_job_grant(0)], attempts=_finished_attempts(0, 1))
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(
        backend_registry,
        mock_nemo_client,
        system_entity_client=_as_client(entities),
        housekeeping_interval_seconds=3600,
    )

    reconciler.step()
    entities.grants.append(_job_grant(1))
    reconciler.step()
    reconciler.step()

    assert [grant.id for grant in entities.grants] == ["grant-1"]


def test_zero_housekeeping_interval_runs_every_tick(backend_registry, mock_nemo_client, mock_jobs_client):
    entities = _SystemEntities(grants=[_job_grant(0)], attempts=_finished_attempts(0, 1))
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(
        backend_registry,
        mock_nemo_client,
        system_entity_client=_as_client(entities),
        housekeeping_interval_seconds=0,
    )

    reconciler.step()
    entities.grants.append(_job_grant(1))
    reconciler.step()

    assert entities.grants == []


def test_storage_reclaim_and_pending_job_cleanup_are_not_throttled_by_housekeeping(mock_nemo_client, mock_jobs_client):
    backend = MagicMock()
    backend.reclaim_persistent_storage.return_value = True
    entities = _SystemEntities()
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(
        _registry_returning(backend),
        mock_nemo_client,
        system_entity_client=_as_client(entities),
        housekeeping_interval_seconds=3600,
    )

    # The first tick starts the housekeeping interval. Work that arrives inside it must still finish.
    reconciler.step()
    entities.jobs.append(_deleting_job("job-deleting"))
    entities.reclaims.append(_queued_reclaim("job-stopped"))
    reconciler.step()

    assert entities.jobs == []
    assert entities.reclaims == []
    backend.reclaim_persistent_storage.assert_called_once_with("ws", "job-stopped", job_id="job-stopped")


def test_housekeeping_due_after_interval_elapses(backend_registry, mock_nemo_client):
    reconciler = JobReconciler(backend_registry, mock_nemo_client, housekeeping_interval_seconds=30)

    # Patch the reconciler's own reference to ``time`` so the global clock is untouched.
    clock = MagicMock()
    clock.monotonic.side_effect = [100.0, 129.9, 130.0]
    with patch("nhx.core.jobs.controllers.reconciler.time", clock):
        assert reconciler._housekeeping_due() is True
        assert reconciler._housekeeping_due() is False
        assert reconciler._housekeeping_due() is True


def test_delegation_sweep_continues_multi_page_scan_without_waiting_for_interval(
    backend_registry, mock_nemo_client, mock_jobs_client
):
    # Two full pages of non-job grants sit ahead of the final partial page. A 1-hour interval
    # must not stall page-to-page progression; all three pages run on consecutive ticks, then wait.
    non_job_grants = [
        SimpleNamespace(id=f"grant-{i}", job_id=None, attempt_id=None, workload_kind=None) for i in range(100)
    ]
    pages = {1: non_job_grants, 2: non_job_grants, 3: non_job_grants[:1]}
    sweep_pages_requested: list[int] = []

    def list_entities(entity_type, **kwargs):
        if entity_type is WorkloadDelegationEntity:
            sweep_pages_requested.append(kwargs["page"])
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

    assert sweep_pages_requested == [1, 2, 3]


def test_delegation_sweep_does_not_skip_rows_after_deleting_earlier_page(
    backend_registry, mock_nemo_client, mock_jobs_client
):
    # 105 finished job grants in an offset-paginated backing list: deleting page 1 shifts the last 5
    # grants onto page 1, so the sweep must re-read page 1 rather than advancing to page 2 and skipping them.
    remaining = [
        SimpleNamespace(
            id=f"grant-{i}",
            name=f"grant-{i}",
            workspace=SYSTEM_WORKSPACE,
            db_version=1,
            job_id=f"job-{i}",
            attempt_id=f"attempt-{i}",
            workload_workspace="ws",
            workload_kind="job",
        )
        for i in range(105)
    ]
    revoked_ids: list[str] = []

    def list_entities(entity_type, **kwargs):
        if entity_type is WorkloadDelegationEntity:
            page = kwargs["page"]
            page_size = kwargs["page_size"]
            start = (page - 1) * page_size
            return SimpleNamespace(data=list(remaining[start : start + page_size]))
        return SimpleNamespace(data=[])

    def get_by_id(entity_type, entity_id):
        if entity_type is HelixJobAttempt:
            idx = entity_id.removeprefix("attempt-")
            return SimpleNamespace(workspace="ws", job=f"job-{idx}", status=HelixJobStatus.COMPLETED)
        if entity_type is WorkloadDelegationEntity:
            return next(g for g in remaining if g.id == entity_id)
        raise AssertionError(f"Unexpected get_by_id({entity_type}, {entity_id})")

    def delete_by_id(entity_type, entity_id, **_kwargs):
        assert entity_type is WorkloadDelegationEntity
        revoked_ids.append(entity_id)
        remaining[:] = [g for g in remaining if g.id != entity_id]

    entities = MagicMock()
    entities.list.side_effect = list_entities
    entities.get_by_id.side_effect = get_by_id
    entities.delete_by_id.side_effect = delete_by_id
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(
        backend_registry, mock_nemo_client, system_entity_client=entities, housekeeping_interval_seconds=3600
    )

    with patch.object(JobReconciler, "_reclaim_queued_storage"):
        reconciler.step()
        reconciler.step()

    assert len(revoked_ids) == 105
    assert remaining == []


def test_pending_job_cleanup_does_not_skip_rows_after_deleting_earlier_page(
    backend_registry, mock_nemo_client, mock_jobs_client
):
    # 105 DELETION_PENDING jobs: deleting page 1 shifts the last 5 jobs onto page 1, so the next tick
    # must re-read page 1 instead of advancing to page 2 and missing them.
    created_at = datetime.datetime.now(datetime.timezone.utc)
    remaining = [
        SimpleNamespace(
            id=f"job-{i}",
            workspace="ws",
            name=f"job-{i}",
            parent=None,
            status=HelixJobStatus.DELETION_PENDING,
            created_at=created_at,
            platform_spec=SimpleNamespace(steps=[]),
            output_location=None,
            fileset_id=None,
            fileset=None,
            current_attempt_id=None,
            db_version=1,
        )
        for i in range(105)
    ]
    deleted_ids: list[str] = []

    def list_entities(entity_type, **kwargs):
        if entity_type is HelixJob:
            page = kwargs["page"]
            page_size = kwargs["page_size"]
            start = (page - 1) * page_size
            return SimpleNamespace(data=list(remaining[start : start + page_size]))
        return SimpleNamespace(data=[], pagination=SimpleNamespace(total_pages=1))

    def get(entity_type, name, *, workspace):
        assert entity_type is HelixJobStorageReclaim
        assert workspace == SYSTEM_WORKSPACE
        raise EntityNotFoundError(name)

    def delete_by_id(entity_type, entity_id, **_kwargs):
        assert entity_type is HelixJob
        deleted_ids.append(entity_id)
        remaining[:] = [j for j in remaining if j.id != entity_id]

    entities = MagicMock()
    entities.list.side_effect = list_entities
    entities.get.side_effect = get
    entities.delete_by_id.side_effect = delete_by_id
    mock_jobs_client.list_steps.side_effect = _empty_list
    reconciler = JobReconciler(
        backend_registry, mock_nemo_client, system_entity_client=entities, housekeeping_interval_seconds=3600
    )

    with patch.object(JobReconciler, "_reclaim_queued_storage"):
        reconciler.step()
        reconciler.step()

    assert len(deleted_ids) == 105
    assert remaining == []


def test_default_mode_syncs_steps_on_the_calling_thread(
    mock_nemo_client, mock_jobs_client, housekeeping_mocks, test_step_active
):
    seen_threads: set[int] = set()
    updated_steps = _record_status_updates(mock_jobs_client)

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
    assert len(updated_steps) == 4


def test_concurrent_mode_syncs_steps_in_parallel(
    mock_nemo_client, mock_jobs_client, housekeeping_mocks, test_step_active
):
    # The barrier only releases once all four syncs are in flight at the same time.
    # A serial loop would break it after the timeout, and the thread assertion would fail.
    barrier = threading.Barrier(4, timeout=10)
    seen_threads: set[int] = set()
    lock = threading.Lock()
    updated_steps = _record_status_updates(mock_jobs_client)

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
    assert len(updated_steps) == 4


def test_concurrent_mode_propagates_contextvars_to_worker_threads(
    mock_nemo_client, mock_jobs_client, housekeeping_mocks, test_step_active
):
    marker: contextvars.ContextVar[str] = contextvars.ContextVar("tick_marker", default="unset")
    barrier = threading.Barrier(4, timeout=10)
    observed: dict[str, str] = {}
    lock = threading.Lock()
    _record_status_updates(mock_jobs_client)

    def sync(step):
        barrier.wait()
        with lock:
            observed[step.id] = marker.get()
        return JobUpdate(status=HelixJobStatus.COMPLETED)

    registry = _backend_registry_running(sync)
    mock_jobs_client.list_steps.side_effect = [
        paginated_response(_steps(test_step_active, 4)),
        paginated_response([]),
        paginated_response([]),
    ]
    reconciler = JobReconciler(registry, mock_nemo_client, max_concurrent_step_syncs=4)

    token = marker.set("reconcile-tick-42")
    try:
        reconciler.step()
    finally:
        marker.reset(token)

    assert observed == {f"step-id-{i}": "reconcile-tick-42" for i in range(4)}


def test_concurrent_mode_isolates_a_failing_step(
    mock_nemo_client, mock_jobs_client, housekeeping_mocks, test_step_active
):
    updated_steps = _record_status_updates(mock_jobs_client)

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

    assert len(updated_steps) == 3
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
    updated_steps = _record_status_updates(mock_jobs_client)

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
    assert len(updated_steps) == 2
