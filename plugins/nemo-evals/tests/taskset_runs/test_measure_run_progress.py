# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The run-progress measurement script's guards: what it may write on a platform, and what it refuses to run.

The script itself is run by hand against a live platform. These cover the parts that decide whether it leaves
that platform as it found it.
"""

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock

import pytest
from nemo_evals.config import RunControllerConfig
from nemo_evals.taskset_runs.entities import TasksetRunControllerEntity
from nemo_evals.taskset_runs.store import TasksetRunStore
from nemo_helix_plugin.entity_client import NemoEntityConflictError

STARTED = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)
FINISHED = STARTED + timedelta(seconds=7)


@pytest.fixture(scope="module")
def script() -> ModuleType:
    """The script, loaded by path: it sits beside the integration tests and is not an importable module."""
    path = Path(__file__).parents[1] / "integration" / "measure_run_progress.py"
    spec = importlib.util.spec_from_file_location("measure_run_progress", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("records_cycles", [False, True])
async def test_only_a_controller_told_to_writes_the_platforms_cycle_record(script, store, records_cycles):
    """The measurement's controller reads one workspace; the cycle record speaks for every run on the platform."""
    jobs = script.SlowJobs("default", 0.0)
    reconciler = script.controller_over(
        store, "default", {}, jobs, RunControllerConfig(), records_cycles=records_cycles
    )

    await reconciler.reconcile()

    assert (await store.find_controller() is not None) is records_cycles


@pytest.mark.parametrize("found", [False, True])
async def test_the_cycle_record_the_measurements_own_controller_writes_is_undone(script, store, found):
    """As the freshness measurement is wired: the controller is built over the store the block hands out, so
    the cycles it records are the ones undone."""
    if found:
        await store.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=7.5)

    async with script.cycle_record_restored(store) as measured:
        jobs = script.SlowJobs("default", 0.0)
        reconciler = script.controller_over(measured, "default", {}, jobs, RunControllerConfig(), records_cycles=True)
        await reconciler.reconcile()
        written = await store.find_controller()
        assert written is not None and written.cycle_finished_at != FINISHED

    record = await store.find_controller()
    assert (record is not None) is found
    if record is not None:
        assert (record.cycle_finished_at, record.interval_seconds) == (FINISHED, 7.5)


async def test_a_cycle_record_written_meanwhile_is_removed_when_there_was_none(script, store):
    async with script.cycle_record_restored(store):
        await store.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=20.0)
        assert await store.find_controller() is not None

    assert await store.find_controller() is None


async def test_the_cycle_record_found_is_put_back_even_when_the_measurement_fails(script, store):
    await store.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=7.5)

    with pytest.raises(RuntimeError, match="measurement failed"):
        async with script.cycle_record_restored(store):
            later = FINISHED + timedelta(hours=1)
            await store.record_cycle(None, started_at=later, finished_at=later, interval_seconds=20.0)
            raise RuntimeError("measurement failed")

    record = await store.find_controller()
    assert record is not None
    assert (record.cycle_started_at, record.cycle_finished_at, record.interval_seconds) == (STARTED, FINISHED, 7.5)


async def test_a_record_someone_else_wrote_is_left_alone_when_the_measurement_wrote_none(
    script, store, entity_store, files_client
):
    """A controller started on the platform while the measurement ran, and the measurement recorded no cycle:
    there is nothing of its own to undo, whether or not a record was there when it began."""
    other = TasksetRunStore._with_entity_adapter(entity_store, files_client)

    async with script.cycle_record_restored(store):
        await other.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=20.0)
    created = await store.find_controller()
    assert created is not None and created.cycle_finished_at == FINISHED

    later = FINISHED + timedelta(seconds=80)
    async with script.cycle_record_restored(store):
        await other.record_cycle(None, started_at=later, finished_at=later, interval_seconds=20.0)
    newer = await store.find_controller()
    assert newer is not None and newer.cycle_finished_at == later


@pytest.mark.parametrize("found", [False, True])
async def test_a_record_someone_else_wrote_before_the_measurements_first_write_is_left_alone(
    script, store, entity_store, files_client, found
):
    """A real controller records a cycle after the measurement began and before its first write. The
    measurement then writes over that record, but it never owned it: the undo must not remove it or roll it
    back to what was there before the controller wrote."""
    other = TasksetRunStore._with_entity_adapter(entity_store, files_client)
    theirs, measured = FINISHED + timedelta(seconds=80), FINISHED + timedelta(seconds=100)
    if found:
        await other.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=7.5)

    async with script.cycle_record_restored(store):
        await other.record_cycle(None, started_at=theirs, finished_at=theirs, interval_seconds=20.0)
        with pytest.raises(NemoEntityConflictError):  # it is theirs: the measurement does not write to it
            await store.record_cycle(None, started_at=measured, finished_at=measured, interval_seconds=20.0)

    record = await store.find_controller()
    assert record is not None and record.cycle_finished_at == theirs  # not written over, deleted or put back


