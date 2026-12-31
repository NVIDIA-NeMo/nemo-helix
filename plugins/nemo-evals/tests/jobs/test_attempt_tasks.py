# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Agent-evaluate step configs leave their tasks on the job attempt, and workers read them back."""

import asyncio
import hashlib
import importlib.util
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from nemo_evals.jobs import agent_compiler
from nemo_evals.jobs import agent_evaluate as agent_evaluate_module
from nemo_evals.jobs import attempt_tasks as attempt_tasks_module
from nemo_evals.jobs.agent_compiler import compile_agent_eval_job
from nemo_evals.jobs.agent_evaluate import AgentEvalJob, AsyncAgentEvalJob
from nemo_evals.jobs.agent_spec import AgentEvalOutputSpec, AgentEvalSpec, FrozenTasksRef
from nemo_evals.jobs.attempt_tasks import (
    FROZEN_TASKS_PATH,
    TASK_SERVICE_NAME,
    TASKS_DIGEST_KEY,
    TASKS_FROM_ATTEMPT,
    TASKS_FROM_KEY,
    AttemptTasksError,
    discard_frozen_tasks_file,
    freeze_tasks_in_file,
    frozen_tasks_bytes,
    frozen_tasks_digest,
    load_attempt_tasks,
    step_config_without_tasks,
)
from nemo_evals.jobs.harbor_task_dispatch import HarborTaskAgentEvalJob, HarborTaskDispatchJob
from nemo_evals.jobs.harbor_task_spec import (
    HarborTaskJobSpec,
    PreparedHarborEnvironment,
    PreparedImage,
    build_task_job_input,
)
from nemo_evals.sdk.job_resources import AgentEvaluatorJob
from nemo_evals.taskset_runs.plan_storage import (
    PlanStorageError,
    PlanStoragePermissionDeniedError,
    StoredPlan,
)
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.jobs.types import HelixJobAttemptResponse, HelixJobSpec, HelixJobStatus, StoredJobSpec
from nhx.core.entities.initialize import _find_alembic_ini
from nhx_evals_sdk.agent_eval.results import AgentEvalResult, AgentEvalSummary
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial, AgentEvalTrialStatus, AgentOutput

BASE = "http://platform.test"
JOB = "eval-job"
ATTEMPT = "attempt-1"


@pytest.fixture
def task_spec(harbor_plan, harbor_run) -> HarborTaskJobSpec:
    agent = PreparedImage(image_ref="registry.invalid/agent@sha256:" + "a" * 64, preparation_key="ka")
    environment = PreparedHarborEnvironment(task_revision_digest="r", archive_digest="d", agent=agent)
    return build_task_job_input(harbor_plan, harbor_run, 1, environment)


def _ctx(*, job_id: str | None = JOB, attempt_id: str | None = ATTEMPT) -> JobContext:
    ctx = MagicMock(spec=JobContext)
    ctx.workspace = "default"
    ctx.job_id = job_id
    ctx.attempt_id = attempt_id
    return ctx


def _compiled(spec: AgentEvalSpec) -> HelixJobSpec:
    return HelixJobSpec.model_validate(compile_agent_eval_job(spec, use_subprocess=True).model_dump(mode="json"))


def _attempt_body(stored_spec: dict, platform_spec: HelixJobSpec) -> dict:
    now = datetime(2026, 11, 9, tzinfo=UTC)
    return HelixJobAttemptResponse(
        id=ATTEMPT,
        name=ATTEMPT,
        job=JOB,
        workspace="default",
        seq=0,
        spec=stored_spec,
        platform_spec=platform_spec,
        status=HelixJobStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    ).model_dump(mode="json")


class _Platform:
    """Serves one attempt and records each request path."""

    def __init__(self, body: dict | None, *, status_code: int = 200) -> None:
        self.body = body
        self.status_code = status_code
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        return httpx.Response(self.status_code, json=self.body or {"detail": "nope"}, request=request)

    def sync_client(self) -> NemoClient:
        return NemoClient(
            base_url=BASE,
            workspace="default",
            http_client=httpx.Client(transport=httpx.MockTransport(self)),
            owns_http_client=True,
        )


class _TaskClients:
    """Stands in for the platform's client provider and records each task client it builds."""

    def __init__(self, sync_client: Callable[[], NemoClient]) -> None:
        self.sync_client = sync_client
        self.built: list[tuple[str, str | None, NemoClient]] = []

    def __call__(self, service_name: str, *, workspace: str | None = None) -> NemoClient:
        client = self.sync_client()
        self.built.append((service_name, workspace, client))
        return client


# --- Compile -----------------------------------------------------------------------------------------------


def test_the_step_config_carries_a_digest_of_the_tasks_instead_of_the_tasks(harbor_spec: AgentEvalSpec) -> None:
    dumped = harbor_spec.model_dump(mode="json")
    (step,) = _compiled(harbor_spec).steps
    assert "tasks" not in step.config and "trials" not in step.config
    assert step.config[TASKS_FROM_KEY] == TASKS_FROM_ATTEMPT
    assert step.config[TASKS_DIGEST_KEY] == frozen_tasks_digest(dumped)
    assert {key: value for key, value in step.config.items() if key not in {TASKS_FROM_KEY, TASKS_DIGEST_KEY}} == {
        key: value for key, value in dumped.items() if key not in {"tasks", "trials"}
    }


