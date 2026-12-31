# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The job-runtime routes a build Job reads and writes its record through: who is admitted and what a write may change.

Over the real routes and an in-memory store, for task-image builds and agent layers alike.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from nemo_evals.agent_layers.models import AgentLayerEntity, AgentLayerRequest, layer_entity_name
from nemo_evals.agent_layers.runner import AgentLayerBuildSpec
from nemo_evals.api.v2 import job_runtime as job_runtime_routes
from nemo_evals.entities import TaskEntity
from nemo_evals.image_builds.models import TaskImageBuildEntity, build_entity_name
from nemo_evals.image_builds.runner import TaskImageBuildSpec
from nemo_evals.job_grants import AgentLayerBuildGrant, TaskImageBuildGrant, encode
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.entities import EntityConflictError

Record = TaskImageBuildEntity | AgentLayerEntity

_RUNTIME = "/apis/evals/v2/workspaces/default/job-runtime/tasks/sort-task/revisions"
_AGENT_KEY = "b" * 24


@dataclass(frozen=True)
class _Kind:
    """One kind of build record and the job-runtime route for it."""

    name: str
    entity: type[Record]
    record_name: Callable[[str, int], str]
    path: Callable[[str, int], str]
    spec: Callable[[str, int], TaskImageBuildSpec | AgentLayerBuildSpec]
    grant: Callable[[str, int, str], dict[str, Any]]
    progress_field: str
    empty_progress: Any

    def body(self, record: Record, **changes: Any) -> dict[str, Any]:
        return {
            "id": record.id,
            "db_version": record.db_version,
            "status": "running",
            self.progress_field: self.empty_progress,
            "error": None,
            **changes,
        }


def _build_spec(digest: str, attempt: int) -> TaskImageBuildSpec:
    return TaskImageBuildSpec(workspace="default", task="sort-task", revision_digest=digest, attempt=attempt)


def _layer_spec(digest: str, attempt: int) -> AgentLayerBuildSpec:
    return AgentLayerBuildSpec(
        workspace="default", task="sort-task", revision_digest=digest, agent_key=_AGENT_KEY, attempt=attempt
    )


_BUILD = _Kind(
    name="build",
    entity=TaskImageBuildEntity,
    record_name=build_entity_name,
    path=lambda digest, attempt: f"{_RUNTIME}/{digest}/image-builds/{attempt}",
    spec=_build_spec,
    grant=lambda digest, attempt, record_id: encode(
        TaskImageBuildGrant.for_spec(_build_spec(digest, attempt), record_id)
    ),
    progress_field="images",
    empty_progress=[],
)
_LAYER = _Kind(
    name="layer",
    entity=AgentLayerEntity,
    record_name=lambda digest, attempt: layer_entity_name(digest, _AGENT_KEY, attempt),
    path=lambda digest, attempt: f"{_RUNTIME}/{digest}/agent-layers/{_AGENT_KEY}/{attempt}",
    spec=_layer_spec,
    grant=lambda digest, attempt, record_id: encode(
        AgentLayerBuildGrant.for_spec(_layer_spec(digest, attempt), record_id)
    ),
    progress_field="image",
    empty_progress=None,
)
_KINDS = pytest.mark.parametrize("kind", [_BUILD, _LAYER], ids=lambda kind: kind.name)


async def _create(entity_store, kind: _Kind, digest: str, *, attempt: int = 1, status: str = "pending") -> Record:
    head = await entity_store.get(TaskEntity, name="sort-task", workspace="default")
    common: dict[str, Any] = {
        "name": kind.record_name(digest, attempt),
        "workspace": "default",
        "task": "default/sort-task",
        "revision_digest": digest,
        "attempt": attempt,
        "status": status,
        "job": f"{kind.name}-job-{attempt}",
    }
    if kind is _BUILD:
        record = TaskImageBuildEntity(**common)
    else:
        record = AgentLayerEntity(**common, agent_key=_AGENT_KEY, agent=AgentLayerRequest(name="claude-code"))
    record._parent = head.id
    return await entity_store.create(record)


