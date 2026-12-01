# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Submit checks the deployment can run the request and reads every task's images, then accepts the run.

It starts no task Jobs and no image builds (the controller starts both), only the agent layers of tasks whose images
are built.
"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from nemo_evals.api.fields import TaskRef
from nemo_evals.api.service.taskset_run_service import MAX_CONCURRENT_IMAGE_PREPARATIONS, TasksetRunResolutionError
from nemo_evals.api.taskset_run_schemas import TasksetRunInput
from nemo_evals.entities import TaskEntity, TaskRevisionEntity, TasksetEntity, TasksetRevisionEntity
from nemo_evals.harbor.remote.preparation import PreparationCheck, prepare_task_images
from nemo_evals.image_builds.models import BuildImage, ImageBuildRequest, TaskImageBuildEntity, build_entity_name
from nemo_evals.image_builds.planning import TaskArchive
from nemo_evals.image_builds.service import ImageBuildService
from nemo_evals.revisions import get_revision, publish_revision
from nemo_evals.taskset_runs.entities import TasksetRunEntity, TasksetRunPhase

pytestmark = pytest.mark.usefixtures("published")


async def submit(service, request_body):
    return await service.submit(TasksetRunInput.model_validate(request_body), workspace="default", caller="user:alice")


async def runs(entity_store):
    return (await entity_store.list(TasksetRunEntity, workspace="default")).data


async def test_runs_off_in_this_deployment(service, request_body, entity_store):
    service._config.runs.harbor = None
    with pytest.raises(TasksetRunResolutionError, match="aren't configured in this deployment"):
        await submit(service, request_body)
    assert not await runs(entity_store)


async def test_omitted_sandbox_freezes_the_default_profile(service, request_body, run_store):
    assert "sandbox" not in request_body["execution"]
    outcome = await submit(service, request_body)
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.sandbox_policy.profile == "harbor-standard"
    assert plan.sandbox_policy.egress_allow == ("igw.svc.cluster.local",)


async def test_unknown_sandbox_profile_lists_the_profiles(service, request_body):
    request_body["execution"]["sandbox"] = {"profile": "strict"}
    with pytest.raises(TasksetRunResolutionError, match="harbor-open, harbor-standard"):
        await submit(service, request_body)


async def test_open_profile_is_frozen_into_the_plan(service, request_body, run_store):
    request_body["execution"]["sandbox"] = {"profile": "harbor-open"}
    outcome = await submit(service, request_body)
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.sandbox_policy.egress_allow == ("igw.svc.cluster.local", "inference-api.nvidia.com")


async def test_sandbox_overrides_are_frozen_into_the_plan(service, request_body, run_store):
    request_body["execution"]["sandbox"] = {"cpus": 4, "memory_mb": 8192}
    outcome = await submit(service, request_body)
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.sandbox_policy.resource_overrides.model_dump(exclude_none=True) == {"cpus": 4, "memory_mb": 8192}


async def test_sandbox_override_over_the_ceiling_is_rejected(service, request_body, entity_store):
    service._config.runs.harbor.sandbox_profiles["harbor-standard"].max_cpus = 2
    request_body["execution"]["sandbox"] = {"cpus": 4}
    with pytest.raises(TasksetRunResolutionError, match="execution.sandbox.cpus=4 exceeds .*'s max_cpus=2"):
        await submit(service, request_body)
    assert not await runs(entity_store)


async def test_dispatcher_profile_must_be_allowed(service, request_body):
    request_body["execution"]["dispatcher_profile"] = "gpu"
    with pytest.raises(TasksetRunResolutionError, match="isn't allowed; use one of: local-k8s, k8s-cpu"):
        await submit(service, request_body)


async def test_omitted_dispatcher_profile_uses_the_operators_first(
    service, request_body, harbor_config, fake_task_jobs, run_store
):
    request_body["execution"].pop("dispatcher_profile", None)
    service._config.runs.harbor = harbor_config.model_copy(update={"dispatcher_profiles": ("k8s-cpu", "local-k8s")})
    outcome = await submit(service, request_body)
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.dispatcher_profile == "k8s-cpu"


