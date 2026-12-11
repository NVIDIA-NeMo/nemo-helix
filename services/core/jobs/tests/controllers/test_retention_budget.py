# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.controllers import reconciler as module
from nhx.core.jobs.controllers.reconciler import JobReconciler


def controller(backend_registry, mock_nemo_client, mock_jobs_client, test_step_error):
    reconciler = JobReconciler(backend_registry, mock_nemo_client)
    steps = [test_step_error.model_copy(update={"id": f"step-{i}"}) for i in range(40)]
    requests = []

    def listing(**kwargs):
        query = kwargs["query_params"]
        requests.append(dict(query))
        number, size = query.get("page", 1), query.get("page_size", 16)
        response = MagicMock()
        response.page.return_value = SimpleNamespace(
            items=steps[(number - 1) * size : number * size],
            metadata={"total_pages": (len(steps) + size - 1) // size},
        )
        response.items.side_effect = AssertionError("retention must not fetch all pages")
        return response

    mock_jobs_client.list_steps.side_effect = listing
    reconciler._reclaim_queued_storage = MagicMock()
    return reconciler, steps, requests


def test_retention_yields_for_cancellation_and_resumes_before_interval(
    backend_registry, mock_nemo_client, mock_jobs_client, test_step_error, monkeypatch
):
    reconciler, steps, requests = controller(backend_registry, mock_nemo_client, mock_jobs_client, test_step_error)
    now = [0.0]
    seen = []

    def retain(step):
        seen.append(step.id)
        now[0] += 2  # one slow operation exhausts this tick, not the whole scan

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    reconciler._retain_step_storage = MagicMock(side_effect=retain)
    reconciler._enforce_storage_retention()
    assert seen == [steps[0].id]
    assert len(requests) == 1 and requests[0]["page_size"] == 16
    # Ordinary next-tick reconciliation runs before the unfinished sweep resumes.
    cancel = steps[0].model_copy(update={"status": HelixJobStatus.CANCELLING})
    reconciler.get_steps_for_reconciliation = MagicMock(return_value=[cancel])
    reconciler._reconcile_step = MagicMock()
    with (
        patch.object(reconciler, "_recover_unstarted_reruns"),
        patch.object(reconciler, "_cleanup_pending_jobs"),
        patch.object(reconciler._delegation_cleanup, "sweep"),
    ):
        reconciler.step()
    reconciler._reconcile_step.assert_called_once_with(cancel)
    assert seen == [steps[0].id, steps[1].id]
    assert len(requests) == 1


def test_retention_one_page_per_tick_and_eventual_fairness_after_delete_insert_failure(
    backend_registry, mock_nemo_client, mock_jobs_client, test_step_error
):
    reconciler, steps, requests = controller(backend_registry, mock_nemo_client, mock_jobs_client, test_step_error)
    seen = []
    failed = {"step-2"}

    def retain(step):
        seen.append(step.id)
        if step.id in failed:
            raise RuntimeError("temporary")

    reconciler._retain_step_storage = MagicMock(side_effect=retain)
    for _ in range(4):
        before = len(requests)
        reconciler._enforce_storage_retention()
        assert len(requests) - before <= 1
    assert len(seen) == 16
    # Removing early rows shifts offsets. Any skipped rows are revisited in the
    # next finite scan; failure never pins an offset or prevents later work.
    del steps[:4]
    steps.append(test_step_error.model_copy(update={"id": "new-step"}))
    for _ in range(15):
        reconciler._enforce_storage_retention()
    assert "new-step" in seen
    failed.clear()
    reconciler._last_retention_at = None
    for _ in range(15):
        reconciler._enforce_storage_retention()
    assert {s.id for s in steps} <= set(seen)


def test_retention_revisits_failed_and_unexpired_rows_despite_continuous_arrivals(
    backend_registry, mock_nemo_client, mock_jobs_client, test_step_error, monkeypatch
):
    reconciler, steps, requests = controller(backend_registry, mock_nemo_client, mock_jobs_client, test_step_error)
    now = [0.0]
    seen = []
    completed = set()
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def retain(step):
        seen.append(step.id)
        if step.id == "step-0" and now[0] < 10:
            raise RuntimeError("temporary failure")
        if step.id == "step-1" and now[0] < 10:
            return  # still inside its retention TTL
        completed.add(step.id)

    reconciler._retain_step_storage = MagicMock(side_effect=retain)
    for tick in range(30):
        now[0] = tick * (reconciler._storage_config.retention_interval_seconds + 1)
        before_fetch, before_work = len(requests), len(seen)
        reconciler._enforce_storage_retention()
        assert len(requests) - before_fetch <= 1
        assert len(seen) - before_work <= 4
        # More arrivals than this tick can process: a moving page endpoint never ends.
        steps.extend(test_step_error.model_copy(update={"id": f"arrival-{tick}-{i}"}) for i in range(16))
        if tick == 3:
            del steps[2:6]  # a shift skips original rows at the next page boundary
    assert {"step-0", "step-1", "step-16", "step-17"} <= completed
    assert seen.count("step-0") >= 2 and seen.count("step-1") >= 2
    assert [query["page"] for query in requests[:4]] == [1, 2, 3, 1]


def test_retention_stop_preserves_pending_page(backend_registry, mock_nemo_client, mock_jobs_client, test_step_error):
    import threading

    reconciler, steps, requests = controller(backend_registry, mock_nemo_client, mock_jobs_client, test_step_error)
    stop = threading.Event()
    reconciler._stop_signal = stop
    reconciler._retain_step_storage = MagicMock(side_effect=lambda _: stop.set())
    reconciler._enforce_storage_retention()
    assert reconciler._retain_step_storage.call_count == 1
    assert len(reconciler._retention_pending) == 15
    reconciler._enforce_storage_retention()
    assert len(requests) == 1


def test_retention_fetch_failure_retries_next_tick(backend_registry, mock_nemo_client, mock_jobs_client):
    from nemo_helix_plugin.client.errors import NemoClientError

    reconciler = JobReconciler(backend_registry, mock_nemo_client)
    reconciler._reclaim_queued_storage = MagicMock()
    mock_jobs_client.list_steps.side_effect = NemoClientError("unavailable")
    reconciler._enforce_storage_retention()
    reconciler._enforce_storage_retention()
    assert mock_jobs_client.list_steps.call_count == 2