async def _recreate_task(entity_store, store_task, kind: _Kind, digest: str) -> Record:
    """Delete the task and store it again: attempt numbering restarts at 1, under a new record ID."""
    head = await entity_store.get(TaskEntity, name="sort-task", workspace="default")
    for key in [key for key in entity_store.entities if key[3] == head.id or key[2] == "sort-task"]:
        del entity_store.entities[key]
    assert await store_task(config={}) == digest
    return await _create(entity_store, kind, digest)


# --- reading -------------------------------------------------------------------------------------------------------


@_KINDS
async def test_a_job_reads_its_record_and_the_revision_it_builds(job_runtime, entity_store, store_task, kind) -> None:
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)

    response = await job_runtime.http.get(kind.path(digest, 1))

    assert response.status_code == 200
    body = response.json()
    stored = body["build" if kind is _BUILD else "layer"]
    assert (stored["id"], stored["db_version"]) == (record.id, record.db_version)
    assert body["revision"]["spec"]["kind"] == "harbor"


async def test_a_non_harbor_revision_comes_back_as_stored_for_the_runner_to_fail(
    job_runtime, entity_store, store_task
) -> None:
    digest = await store_task(harbor=False)
    await _create(entity_store, _BUILD, digest)

    response = await job_runtime.http.get(_BUILD.path(digest, 1))

    assert response.status_code == 200
    assert response.json()["revision"]["spec"]["kind"] == "evaluator"


@pytest.mark.parametrize(
    ("unreadable", "why"),
    [
        ("missing", "no revision with digest"),
        ("modified", "does not match its recorded digest"),
    ],
)
async def test_a_layer_whose_revision_cant_be_used_comes_back_with_why_for_the_runner_to_fail(
    job_runtime, entity_store, store_task, unreadable: str, why: str, modify_revision
) -> None:
    digest = await store_task(config={})
    if unreadable == "missing":
        digest = "c" * 64
    else:
        await modify_revision(digest)
    layer = await _create(entity_store, _LAYER, digest)

    response = await job_runtime.http.get(_LAYER.path(digest, 1))

    assert response.status_code == 200
    body = response.json()
    assert (body["layer"]["id"], body["layer"]["db_version"]) == (layer.id, layer.db_version)
    assert why in body["revision"]


async def test_an_outage_reading_a_layers_revision_is_returned_for_the_job_to_fail_the_layer(
    job_runtime, entity_store, store_task, monkeypatch, stored
) -> None:
    """An outage that outlasted the Entity Store client's retries: the Job gets the layer and why, not a 503 it can't
    record, which would leave the layer pending until runs stop waiting for it."""
    digest = await store_task(config={})
    await _create(entity_store, _LAYER, digest)

    async def timed_out(*args, **kwargs):
        raise httpx.ReadTimeout("Entity Store timed out")

    monkeypatch.setattr(job_runtime_routes, "get_revision", timed_out)

    response = await job_runtime.http.get(_LAYER.path(digest, 1))

    assert response.status_code == 200
    assert response.json()["revision"] == "Entity Store timed out"