async def test_subprocess_dispatcher_profile_is_rejected(service, request_body, fake_task_jobs):
    fake_task_jobs.subprocess_profiles = {"local-k8s"}
    with pytest.raises(TasksetRunResolutionError, match="runs as a host subprocess"):
        await submit(service, request_body)


@pytest.fixture
async def two_task_body(request_body, entity_store, published):
    """``request_body`` over a published taskset ``default/pair`` of task-1 and task-2."""
    task_head = await entity_store.get(TaskEntity, name="task-1", workspace="default")
    second = TaskEntity(
        name="task-2", workspace="default", spec=task_head.spec.model_copy(update={"native_task_id": "task-2"})
    )
    second, _, _ = await publish_revision(
        entity_store, entity_store, await entity_store.create(second), TaskRevisionEntity
    )
    pair = TasksetEntity(
        name="pair",
        workspace="default",
        tasks=[*published[1].tasks, TaskRef(f"default/task-2#{second.content_hash}")],
    )
    await publish_revision(entity_store, entity_store, await entity_store.create(pair), TasksetRevisionEntity)
    request_body["spec"]["tasks"] = "default/pair"
    return request_body


async def test_more_tasks_than_the_concurrency_cap_are_accepted(service, two_task_body, run_store, fake_task_jobs):
    """The cap is how many task Jobs run at once; the controller queues the rest."""
    two_task_body["execution"]["max_concurrent_task_jobs"] = 1
    outcome = await submit(service, two_task_body)
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert outcome.created and len(plan.spec.tasks) == 2 and plan.max_concurrent_task_jobs == 1


async def test_task_without_images_is_rejected_before_acceptance(service, request_body, entity_store, run_preparer):
    run_preparer.fail = {"task-1": "image_unavailable"}
    with pytest.raises(TasksetRunResolutionError, match="tasks without images: task-1: image_unavailable"):
        await submit(service, request_body)
    assert not await runs(entity_store)


class _BuildJobs:
    def __init__(self) -> None:
        self.created: list[str] = []

    async def create(self, request) -> None:
        self.created.append(request.name)

    async def get(self, name: str):
        return None


@pytest.fixture
def real_preparer(service, monkeypatch):
    """Submit with the real preparer and image build service; a task archive read returns a Dockerfile task."""

    async def archive(files, source):
        return TaskArchive(root="t", files=frozenset({"t/environment/Dockerfile"}), compose=None)

    monkeypatch.setattr("nemo_evals.harbor.remote.preparation.read_task_archive", archive)
    service._preparer = prepare_task_images
    return service


async def build(entity_store, task: str, status: str, *, rebuild: bool = False) -> None:
    """Start the next build of ``task``'s newest revision, as the CLI does before submit, and record ``status``."""
    head = await entity_store.get(TaskEntity, name=task, workspace="default")
    digest = (await get_revision(entity_store, TaskRevisionEntity, head)).content_hash

    async def allow(workspace: str) -> None:
        return None

    builds = ImageBuildService(entity_store, _BuildJobs(), allow)
    started = await builds.request_build("default", task, digest, ImageBuildRequest(rebuild=rebuild))
    assert started is not None
    record = await entity_store.get(
        TaskImageBuildEntity, name=build_entity_name(digest, int(started.id)), workspace="default", parent=head.id
    )
    record.status = status
    if status == "ready":
        ref = f"registry.invalid/{task}@sha256:{'d' * 64}"
        record.images = [
            BuildImage(
                type="main", source="dockerfile", status="ready", image_ref=ref, builder_image="b", build_job="j"
            )
        ]
    await entity_store.update(record)


def builder_calls(authorizer) -> list:
    return [call for call in authorizer.await_args_list if "/apis/builder/" in str(call)]


async def builds_of(entity_store, task: str) -> list[TaskImageBuildEntity]:
    head = await entity_store.get(TaskEntity, name=task, workspace="default")
    return [b for b in (await entity_store.list(TaskImageBuildEntity, workspace="default")).data if b.parent == head.id]