def test_the_step_config_does_not_grow_with_the_task_count(
    harbor_spec: AgentEvalSpec, harbor_resolved_task: Callable[..., Any]
) -> None:
    many = harbor_spec.model_copy(update={"tasks": [harbor_resolved_task(f"task-{i}") for i in range(300)]})
    (few_step,) = _compiled(harbor_spec).steps
    (many_step,) = _compiled(AgentEvalSpec.model_validate(many.model_dump(mode="json"))).steps
    assert len(json.dumps(many_step.config)) == len(json.dumps(few_step.config))


def test_a_step_config_kubernetes_cannot_hold_is_refused_at_compile(
    harbor_spec: AgentEvalSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_compiler, "MAX_STEP_CONFIG_BYTES", 100)
    with pytest.raises(HelixJobCompilationError, match="'agent-evaluate' step's config is .* bytes"):
        compile_agent_eval_job(harbor_spec, use_subprocess=True)
    with pytest.raises(HelixJobCompilationError):
        compile_agent_eval_job(harbor_spec, use_subprocess=False)


def test_offline_trials_leave_the_step_config_too() -> None:
    spec = {"target": None, "tasks": [{"id": "t"}], "trials": [{"id": "trial", "task_id": "t"}], "labels": {}}
    config = step_config_without_tasks(spec)
    assert set(config) == {"target", "labels", TASKS_FROM_KEY, TASKS_DIGEST_KEY}
    assert config[TASKS_DIGEST_KEY] != frozen_tasks_digest({**spec, "trials": None})


# --- Digest ------------------------------------------------------------------------------------------------


def test_the_digest_ignores_key_order_and_other_spec_fields() -> None:
    spec = {"tasks": [{"id": "t", "spec": {"b": 1, "a": "é"}}], "trials": None, "target": {"kind": "harbor"}}
    stored = json.loads(json.dumps({"kind": "agent-evaluate", **dict(reversed(list(spec.items())))}))
    stored["tasks"][0]["spec"] = {"a": "é", "b": 1}
    assert frozen_tasks_digest(stored) == frozen_tasks_digest(spec)
    assert frozen_tasks_digest(spec).startswith("sha256-v1:")


@pytest.mark.parametrize(
    "change",
    [
        lambda spec: spec["tasks"][0]["spec"]["metrics"][0].update(payload="b3RoZXI="),  # another base64 bundle
        lambda spec: spec["tasks"][0]["reference"].update(answer=1.0),  # int and float differ
        lambda spec: spec["tasks"].reverse(),
        lambda spec: spec.update(trials=[]),
    ],
)
def test_the_digest_changes_with_any_task_or_trial_change(change: Callable[[dict], None]) -> None:
    spec = {
        "tasks": [
            {"id": "a", "spec": {"metrics": [{"payload": "Y2xvdWRwaWNrbGU="}]}, "reference": {"answer": 1}},
            {"id": "b", "spec": {"metrics": []}, "reference": {}},
        ],
        "trials": None,
    }
    before = frozen_tasks_digest(spec)
    change(spec)
    assert frozen_tasks_digest(spec) != before


# --- Worker ------------------------------------------------------------------------------------------------


def _stored_and_compiled(spec: AgentEvalSpec) -> tuple[dict, HelixJobSpec, dict]:
    """The job record's spec as the Jobs API stores it, the compiled job, and its step config."""
    stored = {**json.loads(json.dumps(spec.model_dump(mode="json"))), "kind": "agent-evaluate"}
    compiled = _compiled(spec)
    return stored, compiled, compiled.steps[-1].config


def test_a_marked_config_gets_its_tasks_back_from_its_own_attempt(harbor_spec: AgentEvalSpec) -> None:
    stored, compiled, config = _stored_and_compiled(harbor_spec)
    platform = _Platform(_attempt_body(stored, compiled))
    restored, tasks_file, tasks_bytes = load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())
    assert platform.paths == [f"/apis/jobs/v2/workspaces/default/jobs/{JOB}/attempts/{ATTEMPT}"]
    assert AgentEvalSpec.model_validate(restored) == harbor_spec
    assert tasks_file is None and tasks_bytes is None


@pytest.mark.parametrize("job_class", [AgentEvalJob, AsyncAgentEvalJob])
def test_both_workers_run_the_attempts_tasks(
    harbor_spec: AgentEvalSpec,
    monkeypatch: pytest.MonkeyPatch,
    job_class: type[AgentEvalJob | AsyncAgentEvalJob],
) -> None:
    stored, compiled, config = _stored_and_compiled(harbor_spec)
    platform = _Platform(_attempt_body(stored, compiled))
    seen: list[AgentEvalSpec] = []

    def run(self: object, config: dict, **_: object) -> dict:
        # The real run validates the config against the spec, which forbids unknown keys.
        seen.append(AgentEvalSpec.model_validate(config))
        return {"status": "completed"}

    if job_class is AgentEvalJob:
        monkeypatch.setattr(AgentEvalJob, "_run_sync", run)
        AgentEvalJob().run(config, ctx=_ctx(), client=platform.sync_client())
    else:
        monkeypatch.setattr(AsyncAgentEvalJob, "_run_with_client", run)
        monkeypatch.setattr(attempt_tasks_module, "get_task_nemo_client", _TaskClients(platform.sync_client))
        AsyncAgentEvalJob().run(config, ctx=_ctx(), async_client=MagicMock(spec=AsyncNemoClient))
    assert seen == [harbor_spec]
    assert len(platform.paths) == 1