async def test_a_record_someone_else_wrote_between_two_of_the_measurements_writes_is_left_alone(
    script, store, entity_store, files_client
):
    """The measurement wrote first, then a real controller, then the measurement again: its versioned write
    loses, and the next one, made without a version as a controller does after a conflict, lands on the real
    controller's record. That record was never the measurement's to remove."""
    other = TasksetRunStore._with_entity_adapter(entity_store, files_client)
    theirs, later = FINISHED + timedelta(seconds=80), FINISHED + timedelta(seconds=100)

    async with script.cycle_record_restored(store):
        mine = await store.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=20.0)
        await other.record_cycle(None, started_at=theirs, finished_at=theirs, interval_seconds=20.0)
        with pytest.raises(NemoEntityConflictError):
            await store.record_cycle(mine, started_at=later, finished_at=later, interval_seconds=20.0)
        with pytest.raises(NemoEntityConflictError):  # and from then on it writes nothing more
            await store.record_cycle(None, started_at=later, finished_at=later, interval_seconds=20.0)

    record = await store.find_controller()
    assert record is not None and record.cycle_finished_at == theirs


async def test_a_record_handed_to_the_measurement_by_its_own_controller_is_still_someone_elses(
    script, store, entity_store, files_client
):
    """The measurement began with no record. A real controller then created one, and the measurement's own
    reconciler read it and passed it in as the record it knows. That it was handed the record does not make
    the record its own: the cleanup must leave it."""
    other = TasksetRunStore._with_entity_adapter(entity_store, files_client)
    theirs, measured = FINISHED + timedelta(seconds=80), FINISHED + timedelta(seconds=100)

    async with script.cycle_record_restored(store):
        created = await other.record_cycle(None, started_at=theirs, finished_at=theirs, interval_seconds=20.0)
        with pytest.raises(NemoEntityConflictError):
            await store.record_cycle(created, started_at=measured, finished_at=measured, interval_seconds=20.0)

    record = await store.find_controller()
    assert record is not None and (record.id, record.db_version) == (created.id, created.db_version)
    assert record.cycle_finished_at == theirs


async def test_a_record_created_while_the_measurement_makes_its_first_write_is_not_taken_over(
    script, store, entity_store, files_client, monkeypatch
):
    """There was no record, so the measurement's first write may only create one. A record that appears between
    its check and that write makes the write fail, instead of being updated and then removed as its own."""
    other = TasksetRunStore._with_entity_adapter(entity_store, files_client)
    theirs, measured = FINISHED + timedelta(seconds=80), FINISHED + timedelta(seconds=100)
    create = entity_store.create

    async def created_by_someone_else_first(entity):
        monkeypatch.setattr(entity_store, "create", create)
        await other.record_cycle(None, started_at=theirs, finished_at=theirs, interval_seconds=20.0)
        return await create(entity)

    async with script.cycle_record_restored(store):
        monkeypatch.setattr(entity_store, "create", created_by_someone_else_first)
        with pytest.raises(NemoEntityConflictError):
            await store.record_cycle(None, started_at=measured, finished_at=measured, interval_seconds=20.0)

    record = await store.find_controller()
    assert record is not None and record.cycle_finished_at == theirs