async def test_an_unbuilt_task_is_accepted_for_the_controller_to_build(
    real_preparer, two_task_body, entity_store, run_store, authorizer, fake_task_jobs
):
    """task-2 has no build: the run is accepted without its images, and submit starts no build."""
    await build(entity_store, "task-1", "ready")
    outcome = await submit(real_preparer, two_task_body)
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    first, second = plan.task_environments
    assert first is not None and first.agent.image_ref == f"registry.invalid/task-1@sha256:{'d' * 64}"
    assert second is None
    assert not await builds_of(entity_store, "task-2")
    assert [call.args for call in builder_calls(authorizer)] == [("POST", "/apis/builder/v2/workspaces/default/builds")]
    assert (
        "1 task's images aren't built yet; the run builds them, and each task starts once its images are ready"
        in outcome.status.warnings
    )


async def test_a_caller_who_may_not_build_is_refused_an_unbuilt_task(
    real_preparer, two_task_body, entity_store, authorizer, fake_task_jobs
):
    async def no_builder(method: str, path: str) -> None:
        if path.startswith("/apis/builder/"):
            raise HTTPException(status_code=403)

    authorizer.side_effect = no_builder
    await build(entity_store, "task-1", "ready")
    with pytest.raises(
        TasksetRunResolutionError,
        match=r"tasks without images: task-2: their images aren't built, and you may not build images in default",
    ):
        await submit(real_preparer, two_task_body)
    assert not await runs(entity_store)


async def test_a_run_that_doesnt_build_missing_images_is_refused_an_unbuilt_task(
    real_preparer, two_task_body, entity_store, authorizer, fake_task_jobs
):
    await build(entity_store, "task-1", "ready")
    with pytest.raises(
        TasksetRunResolutionError,
        match=r"tasks without images: task-2: their images aren't built, and build_missing_images is false",
    ):
        await submit(real_preparer, {**two_task_body, "build_missing_images": False})
    assert not await runs(entity_store) and not builder_calls(authorizer)


async def test_a_built_run_that_doesnt_build_missing_images_is_accepted(
    real_preparer, two_task_body, entity_store, authorizer, fake_task_jobs
):
    await build(entity_store, "task-1", "ready")
    await build(entity_store, "task-2", "ready")
    outcome = await submit(real_preparer, {**two_task_body, "build_missing_images": False})
    assert outcome.created and not builder_calls(authorizer)


async def test_a_dry_run_warns_of_unbuilt_tasks_and_starts_nothing(
    real_preparer, two_task_body, entity_store, fake_task_jobs
):
    await build(entity_store, "task-1", "ready")
    preview = await real_preparer.check(
        TasksetRunInput.model_validate(two_task_body), workspace="default", caller="user:alice"
    )
    assert preview.task_count == 2
    assert any("1 task's images aren't built yet" in warning for warning in preview.warnings)
    assert not await runs(entity_store) and not await builds_of(entity_store, "task-2")


async def test_every_task_ready_is_accepted_with_its_images(
    real_preparer, two_task_body, entity_store, run_store, authorizer, fake_task_jobs
):
    await build(entity_store, "task-1", "ready")
    await build(entity_store, "task-2", "ready")
    outcome = await submit(real_preparer, two_task_body)
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert outcome.created and [env.agent.image_ref for env in plan.task_environments] == [
        f"registry.invalid/task-{i}@sha256:{'d' * 64}" for i in (1, 2)
    ]
    assert not builder_calls(authorizer)


async def test_a_rebuild_in_flight_is_left_to_the_controller_although_an_older_build_is_ready(
    real_preparer, request_body, entity_store, run_store, fake_task_jobs
):
    """The newest attempt decides; runs already accepted keep the digests they froze."""
    await build(entity_store, "task-1", "ready")
    await build(entity_store, "task-1", "pending", rebuild=True)
    outcome = await submit(real_preparer, request_body)
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.task_environments == [None]