def test_the_async_worker_reads_through_a_provider_built_task_client(
    harbor_spec: AgentEvalSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read uses a task client the platform's provider builds (its CA, transport and routing), then closes it.

    The async worker's own client is never used for it: a loop-local copy of it would lose those settings.
    """
    stored, compiled, config = _stored_and_compiled(harbor_spec)
    task_clients = _TaskClients(_Platform(_attempt_body(stored, compiled)).sync_client)
    monkeypatch.setattr(attempt_tasks_module, "get_task_nemo_client", task_clients)
    async_client = MagicMock(spec=AsyncNemoClient)
    monkeypatch.setattr(AsyncAgentEvalJob, "_run_with_client", lambda self, config, **_: {"status": "completed"})

    AsyncAgentEvalJob().run(config, ctx=_ctx(), async_client=async_client)

    ((service_name, workspace, client),) = task_clients.built
    assert (service_name, workspace) == (TASK_SERVICE_NAME, "default")
    assert client.http_client.is_closed
    assert async_client.mock_calls == []


def test_a_config_without_the_marker_reads_nothing(harbor_spec: AgentEvalSpec) -> None:
    config = harbor_spec.model_dump(mode="json")
    loaded = load_attempt_tasks(config, ctx=_ctx(job_id=None, attempt_id=None), client=None)
    assert loaded.config is config and loaded.tasks_file is None


def test_tasks_that_dont_match_the_digest_are_refused(harbor_spec: AgentEvalSpec) -> None:
    stored, compiled, config = _stored_and_compiled(harbor_spec)
    stored["tasks"] = stored["tasks"][:1]
    platform = _Platform(_attempt_body(stored, compiled))
    with pytest.raises(AttemptTasksError, match="don't match its step config"):
        load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())


def test_a_failed_read_fails_the_run(harbor_spec: AgentEvalSpec) -> None:
    _, _, config = _stored_and_compiled(harbor_spec)
    platform = _Platform(None, status_code=403)
    with pytest.raises(AttemptTasksError, match="could not read the tasks"):
        load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())


@pytest.mark.parametrize(
    ("override", "ctx", "message"),
    [
        ({TASKS_FROM_KEY: "fileset"}, _ctx(), "unknown task source 'fileset'"),
        ({TASKS_DIGEST_KEY: "md5:abc"}, _ctx(), "missing or not a sha256-v1: digest"),
        ({}, _ctx(attempt_id=None), "this run has no job attempt"),
    ],
)
def test_a_config_the_worker_cannot_trust_is_refused(
    harbor_spec: AgentEvalSpec, override: dict, ctx: JobContext, message: str
) -> None:
    _, _, config = _stored_and_compiled(harbor_spec)
    with pytest.raises(AttemptTasksError, match=message):
        load_attempt_tasks({**config, **override}, ctx=ctx, client=_Platform(None).sync_client())


# --- Tasks frozen in a file --------------------------------------------------------------------------------

FILESET = "agent-eval-tasks-0123456789ab"
FILE_REF = f"default/{FILESET}#{FROZEN_TASKS_PATH}"
FILE_PATH = f"/apis/files/v2/workspaces/default/filesets/{FILESET}/-/{FROZEN_TASKS_PATH}"


class _FrozenPlatform:
    """Serves one attempt whose spec names a frozen-tasks file, and the file itself."""

    def __init__(self, attempt: dict, file_body: bytes | None, *, file_path: str = FILE_PATH) -> None:
        self.attempt = attempt
        self.file_body = file_body
        self.file_path = file_path
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path == self.file_path:
            if self.file_body is None:
                return httpx.Response(404, json={"detail": "no such file"}, request=request)
            return httpx.Response(200, content=self.file_body, request=request)
        return httpx.Response(200, json=self.attempt, request=request)

    def sync_client(self) -> NemoClient:
        return NemoClient(
            base_url=BASE,
            workspace="default",
            http_client=httpx.Client(transport=httpx.MockTransport(self)),
            owns_http_client=True,
        )


def _frozen(spec: dict, *, ref: str = FILE_REF) -> tuple[dict, bytes]:
    """The stored spec that keeps ``spec``'s tasks and trials in a file, and that file's bytes."""
    body = frozen_tasks_bytes(spec)
    stored = {key: value for key, value in spec.items() if key not in ("tasks", "trials")}
    stored["task_count"] = len(spec["tasks"])
    stored["frozen_tasks"] = {"ref": ref, "digest": hashlib.sha256(body).hexdigest()}
    return stored, body


def test_a_job_stored_with_its_tasks_in_a_file_gets_them_back_from_that_file(
    harbor_spec: AgentEvalSpec,
) -> None:
    _, compiled, config = _stored_and_compiled(harbor_spec)
    stored, body = _frozen(harbor_spec.model_dump(mode="json"))
    platform = _FrozenPlatform(_attempt_body(stored, compiled), body)

    restored, tasks_file, tasks_bytes = load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())

    assert platform.paths == [f"/apis/jobs/v2/workspaces/default/jobs/{JOB}/attempts/{ATTEMPT}", FILE_PATH]
    assert AgentEvalSpec.model_validate(restored) == harbor_spec
    assert tasks_file == FrozenTasksRef.model_validate(stored["frozen_tasks"])
    assert tasks_bytes == body, "the worker must keep the file's exact bytes"


def test_a_job_stored_with_its_tasks_in_a_file_replies_with_their_count_and_the_file(
    harbor_spec: AgentEvalSpec,
) -> None:
    stored, body = _frozen(harbor_spec.model_dump(mode="json"))

    reply = AgentEvalOutputSpec.model_validate(stored).model_dump(mode="json")

    assert "tasks" not in reply  # omitted, not null
    assert reply["task_count"] == len(harbor_spec.tasks)
    # The fileset's name is random, so the reply is where a user finds the file.
    assert reply["frozen_tasks"] == {"ref": FILE_REF, "digest": hashlib.sha256(body).hexdigest()}


def _runner_target_migration() -> ModuleType:
    """The Entity Store migration that moves stored targets to the shape Evals reads."""
    ini = _find_alembic_ini()
    assert ini is not None
    [path] = (ini.parent / "alembic" / "versions").glob("*_move_stored_runner_targets_to_source.py")
    spec = importlib.util.spec_from_file_location("runner_target_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("target", "source"),
    [
        ({"kind": "fabric", "config": {"harness": {}}, "model": "p/m"}, {"config": {"harness": {}}, "model": "p/m"}),
        ({"kind": "harbor", "agent_name": "codex", "agent_model_name": "m"}, {"name": "codex", "model": {"name": "m"}}),
        (
            {"kind": "harbor", "agent_name": "oracle", "agent_import_path": "x:Y", "agent_model_name": "m"},
            {"import_path": "x:Y", "model_name": "m"},
        ),
        ({"kind": "harbor", "agent_model_name": "m"}, {"name": "oracle", "model": {"name": "m"}}),
        ({"kind": "harbor", "agent_name": None}, {"name": "oracle"}),
        (
            {"kind": "gym", "agent": "a", "agent_config": "c.yaml", "agent_ref_name": "x"},
            {"component": "a", "config": "c.yaml", "instance": "x"},
        ),
    ],
)
def test_a_job_stored_with_a_flat_target_opens_once_migrated(
    harbor_spec: AgentEvalSpec, target: dict, source: dict
) -> None:
    stored = harbor_spec.model_dump(mode="json")
    stored["target"] = {**target, "env_secrets": {"KEY": "default/key"}}
    with pytest.raises(ValueError, match="target.source"):
        AgentEvaluatorJob.model_validate({"name": JOB, "workspace": "default", "spec": stored})

    migrated = _runner_target_migration()._migrated({"spec": stored})

    assert migrated is not None
    job = AgentEvaluatorJob.model_validate({"name": JOB, "workspace": "default", **migrated})
    reply = job.spec.model_dump(mode="json", exclude_none=True)
    assert reply["target"]["source"] == source
    assert reply["target"]["env_secrets"] == {"KEY": "default/key"}


def test_a_job_stored_with_its_tasks_inline_replies_with_them_alone(harbor_spec: AgentEvalSpec) -> None:
    reply = AgentEvalOutputSpec.model_validate(harbor_spec.model_dump(mode="json")).model_dump(mode="json")

    assert reply["tasks"] == harbor_spec.model_dump(mode="json")["tasks"]
    # Clients from before these fields existed refuse unknown fields, so a reply with tasks carries neither.
    assert "task_count" not in reply and "frozen_tasks" not in reply


@pytest.mark.parametrize("shown", ["both", "neither"])
def test_a_stored_spec_carries_its_tasks_or_their_count(harbor_spec: AgentEvalSpec, shown: str) -> None:
    stored, _ = _frozen(harbor_spec.model_dump(mode="json"))
    if shown == "both":
        stored["tasks"] = harbor_spec.model_dump(mode="json")["tasks"]
    else:
        del stored["task_count"]

    with pytest.raises(ValueError, match="exactly one of `tasks` or `task_count`"):
        AgentEvalOutputSpec.model_validate(stored)


@pytest.mark.parametrize("online", [True, False], ids=["online", "offline"])
def test_a_reply_without_its_tasks_parses_back(harbor_spec: AgentEvalSpec, online: bool) -> None:
    spec = harbor_spec.model_dump(mode="json")
    if not online:
        spec = {"target": None, "tasks": spec["tasks"], "trials": [{"id": "trial", "task_id": "t"}], "labels": {}}
    stored, _ = _frozen(spec)

    reply = AgentEvalOutputSpec.model_validate(stored).model_dump(mode="json")

    # An offline job's reply shows neither `target` nor `trials`; the SDK parses replies with this model.
    assert AgentEvalOutputSpec.model_validate(reply).task_count == len(harbor_spec.tasks)
    job = AgentEvaluatorJob.model_validate({"name": JOB, "workspace": "default", "spec": reply})
    assert job.spec.task_count == len(harbor_spec.tasks)


def test_a_stored_spec_with_fields_from_a_later_release_still_renders(harbor_spec: AgentEvalSpec) -> None:
    stored, _ = _frozen(harbor_spec.model_dump(mode="json"))
    stored["frozen_tasks"]["fileset_id"] = "fileset-1"
    stored["added_later"] = True

    reply = AgentEvalOutputSpec.model_validate(stored).model_dump(mode="json")

    assert reply["task_count"] == len(harbor_spec.tasks)
    assert "added_later" not in reply and "fileset_id" not in reply["frozen_tasks"]


def test_a_null_pointer_leaves_the_tasks_inline(harbor_spec: AgentEvalSpec) -> None:
    stored, compiled, config = _stored_and_compiled(harbor_spec)
    stored["frozen_tasks"] = None
    platform = _Platform(_attempt_body(stored, compiled))

    restored, tasks_file, tasks_bytes = load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())

    assert platform.paths == [f"/apis/jobs/v2/workspaces/default/jobs/{JOB}/attempts/{ATTEMPT}"]
    assert AgentEvalSpec.model_validate(restored) == harbor_spec
    assert tasks_file is None and tasks_bytes is None


def test_an_offline_jobs_trials_come_back_from_the_file_too(harbor_spec: AgentEvalSpec) -> None:
    spec = {"target": None, "tasks": [{"id": "t"}], "trials": [{"id": "trial", "task_id": "t"}], "labels": {}}
    config = step_config_without_tasks(spec)
    stored, body = _frozen(spec)
    # Any compiled job serves as the attempt's platform spec; the worker reads only the attempt's spec.
    platform = _FrozenPlatform(_attempt_body(stored, _compiled(harbor_spec)), body)

    restored = load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client()).config

    assert restored["tasks"] == spec["tasks"] and restored["trials"] == spec["trials"]


def test_a_frozen_tasks_file_that_changed_is_refused(harbor_spec: AgentEvalSpec) -> None:
    _, compiled, config = _stored_and_compiled(harbor_spec)
    stored, body = _frozen(harbor_spec.model_dump(mode="json"))
    platform = _FrozenPlatform(_attempt_body(stored, compiled), body.replace(b'"tasks"', b'"tasks" '))
    with pytest.raises(AttemptTasksError, match="doesn't match its step config"):
        load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())


def test_a_missing_frozen_tasks_file_fails_the_run(harbor_spec: AgentEvalSpec) -> None:
    _, compiled, config = _stored_and_compiled(harbor_spec)
    stored, _ = _frozen(harbor_spec.model_dump(mode="json"))
    platform = _FrozenPlatform(_attempt_body(stored, compiled), None)
    with pytest.raises(AttemptTasksError, match="could not read the tasks"):
        load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())


def test_a_frozen_tasks_file_outside_the_jobs_workspace_is_refused(harbor_spec: AgentEvalSpec) -> None:
    _, compiled, config = _stored_and_compiled(harbor_spec)
    stored, body = _frozen(harbor_spec.model_dump(mode="json"), ref=f"elsewhere/{FILESET}#{FROZEN_TASKS_PATH}")
    platform = _FrozenPlatform(_attempt_body(stored, compiled), body)
    with pytest.raises(AttemptTasksError, match="is outside workspace 'default'"):
        load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())
    assert FILE_PATH not in platform.paths


def test_a_frozen_tasks_file_at_another_path_is_read_by_its_digest(harbor_spec: AgentEvalSpec) -> None:
    # The digest binds the bytes, so a later release may store the file elsewhere in the workspace.
    _, compiled, config = _stored_and_compiled(harbor_spec)
    stored, body = _frozen(harbor_spec.model_dump(mode="json"), ref=f"default/{FILESET}#frozen/other.json")
    other_path = f"/apis/files/v2/workspaces/default/filesets/{FILESET}/-/frozen/other.json"
    platform = _FrozenPlatform(_attempt_body(stored, compiled), body, file_path=other_path)

    restored = load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client()).config

    assert AgentEvalSpec.model_validate(restored) == harbor_spec


def test_a_stored_digest_that_differs_from_the_step_config_is_refused(harbor_spec: AgentEvalSpec) -> None:
    _, compiled, config = _stored_and_compiled(harbor_spec)
    stored, body = _frozen(harbor_spec.model_dump(mode="json"))
    stored["frozen_tasks"]["digest"] = "f" * 64
    platform = _FrozenPlatform(_attempt_body(stored, compiled), body)
    with pytest.raises(AttemptTasksError, match="digest .* doesn't match its step config"):
        load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())
    assert FILE_PATH not in platform.paths


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("frozen_tasks", {"digest": "f" * 64}),
        ("frozen_tasks", {"ref": f"default/{FILESET}#{FROZEN_TASKS_PATH}", "digest": "not-a-digest"}),
        ("frozen_tasks", f"default/{FILESET}#{FROZEN_TASKS_PATH}"),
        ("tasks", "not a list"),
    ],
    ids=["no file", "malformed digest", "not an object", "tasks not a list"],
)
def test_an_attempt_spec_without_its_tasks_or_a_file_and_digest_is_refused(
    harbor_spec: AgentEvalSpec, key: str, value: object
) -> None:
    _, compiled, config = _stored_and_compiled(harbor_spec)
    stored, body = _frozen(harbor_spec.model_dump(mode="json"))
    if key == "tasks":
        stored["frozen_tasks"] = None
    stored[key] = value
    platform = _FrozenPlatform(_attempt_body(stored, compiled), body)
    with pytest.raises(AttemptTasksError, match="has neither a task list nor a tasks file's ref and digest"):
        load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())
    assert FILE_PATH not in platform.paths


def test_a_frozen_tasks_file_without_a_task_list_is_refused(harbor_spec: AgentEvalSpec) -> None:
    _, compiled, config = _stored_and_compiled(harbor_spec)
    stored, _ = _frozen(harbor_spec.model_dump(mode="json"))
    body = b'{"trials": null}'
    stored["frozen_tasks"]["digest"] = hashlib.sha256(body).hexdigest()
    config = {**config, TASKS_DIGEST_KEY: "sha256-v1:" + stored["frozen_tasks"]["digest"]}
    platform = _FrozenPlatform(_attempt_body(stored, compiled), body)
    with pytest.raises(AttemptTasksError, match="doesn't hold a task list"):
        load_attempt_tasks(config, ctx=_ctx(), client=platform.sync_client())


def test_the_file_bytes_hash_to_the_step_config_digest(harbor_spec: AgentEvalSpec) -> None:
    spec = harbor_spec.model_dump(mode="json")
    assert "sha256-v1:" + hashlib.sha256(frozen_tasks_bytes(spec)).hexdigest() == frozen_tasks_digest(spec)


# --- Freezing a new job's tasks in a file ----------------------------------------------------------------


# --- Deleting the tasks file once the run succeeds -----------------------------------------------------------


def _attempt_platform(spec: AgentEvalSpec, *, in_file: bool) -> tuple[dict, Callable[[], NemoClient]]:
    """The step config of a job that keeps ``spec``'s tasks in a file or inline, and a client that serves its attempt."""
    stored, compiled, config = _stored_and_compiled(spec)
    if not in_file:
        return config, _Platform(_attempt_body(stored, compiled)).sync_client
    stored, body = _frozen(spec.model_dump(mode="json"))
    return config, _FrozenPlatform(_attempt_body(stored, compiled), body).sync_client


def _run_worker(
    job_class: type[AgentEvalJob | AsyncAgentEvalJob],
    config: dict,
    sync_client: Callable[[], NemoClient],
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[..., dict],
    discarded: list[tuple[object, FrozenTasksRef]],
) -> bytes | None:
    """Run ``job_class``'s worker over ``config`` with ``run`` in place of the evaluation.

    Records what it deletes in ``discarded`` and returns the tasks file bytes the evaluation was given.
    """
    monkeypatch.setattr(
        agent_evaluate_module,
        "discard_frozen_tasks_file",
        lambda client, tasks_file: discarded.append((client, tasks_file)),
    )
    given: list[bytes | None] = []

    def evaluation(self: object, config: dict, **kwargs: Any) -> dict:
        given.append(kwargs.get("frozen_tasks"))
        return run(self, config, **kwargs)

    if job_class is AgentEvalJob:
        monkeypatch.setattr(AgentEvalJob, "_run_sync", evaluation)
        client = sync_client()
        AgentEvalJob().run(config, ctx=_ctx(), client=client)
    else:
        monkeypatch.setattr(AsyncAgentEvalJob, "_run_with_client", evaluation)
        monkeypatch.setattr(attempt_tasks_module, "get_task_nemo_client", _TaskClients(sync_client))
        client = MagicMock(spec=AsyncNemoClient)
        AsyncAgentEvalJob().run(config, ctx=_ctx(), async_client=client)
    assert all(used is client for used, _ in discarded), "deleted through another client than the worker's"
    return given[0]


@pytest.mark.parametrize("job_class", [AgentEvalJob, AsyncAgentEvalJob])
def test_a_run_that_succeeded_bundles_its_tasks_file_then_deletes_it(
    harbor_spec: AgentEvalSpec,
    monkeypatch: pytest.MonkeyPatch,
    job_class: type[AgentEvalJob | AsyncAgentEvalJob],
) -> None:
    config, sync_client = _attempt_platform(harbor_spec, in_file=True)
    discarded: list[tuple[object, FrozenTasksRef]] = []

    given = _run_worker(
        job_class, config, sync_client, monkeypatch, lambda self, config, **_: {"status": "completed"}, discarded
    )

    assert [tasks_file.ref for _, tasks_file in discarded] == [FILE_REF]
    assert given is not None, "the evaluation got no tasks file to bundle"
    assert "sha256-v1:" + hashlib.sha256(given).hexdigest() == config[TASKS_DIGEST_KEY], "not the file's exact bytes"


def test_the_result_bundle_holds_the_tasks_file_unchanged(tmp_path: Path) -> None:
    body = b'{"tasks":[],"trials":1}'
    result = AgentEvalResult(run_id="run-1", tasks=[], trials=[], scores=[], summary=AgentEvalSummary())

    files = AgentEvalJob._write_result_files(result, tmp_path, body)
    assert (files.bundle_dir / "frozen_tasks.json").read_bytes() == body
    assert json.loads((files.bundle_dir / "run.json").read_text())["artifacts"]["frozen_tasks"] == "frozen_tasks.json"

    files = AgentEvalJob._write_result_files(result, tmp_path / "inline")
    assert not (files.bundle_dir / "frozen_tasks.json").exists(), "a job with inline tasks has no file to copy"
    assert "frozen_tasks" not in json.loads((files.bundle_dir / "run.json").read_text())["artifacts"]


@pytest.mark.parametrize("job_class", [AgentEvalJob, AsyncAgentEvalJob])
def test_a_run_that_scored_nothing_keeps_its_tasks_file_for_the_rerun(
    harbor_spec: AgentEvalSpec,
    monkeypatch: pytest.MonkeyPatch,
    job_class: type[AgentEvalJob | AsyncAgentEvalJob],
) -> None:
    # `status: failed` exits the step non-zero, so the job ends in error and can be rerun.
    config, sync_client = _attempt_platform(harbor_spec, in_file=True)

    discarded: list[tuple[object, FrozenTasksRef]] = []

    _run_worker(job_class, config, sync_client, monkeypatch, lambda self, config, **_: {"status": "failed"}, discarded)

    assert discarded == []


@pytest.mark.parametrize("job_class", [AgentEvalJob, AsyncAgentEvalJob])
def test_a_run_that_raised_keeps_its_tasks_file_for_the_rerun(
    harbor_spec: AgentEvalSpec,
    monkeypatch: pytest.MonkeyPatch,
    job_class: type[AgentEvalJob | AsyncAgentEvalJob],
) -> None:
    config, sync_client = _attempt_platform(harbor_spec, in_file=True)

    def run(self: object, config: dict, **_: object) -> dict:
        raise RuntimeError("the bundle didn't save")

    discarded: list[tuple[object, FrozenTasksRef]] = []

    with pytest.raises(RuntimeError, match="the bundle didn't save"):
        _run_worker(job_class, config, sync_client, monkeypatch, run, discarded)

    assert discarded == []


@pytest.mark.parametrize("job_class", [AgentEvalJob, AsyncAgentEvalJob])
def test_a_job_with_its_tasks_inline_has_no_file_to_delete(
    harbor_spec: AgentEvalSpec,
    monkeypatch: pytest.MonkeyPatch,
    job_class: type[AgentEvalJob | AsyncAgentEvalJob],
) -> None:
    config, sync_client = _attempt_platform(harbor_spec, in_file=False)
    discarded: list[tuple[object, FrozenTasksRef]] = []

    _run_worker(
        job_class, config, sync_client, monkeypatch, lambda self, config, **_: {"status": "completed"}, discarded
    )

    assert discarded == []


_TASKS_FILE = FrozenTasksRef(ref=FILE_REF, digest="0" * 64)


def test_deleting_a_tasks_file_deletes_its_fileset_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    files = MagicMock()
    monkeypatch.setattr(attempt_tasks_module, "FilesClient", MagicMock(from_client=MagicMock(return_value=files)))

    discard_frozen_tasks_file(MagicMock(spec=NemoClient), _TASKS_FILE)

    files.delete_fileset.assert_called_once_with(workspace="default", name=FILESET)


def test_the_async_worker_deletes_its_tasks_file_through_an_isolated_client(monkeypatch: pytest.MonkeyPatch) -> None:
    files = MagicMock()
    files.delete_fileset = AsyncMock()
    monkeypatch.setattr(attempt_tasks_module, "AsyncFilesClient", MagicMock(from_client=MagicMock(return_value=files)))
    worker_client = MagicMock(spec=AsyncNemoClient)
    isolated: list[object] = []

    def run_isolated(client: object, fn: Callable[[Any], Any]) -> Any:
        isolated.append(client)
        return asyncio.run(fn(MagicMock(spec=AsyncNemoClient)))

    monkeypatch.setattr(attempt_tasks_module, "run_with_isolated_async_client", run_isolated)

    discard_frozen_tasks_file(worker_client, _TASKS_FILE)

    assert isolated == [worker_client]
    files.delete_fileset.assert_awaited_once_with(workspace="default", name=FILESET)


@pytest.mark.parametrize(
    ("error", "warned"),
    [
        (NotFoundError(httpx.Response(404, request=httpx.Request("DELETE", BASE))), False),
        (RuntimeError("files are down"), True),
    ],
    ids=["already deleted", "delete failed"],
)
def test_a_tasks_file_that_cannot_be_deleted_leaves_the_run_as_it_ended(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception, warned: bool
) -> None:
    files = MagicMock()
    files.delete_fileset.side_effect = error
    monkeypatch.setattr(attempt_tasks_module, "FilesClient", MagicMock(from_client=MagicMock(return_value=files)))

    discard_frozen_tasks_file(MagicMock(spec=NemoClient), _TASKS_FILE)

    assert ("Failed to delete frozen tasks file" in caplog.text) is warned


def _offline(spec: AgentEvalSpec) -> AgentEvalSpec:
    """``spec`` scoring one precomputed trial per task instead of running its target."""
    trials = [
        AgentEvalTrial(
            id=f"trial-{task.id}",
            task_id=task.id,
            status=AgentEvalTrialStatus.COMPLETED,
            output=AgentOutput(output_text="done"),
        )
        for task in spec.tasks
    ]
    return AgentEvalSpec(tasks=spec.tasks, trials=trials)


@pytest.mark.parametrize("online", [True, False], ids=["online", "offline"])
@pytest.mark.parametrize("job_name", [JOB, None], ids=["named", "unnamed"])
async def test_freezing_stores_the_settings_the_count_and_the_file_the_step_config_binds(
    harbor_spec: AgentEvalSpec, online: bool, job_name: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = harbor_spec if online else _offline(harbor_spec)
    canonical = spec.model_dump(mode="json")
    written: list[dict[str, Any]] = []

    async def store(files_client: object, **kwargs: Any) -> StoredPlan:
        del files_client
        written.append(kwargs)
        ref = f"{kwargs['workspace']}/{kwargs['name']}#{kwargs['path']}"
        return StoredPlan(ref=ref, digest=hashlib.sha256(kwargs["body"]).hexdigest(), fileset_id="fileset-1")

    monkeypatch.setattr(attempt_tasks_module, "store_in_new_fileset", store)
    async with AsyncNemoClient(base_url=BASE, workspace="default") as client:
        stored = await freeze_tasks_in_file(spec, workspace="default", job_name=job_name, async_client=client)
        again = await freeze_tasks_in_file(spec, workspace="default", job_name=job_name, async_client=client)

    [first, second] = written
    assert re.fullmatch(r"job-tasks-[0-9a-f]{16}", first["name"]) and first["name"] != second["name"]
    assert first["path"] == FROZEN_TASKS_PATH
    assert first["body"] == frozen_tasks_bytes(canonical)
    job = f"agent-evaluate job default/{JOB}" if job_name is not None else "an agent-evaluate job in default"
    assert first["description"] == f"Tasks frozen for {job}."
    assert isinstance(stored.spec, AgentEvalOutputSpec)
    shown = stored.spec.model_dump(mode="json")
    digest = hashlib.sha256(first["body"]).hexdigest()
    assert shown == {
        **{key: value for key, value in canonical.items() if key != "tasks"},
        "trials": None,
        "task_count": len(spec.tasks),
        "frozen_tasks": {"ref": f"default/{first['name']}#{FROZEN_TASKS_PATH}", "digest": digest},
    }
    assert "sha256-v1:" + digest == frozen_tasks_digest(canonical)
    assert again.spec.model_dump(mode="json")["frozen_tasks"]["ref"] != shown["frozen_tasks"]["ref"]


def _denied() -> PlanStoragePermissionDeniedError:
    response = httpx.Response(403, request=httpx.Request("POST", f"{BASE}/apis/files/v2/workspaces/default/filesets"))
    return PlanStoragePermissionDeniedError("may not create the fileset", PermissionDeniedError(response))


@pytest.mark.parametrize(
    ("failure", "raised"),
    [
        (_denied(), PermissionError),  # the route answers 403
        (PlanStorageError("files are down"), PlanStorageError),  # the route answers 422
    ],
    ids=["denied", "failed"],
)
async def test_a_job_whose_tasks_cannot_be_frozen_gives_back_the_agents_files(
    harbor_spec: AgentEvalSpec,
    failure: Exception,
    raised: type[Exception],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(*_: object, **__: object) -> None:
        raise failure

    discarded: list[object] = []

    async def discard(target: object, async_sdk: object) -> None:
        del async_sdk
        discarded.append(target)

    monkeypatch.setattr("nemo_evals.jobs.agent_evaluate.freeze_tasks_in_file", refuse)
    monkeypatch.setattr("nemo_evals.jobs.agent_evaluate._discard_resolved_agent_files", discard)
    async with AsyncNemoClient(base_url=BASE, workspace="default") as client:
        with pytest.raises(raised) as caught:
            await AgentEvalJob.store_spec(harbor_spec, workspace="default", job_name=JOB, async_sdk=client)

    # No job will own the registered agent's files snapshot that resolution took.
    assert discarded == [harbor_spec.target]
    assert isinstance(caught.value, raised)


@pytest.mark.parametrize("tasks_file_deleted", [True, False], ids=["deleted", "delete failed"])
async def test_a_refused_job_gives_back_its_tasks_file_and_the_agents_files(
    harbor_spec: AgentEvalSpec, tasks_file_deleted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    undone: list[str] = []
    shown = AgentEvalOutputSpec.keeping_tasks_in(harbor_spec, _TASKS_FILE)

    async def delete_tasks_file() -> None:
        undone.append("tasks file")
        if not tasks_file_deleted:
            raise RuntimeError("files are down")

    async def freeze(*_: object, **__: object) -> StoredJobSpec:
        return StoredJobSpec(spec=shown, discard=delete_tasks_file)

    async def discard_agent_files(target: object, async_sdk: object) -> None:
        del async_sdk
        assert target == harbor_spec.target
        undone.append("agent files")

    monkeypatch.setattr("nemo_evals.jobs.agent_evaluate.freeze_tasks_in_file", freeze)
    monkeypatch.setattr("nemo_evals.jobs.agent_evaluate._discard_resolved_agent_files", discard_agent_files)
    async with AsyncNemoClient(base_url=BASE, workspace="default") as client:
        stored = await AgentEvalJob.store_spec(harbor_spec, workspace="default", job_name=JOB, async_sdk=client)
        # Storing gives nothing back: the job may yet be created.
        assert stored.spec is shown and undone == []
        assert stored.discard is not None
        if tasks_file_deleted:
            await stored.discard()
        else:
            # The route logs this and still answers with the refusal.
            with pytest.raises(RuntimeError, match="files are down"):
                await stored.discard()

    # The Jobs service refused the job, so no job will own the tasks file or the agent's files snapshot.
    assert undone == ["tasks file", "agent files"]


# --- Taskset-run task Jobs ---------------------------------------------------------------------------------


async def test_taskset_run_task_jobs_keep_their_one_task_in_the_step_config(task_spec: HarborTaskJobSpec) -> None:
    (step,) = (await HarborTaskDispatchJob.compile(spec=task_spec, profile="k8s-cpu")).steps
    assert TASKS_FROM_KEY not in step.config and TASKS_FROM_KEY not in step.config["spec"]
    assert HarborTaskJobSpec.model_validate(step.config).spec.tasks == task_spec.spec.tasks


def test_taskset_run_task_jobs_never_read_their_attempt(
    task_spec: HarborTaskJobSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: object, **__: object) -> dict:
        raise AssertionError("a taskset-run task Job read its attempt")

    monkeypatch.setattr("nemo_evals.jobs.agent_evaluate.load_attempt_tasks", refuse)
    for check in ("check_execution_deadline", "check_sandbox_server", "check_tasks_reach_the_gateway"):
        monkeypatch.setattr(f"nemo_evals.jobs.harbor_task_dispatch.{check}", lambda *_: None)
    seen: list[dict] = []
    monkeypatch.setattr(
        AsyncAgentEvalJob, "_run_with_client", lambda self, config, **_: seen.append(config) or {"status": "completed"}
    )
    HarborTaskAgentEvalJob().run(task_spec.model_dump(mode="json"), ctx=_ctx(), async_client=MagicMock())
    assert [AgentEvalSpec.model_validate(config) for config in seen] == [task_spec.spec]