async def test_a_layers_revision_read_that_hangs_is_returned_before_the_job_gives_up(
    job_runtime, entity_store, store_task, monkeypatch
) -> None:
    """A read that never answers must not outlast the Job's own request: the Job gets the layer and why."""
    digest = await store_task(config={})
    await _create(entity_store, _LAYER, digest)

    async def hangs(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(job_runtime_routes, "get_revision", hangs)
    monkeypatch.setattr(job_runtime_routes, "LAYER_LOAD_SECONDS", 0.05)

    response = await job_runtime.http.get(_LAYER.path(digest, 1))

    assert response.status_code == 200
    assert response.json()["revision"] == "the task revision wasn't read within 0.05 s of the request"


async def test_slow_reads_before_a_revision_read_that_hangs_count_toward_the_layers_deadline(
    job_runtime, entity_store, store_task, monkeypatch
) -> None:
    """Before, the revision read got its own full budget after the task and layer reads, so slow reads followed by a
    hang answered after the Job had given up, and the layer stayed pending."""
    digest = await store_task(config={})
    await _create(entity_store, _LAYER, digest)
    budget = 0.25
    read_layer = job_runtime_routes._layer
    loop = asyncio.get_running_loop()
    started = 0.0
    deadlines: list[float] = []
    timeout_at = asyncio.timeout_at

    def record_deadline(when: float) -> asyncio.Timeout:
        deadlines.append(when)
        return timeout_at(when)

    async def slow_layer(*args, **kwargs):
        nonlocal started
        started = loop.time()
        await asyncio.sleep(budget)  # uses up the whole budget
        return await read_layer(*args, **kwargs)

    async def hangs(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(job_runtime_routes, "_layer", slow_layer)
    monkeypatch.setattr(job_runtime_routes, "get_revision", hangs)
    monkeypatch.setattr(job_runtime_routes, "LAYER_LOAD_SECONDS", budget)
    monkeypatch.setattr(
        job_runtime_routes,
        "asyncio",
        SimpleNamespace(get_running_loop=asyncio.get_running_loop, timeout_at=record_deadline),
    )

    response = await job_runtime.http.get(_LAYER.path(digest, 1))

    assert len(deadlines) == 1
    assert deadlines[0] <= started + budget  # the deadline must be set before the slow layer read
    assert response.status_code == 200
    assert response.json()["revision"] == f"the task revision wasn't read within {budget:g} s of the request"


@_KINDS
async def test_an_admitted_job_whose_record_is_missing_gets_404(job_runtime, store_task, kind) -> None:
    digest = await store_task(config={})

    assert (await job_runtime.http.get(kind.path(digest, 1))).status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        f"{_RUNTIME}/{'A' * 64}/image-builds/1",  # not lowercase hex
        f"{_RUNTIME}/{'a' * 63}/image-builds/1",
        f"{_RUNTIME}/{'a' * 64}/image-builds/0",
        f"{_RUNTIME}/{'a' * 64}/agent-layers/{'b' * 23}/1",
        f"{_RUNTIME}/{'a' * 64}/agent-layers/{'B' * 24}/1",
        "/apis/evals/v2/workspaces/default/job-runtime/tasks/sort%20task/revisions/" + "a" * 64 + "/image-builds/1",
    ],
)
async def test_a_malformed_path_is_rejected_before_any_read(job_runtime, entity_store, path: str) -> None:
    reads: list[str] = []
    entity_store.get = _recording(reads, entity_store.get)

    response = await job_runtime.http.get(path)

    assert response.status_code == 422
    assert reads == []


# --- admission -----------------------------------------------------------------------------------------------------


@_KINDS
async def test_the_jobs_grant_admits_it_to_its_record(job_runtime, entity_store, store_task, kind) -> None:
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)
    job_runtime.auth.as_workload(kind.grant(digest, 1, record.id))

    assert (await job_runtime.http.get(kind.path(digest, 1))).status_code == 200
    response = await job_runtime.http.put(kind.path(digest, 1), json=kind.body(record))
    assert response.status_code == 200


@_KINDS
@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_a_job_without_its_grant_is_refused_before_any_read(
    job_runtime, entity_store, store_task, kind, method: str
) -> None:
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)
    other = _LAYER if kind is _BUILD else _BUILD
    reads: list[str] = []
    entity_store.get = _recording(reads, entity_store.get)

    for grant in (None, other.grant(digest, 1, record.id), kind.grant(digest, 2, record.id)):
        job_runtime.auth.as_workload(grant)
        response = await job_runtime.http.request(method, kind.path(digest, 1), json=kind.body(record))
        assert response.status_code == 403

    assert reads == []


@_KINDS
@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_trusted_headers_under_exchange_are_refused_before_any_read(
    job_runtime, entity_store, store_task, job_auth, kind, method: str
) -> None:
    """Exchange-off worker headers, under exchange: middleware refuses them first; the route does not rely on it."""
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)
    reads: list[str] = []
    entity_store.get = _recording(reads, entity_store.get)
    job_runtime.auth = job_auth("service:evals", "user:alice", enabled=True, exchange=True)

    response = await job_runtime.http.request(method, kind.path(digest, 1), json=kind.body(record))

    assert response.status_code == 403
    assert reads == []