async def test_a_task_over_the_profiles_ceiling_is_rejected_before_any_build(
    service, request_body, entity_store, harbor_config, monkeypatch
):
    """The real preparer: task-1's task.toml asks for 1024 MB, over the profile's max_memory_mb."""
    profiles = dict(harbor_config.sandbox_profiles)
    profiles["harbor-standard"] = profiles["harbor-standard"].model_copy(update={"max_memory_mb": 512})
    service._config.runs.harbor = harbor_config.model_copy(update={"sandbox_profiles": profiles})
    monkeypatch.setattr(service, "_image_builds", lambda workspace: pytest.fail("no build may start"))
    service._preparer = prepare_task_images
    with pytest.raises(
        TasksetRunResolutionError,
        match=r"task-1: resources_exceed_policy: agent sandbox memory_mb=1024 \(task.toml\) exceeds sandbox profile "
        r"'harbor-standard''s max_memory_mb=512",
    ):
        await submit(service, request_body)
    assert not await runs(entity_store)


async def test_the_task_checks_notices_are_on_the_accept_response(service, request_body, run_preparer):
    """Each notice is named by its task, as a compose file's NET_ADMIN is."""
    _, spec = await service._resolve(TasksetRunInput.model_validate(request_body), "default")
    task_id = spec.tasks[0].id
    run_preparer.notices = {task_id: ["services.main.cap_add: NET_ADMIN isn't granted"]}

    accepted = await submit(service, request_body)
    assert f"{task_id}: services.main.cap_add: NET_ADMIN isn't granted" in accepted.status.warnings


async def test_the_default_resources_notice_is_on_the_accept_response(
    service, request_body, fake_task_jobs, harbor_config, monkeypatch
):
    """task-1 sets no resources. A keyed replay returns the stored status only."""
    request = TasksetRunInput.model_validate(request_body)
    pinned, spec = await service._resolve(request, "default")
    spec.tasks[0].spec.config = {"environment": {}}
    monkeypatch.setattr(service, "_resolve", AsyncMock(return_value=(pinned, spec)))
    profiles = dict(harbor_config.sandbox_profiles)
    profiles["harbor-standard"] = profiles["harbor-standard"].model_copy(update={"max_memory_mb": 1024})
    service._config.runs.harbor = harbor_config.model_copy(update={"sandbox_profiles": profiles})
    notice = (
        "1 task relies on default sandbox resources: task-1 agent cpus=1 memory_mb=1024. "
        "Set them in task.toml or pass --cpus/--memory-mb."
    )

    accepted = await submit(service, request_body)
    assert accepted.created is True and accepted.status.warnings == [notice]
    replay = await submit(service, request_body)
    assert replay.created is False and replay.status.warnings == []


@pytest.mark.parametrize("rejected", [0, 1], ids=["first-rejected", "second-rejected"])
async def test_a_rejected_task_stops_every_preparation(service, two_task_body, run_preparer, rejected):
    """Every task is checked before any task's builds are read."""
    tasks = ["task-1", "task-2"]
    run_preparer.reject = {tasks[rejected]: "gpu_unsupported"}
    with pytest.raises(TasksetRunResolutionError, match=f"{tasks[rejected]}: gpu_unsupported"):
        await submit(service, two_task_body)
    assert sorted(run_preparer.checked) == tasks and run_preparer.calls == []


async def test_a_replay_never_reads_images_again(service, request_body, fake_task_jobs, run_preparer, run_store):
    outcome = await submit(service, request_body)
    calls = len(run_preparer.calls)

    # Before the retry the task's images change (a moved tag, a newer build), then can't be prepared at all.
    run_preparer.with_verifier = {"task-1"}
    run_preparer.fail = {"task-1": "image_unavailable"}
    replay = await submit(service, request_body)
    assert replay.created is False and len(run_preparer.calls) == calls
    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    (environment,) = plan.task_environments
    assert environment.verifier is None and environment.agent.image_ref.startswith(
        "registry.invalid/fake/task-1-agent@"
    )