async def test_a_record_created_between_the_measurements_two_reads_survives_whole(
    script, store, entity_store, files_client, monkeypatch
):
    """The measurement sees no record. Before its write reads again, a real controller creates one, naming a
    run that is behind. The measurement's write may only create: it fails, the measurement writes nothing
    more, and the controller's record is there afterwards with its ID, its times and its stale runs."""
    other = TasksetRunStore._with_entity_adapter(entity_store, files_client)
    theirs, measured = FINISHED + timedelta(seconds=80), FINISHED + timedelta(seconds=100)
    behind = {("id-default", "run-behind"): STARTED}
    find_controller = store.find_controller
    created: list[TasksetRunControllerEntity] = []

    async def absent_then_created():
        found = await find_controller()
        if not created:  # right after the measurement saw nothing
            created.append(
                await other.record_cycle(
                    None, started_at=theirs, finished_at=theirs, interval_seconds=20.0, behind=behind
                )
            )
        return found

    async with script.cycle_record_restored(store):
        monkeypatch.setattr(store, "find_controller", absent_then_created)
        with pytest.raises(NemoEntityConflictError):
            await store.record_cycle(None, started_at=measured, finished_at=measured, interval_seconds=20.0)
        monkeypatch.setattr(store, "find_controller", find_controller)
        with pytest.raises(NemoEntityConflictError):  # and it writes nothing more
            await store.record_cycle(None, started_at=measured, finished_at=measured, interval_seconds=20.0)

    record = await store.find_controller()
    assert record is not None and (record.id, record.db_version) == (created[0].id, created[0].db_version)
    assert (record.cycle_started_at, record.cycle_finished_at) == (theirs, theirs)
    assert record.behind == {"id-default": {"run-behind": STARTED}}


async def test_a_record_already_gone_at_the_undo_leaves_the_measurements_own_error(script, store, entity_store):
    """The measurement wrote the record and then failed. If the record is deleted just as the undo runs, the
    error that is reported is still the measurement's."""
    delete_by_id = entity_store.delete_by_id

    async def gone_first(entity_type, entity_id, **kwargs):
        await delete_by_id(entity_type, entity_id)
        return await delete_by_id(entity_type, entity_id, **kwargs)

    with pytest.raises(RuntimeError, match="measurement failed"):
        async with script.cycle_record_restored(store):
            await store.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=20.0)
            entity_store.delete_by_id = gone_first
            raise RuntimeError("measurement failed")

    assert await store.find_controller() is None


async def test_the_measurement_can_tell_another_controller_took_over(script, store, entity_store, files_client):
    """Its reconciler only logs a lost record write, so the measurement asks: it must stop, not poll a record
    another controller keeps fresh for ever."""
    other = TasksetRunStore._with_entity_adapter(entity_store, files_client)

    async with script.cycle_record_restored(store) as measured:
        await measured.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=20.0)
        assert not script.ownership_lost(measured)
        await other.record_cycle(None, started_at=FINISHED, finished_at=FINISHED, interval_seconds=20.0)
        with pytest.raises(NemoEntityConflictError):
            await measured.record_cycle(None, started_at=FINISHED, finished_at=FINISHED, interval_seconds=20.0)
        assert script.ownership_lost(measured)


@pytest.mark.parametrize("measurement_failed", [False, True])
async def test_a_cleanup_that_cant_read_the_record_fails_a_measurement_that_worked(
    script, store, monkeypatch, measurement_failed
):
    """The record the measurement wrote is still there and can't be read to undo it. After a measurement that
    worked, that is the failure to report; after one that failed, its own error is."""
    find_controller = store.find_controller
    expected = "measurement failed" if measurement_failed else "Entity Store timed out"

    with pytest.raises(RuntimeError, match=expected):
        async with script.cycle_record_restored(store):
            await store.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=20.0)
            monkeypatch.setattr(store, "find_controller", AsyncMock(side_effect=RuntimeError("Entity Store timed out")))
            if measurement_failed:
                raise RuntimeError("measurement failed")

    monkeypatch.setattr(store, "find_controller", find_controller)
    assert await store.find_controller() is not None


async def test_a_record_someone_else_wrote_after_the_measurements_last_write_is_left_alone(
    script, store, entity_store, files_client
):
    other = TasksetRunStore._with_entity_adapter(entity_store, files_client)
    later = FINISHED + timedelta(seconds=80)

    async with script.cycle_record_restored(store):
        await store.record_cycle(None, started_at=STARTED, finished_at=FINISHED, interval_seconds=20.0)
        await other.record_cycle(None, started_at=later, finished_at=later, interval_seconds=20.0)

    record = await store.find_controller()
    assert record is not None and record.cycle_finished_at == later


async def test_more_runs_than_one_page_holds_are_refused_before_the_platform_is_touched(script, monkeypatch, capsys):
    """Every poll asks for one page of runs, so a larger seed could never be listed whole."""

    async def touched(base_url: str) -> None:
        raise AssertionError("the platform was read")

    monkeypatch.setattr(script, "check_platform", touched)
    monkeypatch.setattr(sys, "argv", ["measure_run_progress.py", "--base-url", "http://x", "--runs", "20", "101"])

    with pytest.raises(SystemExit) as refused:
        await script.main()

    assert refused.value.code == 2
    assert f"--runs takes at most {script.RUN_PAGE}" in capsys.readouterr().err