@_KINDS
async def test_a_grant_for_a_record_since_replaced_is_refused(
    job_runtime, entity_store, store_task, kind, stored
) -> None:
    """The task was deleted and stored again: the old Job's grant names the old record, at the same route."""
    digest = await store_task(config={})
    old = await _create(entity_store, kind, digest)
    new = await _recreate_task(entity_store, store_task, kind, digest)
    assert new.id != old.id
    job_runtime.auth.as_workload(kind.grant(digest, 1, old.id))

    assert (await job_runtime.http.get(kind.path(digest, 1))).status_code == 403
    response = await job_runtime.http.put(kind.path(digest, 1), json=kind.body(new))
    assert response.status_code == 403
    assert (await stored(kind.spec(digest, 1))).status == "pending"


@pytest.mark.parametrize(
    ("bound_to", "token_names", "expected"),
    [
        ("job-uid-1", "job-uid-1", 200),
        (None, "job-uid-1", 409),
        ("job-uid-2", "job-uid-1", 403),
        # A subprocess Job's token names no Job: the grant's record ID alone binds the record.
        (None, None, 200),
    ],
    ids=["bound-to-the-caller", "binding-pending", "bound-to-another-job", "token-names-no-job"],
)
@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_a_jobs_token_must_name_the_job_its_build_is_bound_to(
    job_runtime, entity_store, store_task, stored, bound_to, token_names, expected: int, method: str
) -> None:
    digest = await store_task(config={})
    record = await _create(entity_store, _BUILD, digest)
    assert isinstance(record, TaskImageBuildEntity)
    if bound_to is not None:
        record.job_id = bound_to
        record = await entity_store.update(record)
    job_runtime.auth.as_workload(_BUILD.grant(digest, 1, record.id))
    job_runtime.auth.workload_job_id = token_names

    if method == "GET":
        response = await job_runtime.http.get(_BUILD.path(digest, 1))
    else:
        response = await job_runtime.http.put(_BUILD.path(digest, 1), json=_BUILD.body(record))

    assert response.status_code == expected
    if expected == 409:
        assert response.json()["detail"]["code"] == "task_image_build_binding_pending"
    if expected != 200 or method == "GET":
        assert (await stored(_BUILD.spec(digest, 1))).status == "pending"


@_KINDS
async def test_the_entity_store_refusing_the_submitter_refuses_the_job(job_runtime, entity_store, store_task, kind):
    """Evals reads as the submitter, so a submitter without workspace access gets the Entity Store's 403."""
    digest = await store_task(config={})
    await _create(entity_store, kind, digest)

    async def refuse(*args, **kwargs):
        raise PermissionDeniedError(httpx.Response(403, json={"detail": "Not allowed to read entities"}))

    entity_store.get = refuse

    assert (await job_runtime.http.get(kind.path(digest, 1))).status_code == 403


# --- writing -------------------------------------------------------------------------------------------------------


@_KINDS
async def test_a_write_at_the_version_read_is_recorded(job_runtime, entity_store, store_task, kind, stored) -> None:
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)

    response = await job_runtime.http.put(kind.path(digest, 1), json=kind.body(record))

    assert response.status_code == 200
    now = await stored(kind.spec(digest, 1))
    assert now.status == "running"
    assert now.db_version == record.db_version + 1
    assert response.json()["db_version"] == now.db_version


@_KINDS
async def test_a_late_write_cannot_undo_a_newer_one(job_runtime, entity_store, store_task, kind, stored) -> None:
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)
    newer = await stored(kind.spec(digest, 1))
    newer.status = "failed"
    newer.error = "task-builder job ended without a result"
    await entity_store.update(newer)

    response = await job_runtime.http.put(kind.path(digest, 1), json=kind.body(record, status="ready"))

    assert response.status_code == 409
    assert response.headers["x-should-retry"] == "false"
    now = await stored(kind.spec(digest, 1))
    assert (now.status, now.error) == ("failed", "task-builder job ended without a result")


@_KINDS
async def test_a_write_naming_another_record_is_refused(job_runtime, entity_store, store_task, kind, stored) -> None:
    """Auth or exchange off there's no grant: the ID the Job kept from its first read stops a write to a new record.

    The recreated record is at the same version as the old one, so the version alone wouldn't.
    """
    digest = await store_task(config={})
    old = await _create(entity_store, kind, digest)
    new = await _recreate_task(entity_store, store_task, kind, digest)
    assert new.db_version == old.db_version

    response = await job_runtime.http.put(kind.path(digest, 1), json=kind.body(old))

    assert response.status_code == 409
    assert response.headers["x-should-retry"] == "false"
    assert (await stored(kind.spec(digest, 1))).status == "pending"