@pytest.mark.parametrize("miss_replay", [False, True], ids=["replay", "accept-conflict"])
async def test_an_ended_run_is_returned_as_is(
    service, request_body, fake_task_jobs, run_store, run_preparer, monkeypatch, miss_replay
):
    await submit(service, request_body)
    # The controller expired the run before the caller retried.
    await run_store.set_state(await run_store.find("default", "run-11f77762178b0e05"), phase=TasksetRunPhase.EXPIRED)
    prepared = len(run_preparer.calls)
    if miss_replay:
        # Stands in for a submit that raced the winner past the replay lookup: accept returns the winner's run.
        monkeypatch.setattr(service._store, "replay", AsyncMock(return_value=None))
    outcome = await submit(service, request_body)
    # Only the accept path prepares images again; this proves which path ran.
    assert (len(run_preparer.calls) > prepared) is miss_replay
    assert outcome.created is False and outcome.status.phase == TasksetRunPhase.EXPIRED
    assert outcome.status.warnings == []


class SlowPreparer:
    """Prepares every task after a pause, recording how many preparations ran at once."""

    def __init__(self, *, raise_for: str | None = None) -> None:
        self.raise_for = raise_for
        self.running = self.most_running = 0
        self.cancelled: list[str] = []

    async def check(self, task, **_):
        return PreparationCheck()

    async def __call__(self, task, recorded, **_):
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        try:
            await asyncio.sleep(0.01)
            if task.id == self.raise_for:
                raise RuntimeError(f"registry down for {task.id}")
            await asyncio.sleep(0.05)
            return SimpleNamespace(status="ready", environment=f"images of {task.id}")  # what submit reads
        except asyncio.CancelledError:
            self.cancelled.append(task.id)
            raise
        finally:
            self.running -= 1


async def prepare(service, preparer, count):
    service._preparer = preparer
    tasks = [SimpleNamespace(id=f"task-{i}") for i in range(count)]
    environments, _notices = await service._prepare_images(tasks, None, caller="user:alice", build_missing=True)
    return environments


async def test_images_are_prepared_ten_at_a_time_in_task_order(service):
    preparer = SlowPreparer()
    results = await prepare(service, preparer, 25)
    assert preparer.most_running == MAX_CONCURRENT_IMAGE_PREPARATIONS == 10
    assert results == [f"images of task-{i}" for i in range(25)]


async def test_a_failed_preparation_cancels_the_others_and_fails_submit(service):
    preparer = SlowPreparer(raise_for="task-3")
    with pytest.raises(RuntimeError, match="registry down for task-3"):
        await prepare(service, preparer, 25)
    assert preparer.cancelled and preparer.running == 0  # the in-flight ones were stopped, none left running


class _RecordingJobs:
    created: list = []

    def __init__(self, jobs, *, workspace: str) -> None:
        pass

    async def create(self, request) -> None:
        _RecordingJobs.created.append(request)

    async def get(self, name: str):
        return None


def _with_layers(service) -> None:
    service._config.runs.harbor = service._config.runs.harbor.model_copy(update={"agent_layers": True})


async def test_submit_starts_each_tasks_agent_layer_and_freezes_the_wait(
    service, two_task_body, run_store, monkeypatch
):
    """Each task's layer for the run's agent, once per task; the run's tasks wait for them until the plan says."""
    _RecordingJobs.created = []
    monkeypatch.setattr("nemo_evals.api.service.taskset_run_service.JobsServiceBuildJobs", _RecordingJobs)
    _with_layers(service)
    two_task_body["spec"]["target"] = {
        "kind": "harbor",
        "source": {"name": "codex"},
        "agent_kwargs": {"version": "0.162.1"},
    }

    outcome = await submit(service, two_task_body)

    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.agent_layers is not None
    assert plan.agent_layers.wait_until == service._clock() + timedelta(
        seconds=service._config.runs.harbor.agent_layer_wait_seconds
    )
    assert plan.agent_layers.wait_seconds is None  # every task's images were built: none waits for a later layer
    assert len(_RecordingJobs.created) == 2
    # The plan's own images stay the task's: a task runs on its layer only once the controller finds it ready.
    assert not any(environment.agent_preinstalled for environment in plan.task_environments)


async def test_a_run_with_unbuilt_tasks_plans_their_layers_for_the_controller(
    real_preparer, two_task_body, entity_store, run_store, monkeypatch, fake_task_jobs
):
    """No layer starts at submit (task-1's build recorded no image user to install as), yet the plan keeps layering
    on: task-2's images aren't built, and the controller starts its layer once they are."""
    _RecordingJobs.created = []
    monkeypatch.setattr("nemo_evals.api.service.taskset_run_service.JobsServiceBuildJobs", _RecordingJobs)
    _with_layers(real_preparer)
    two_task_body["spec"]["target"] = {
        "kind": "harbor",
        "source": {"name": "codex"},
        "agent_kwargs": {"version": "0.162.1"},
    }
    await build(entity_store, "task-1", "ready")

    outcome = await submit(real_preparer, two_task_body)

    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    harbor = real_preparer._config.runs.harbor
    assert plan.agent_layers is not None and plan.agent_layers.wait_seconds == harbor.agent_layer_wait_seconds
    assert _RecordingJobs.created == []


async def test_a_task_whose_setup_network_isnt_public_gets_no_layer(
    service, request_body, entity_store, published, run_store, monkeypatch
):
    """A layer installs in a Builder build, with more network than a restricted task's setup gets (AALGO-1225)."""
    head = await entity_store.get(TaskEntity, name="task-1", workspace="default")
    environment = {
        **head.spec.config.get("environment", {}),
        "network_mode": "allowlist",
        "allowed_hosts": ["pypi.org"],
    }
    closed = TaskEntity(
        name="closed",
        workspace="default",
        spec=head.spec.model_copy(
            update={"native_task_id": "closed", "config": {**head.spec.config, "environment": environment}}
        ),
    )
    closed, _, _ = await publish_revision(
        entity_store, entity_store, await entity_store.create(closed), TaskRevisionEntity
    )
    mixed = TasksetEntity(
        name="mixed",
        workspace="default",
        tasks=[*published[1].tasks, TaskRef(f"default/closed#{closed.content_hash}")],
    )
    await publish_revision(entity_store, entity_store, await entity_store.create(mixed), TasksetRevisionEntity)
    request_body["spec"]["tasks"] = "default/mixed"
    request_body["spec"]["target"] = {
        "kind": "harbor",
        "source": {"name": "codex"},
        "agent_kwargs": {"version": "0.162.1"},
    }
    _RecordingJobs.created = []
    monkeypatch.setattr("nemo_evals.api.service.taskset_run_service.JobsServiceBuildJobs", _RecordingJobs)
    _with_layers(service)

    outcome = await submit(service, request_body)

    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    # task-1's layer starts; closed's doesn't, and its trials install the agent in setup.
    assert plan.agent_layers is not None
    assert [request.description for request in _RecordingJobs.created] == ["Agent layer 1 of default/task-1"]


async def test_an_agent_that_installs_nothing_gets_no_layers(service, request_body, run_store, monkeypatch):
    _RecordingJobs.created = []
    monkeypatch.setattr("nemo_evals.api.service.taskset_run_service.JobsServiceBuildJobs", _RecordingJobs)
    _with_layers(service)

    outcome = await submit(service, request_body)

    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.agent_layers is None and _RecordingJobs.created == []


async def test_a_layer_that_cant_be_started_never_fails_the_submit(service, request_body, run_store, monkeypatch):
    class _DownJobs(_RecordingJobs):
        async def create(self, request) -> None:
            raise RuntimeError("jobs down")

    monkeypatch.setattr("nemo_evals.api.service.taskset_run_service.JobsServiceBuildJobs", _DownJobs)
    _with_layers(service)
    request_body["spec"]["target"] = {
        "kind": "harbor",
        "source": {"name": "codex"},
        "agent_kwargs": {"version": "0.162.1"},
    }

    outcome = await submit(service, request_body)

    plan = await run_store.load_plan(await run_store.find("default", outcome.status.run_id))
    assert plan.agent_layers is None