@_KINDS
@pytest.mark.parametrize("final", ["ready", "failed"])
async def test_a_final_record_is_never_rewritten(
    job_runtime, entity_store, store_task, kind, final: str, stored
) -> None:
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest, status=final)

    response = await job_runtime.http.put(kind.path(digest, 1), json=kind.body(record))

    assert response.status_code == 409
    assert response.headers["x-should-retry"] == "false"
    assert (await stored(kind.spec(digest, 1))).status == final


@_KINDS
async def test_a_write_sent_again_after_it_committed_returns_the_record(
    job_runtime, entity_store, store_task, kind
) -> None:
    """The Job's client retries a PUT whose response was lost; the record it made final is returned, not a 409."""
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)
    body = kind.body(record, status="ready")
    first = await job_runtime.http.put(kind.path(digest, 1), json=body)

    again = await job_runtime.http.put(kind.path(digest, 1), json=body)

    assert (first.status_code, again.status_code) == (200, 200)
    assert again.json() == first.json()


@_KINDS
async def test_a_retry_after_another_writer_changed_the_record_is_refused(
    job_runtime, entity_store, store_task, kind, stored
) -> None:
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)
    body = kind.body(record)
    assert (await job_runtime.http.put(kind.path(digest, 1), json=body)).status_code == 200
    newer = await stored(kind.spec(digest, 1))
    newer.error = "noted by another writer"
    await entity_store.update(newer)

    response = await job_runtime.http.put(kind.path(digest, 1), json=body)
    assert response.status_code == 409
    assert response.headers["x-should-retry"] == "false"


@_KINDS
async def test_evals_retrying_a_write_the_entity_store_committed_returns_the_record(
    job_runtime, entity_store, store_task, kind
) -> None:
    """Evals' own Entity Store client resends an update whose response was lost; the store answers 409."""
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)
    update = entity_store.update

    async def commit_then_conflict(entity, **kwargs):
        await update(entity, **kwargs)
        raise EntityConflictError("stale update")

    entity_store.update = commit_then_conflict

    response = await job_runtime.http.put(kind.path(digest, 1), json=kind.body(record, status="ready"))

    assert response.status_code == 200
    assert response.json()["status"] == "ready"


@_KINDS
async def test_a_real_conflict_in_the_entity_store_is_a_409(job_runtime, entity_store, store_task, kind) -> None:
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)

    async def conflict(entity, **kwargs):
        raise EntityConflictError("stale update")

    entity_store.update = conflict

    response = await job_runtime.http.put(kind.path(digest, 1), json=kind.body(record))

    assert response.status_code == 409
    assert response.headers["x-should-retry"] == "false"


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    [
        (_BUILD, "job", "someone-elses-job"),
        (_BUILD, "allowed_registries", ["evil.example"]),
        (_LAYER, "job", "someone-elses-job"),
        (_LAYER, "expires_at", None),
    ],
    ids=lambda value: value.name if isinstance(value, _Kind) else None,
)
async def test_a_write_cant_change_fields_outside_its_progress(
    job_runtime, entity_store, store_task, kind: _Kind, field: str, value, stored
) -> None:
    digest = await store_task(config={})
    record = await _create(entity_store, kind, digest)

    response = await job_runtime.http.put(kind.path(digest, 1), json=kind.body(record, **{field: value}))

    assert response.status_code == 422
    assert {error["type"] for error in response.json()["detail"]} == {"extra_forbidden"}
    assert (await stored(kind.spec(digest, 1))).db_version == record.db_version


async def test_a_write_without_the_record_it_read_is_rejected(job_runtime, entity_store, store_task) -> None:
    digest = await store_task(config={})
    await _create(entity_store, _BUILD, digest)

    response = await job_runtime.http.put(_BUILD.path(digest, 1), json={"status": "running", "images": []})

    assert response.status_code == 422
    assert {error["loc"][-1] for error in response.json()["detail"]} == {"id", "db_version"}


def _recording(reads: list[str], get):
    async def recording(entity_type, *args, **kwargs):
        reads.append(entity_type.__name__)
        return await get(entity_type, *args, **kwargs)

    return recording
