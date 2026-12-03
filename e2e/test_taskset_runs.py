# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A Harbor taskset run on Kubernetes, end to end through ``nemo evals runs``.

Two submissions of the dataset in ``e2e/data/taskset_runs_dataset/``, recorded as ``test_1`` and ``test_2`` in the
evidence:

- test_1 submits it with ``--harbor-dir`` (Builder builds its images), waits for the run, and checks its task Jobs
  through the Jobs API, its scores, and the downloaded merged bundle.
- test_2 resubmits the taskset test_1 published, with ``--taskset``, and checks no image was rebuilt.

Every step is written to the evidence JSON as it happens; see ``RunDriver``.

The platform needs the taskset run controller, Builder with ``system/``-qualified registry and signing secrets,
and OpenSandbox. Run it with::

    uv run pytest e2e/test_taskset_runs.py --cluster-url http://127.0.0.1:18080 --feature taskset-runs -v

With auth on, add ``--access-token "$(nemo --context <context> auth token)"`` (or set ``NHX_E2E_ACCESS_TOKEN``): a
token that can create workspaces and outlives the run. Without one the test stops at once and prints the
``nemo auth login`` to run.

- ``NHX_E2E_WORKSPACE``: run in that workspace and keep it; warm, it reuses the ready images. Default: a new one.
- ``NHX_E2E_KUBE_CONTEXT``: the cluster's kubectl context. Adds the no-sandbox-left check, and saves sandbox
  diagnostics on failure; it needs cluster-wide read on ``batchsandboxes``. ``NHX_E2E_KUBE_NAMESPACE`` adds that
  namespace's events to them.
- ``NHX_E2E_WORKLOAD_TOKEN_EXCHANGE=true|false``: auth is on, and the cluster runs Jobs with workload token exchange
  on or off (the nightly's ``auth-on-exchange-*`` rows). Checks discovery agrees, and every Job pod ran as
  ``nemo-helix-jobs`` with the workload token (true) or without it, as the submitter (false); needs
  ``NHX_E2E_KUBE_CONTEXT``. To run those rows locally, see ``e2e/k8s/authentik-taskset-runs.md``.
- ``E2E_SERVICES_LOG_DIR``: where the evidence goes; default ``.pytest_cache/taskset-runs-e2e/``.
"""

import json
import os
import subprocess
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path

import pytest
from nemo_helix_ext.config.config import Config
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import AuthenticationError
from nemo_helix_plugin.client.oidc import discover_nhx_config
from nemo_helix_plugin.jobs.api_factory import ContainerSpec, CPUExecutionProviderSpec, HelixJobSpec, HelixJobStep
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nhx.testing import NemoRun
from nhx.testing.e2e import wait_for_platform_job

from e2e.taskset_runs_driver import (
    BUDGET,
    PYTEST_TIMEOUT,
    Evidence,
    RunDriver,
    build_jobs,
    check_bundle,
    check_cancelled_while_queued,
    check_foreign_job_cancel,
    check_run,
    check_scores,
    check_snapshot,
    check_snapshot_unchanged,
    check_task_jobs,
    check_workload_discovery,
    check_workload_identity,
    cli_contexts,
    evidence_dir,
    login_hint,
    token_subject,
)

pytestmark = [
    pytest.mark.feature("taskset-runs"),
    pytest.mark.platform("kubernetes"),
    pytest.mark.timeout(PYTEST_TIMEOUT),  # see RunDriver: it must never fire
]

#: Step caps, in seconds, within BUDGET.
# Ten kind copies in Actions run 42940499475: nearest-rank p95 was 78/102/95 s, respectively.
# Use 3x p95, rounded up to whole minutes; test_2's cap covers submit and wait together.
TEST_1_SUBMIT_CAP = 240  # publish, and build 3 images in a fresh workspace
RUN_CAP = 360
TEST_2_CAP = 300
#: How long a cancel-paths ``slow`` task's oracle sleeps (its ``solve.sh``): its Job stays active while the test
#: cancels around it.
SLOW_SECONDS = 180

#: Two Harbor tasks: ``solved`` (shared verifier, oracle right) and ``unsolved`` (separate verifier, oracle wrong).
DATASET = Path(__file__).parent / "data" / "taskset_runs_dataset"
#: Cancel paths: ``slow-1`` and ``slow-2`` hold the creator's 2 slots; ``quick`` is the run that queues behind them.
CANCEL_DATASET = Path(__file__).parent / "data" / "taskset_runs_cancel_dataset"


@pytest.fixture
def budget() -> float:
    """The test's one end time. Requested first, so creating the workspace counts against it."""
    return time.monotonic() + BUDGET


@pytest.fixture
def authed(client: NemoClient) -> None:
    """Fails at once, with the login to run, when the cluster wants a token this run doesn't have."""
    try:
        WorkspacesClient.from_client(client).list_workspaces().page()  # raises on the status
        return
    except AuthenticationError:
        pass  # failed below, outside the handler, so the report shows only the hint
    pytest.fail(login_hint(client.base_url, cli_contexts(Config.get_default_config_path())), pytrace=False)


@pytest.fixture
def evidence(request: pytest.FixtureRequest, record_property: Callable[[str, object], None]) -> Evidence:
    evidence = Evidence(evidence_dir(Path(request.config.rootpath)))
    record_property("evidence", str(evidence.path))
    print(f"evidence: {evidence.path}")
    return evidence


@pytest.fixture
def driver(
    request: pytest.FixtureRequest,
    budget: float,
    authed: None,  # before `workspace`, whose create would fail on a bare 401
    nemo_run: NemoRun,
    client: NemoClient,
    workspace: str,
    evidence: Evidence,
) -> RunDriver:
    fresh = not (request.config.getoption("--workspace") or os.environ.get("NHX_E2E_WORKSPACE"))
    evidence.record(workspace=workspace, fresh_workspace=fresh)
    failed_before = request.session.testsfailed
    driver = RunDriver(
        nemo_run,
        client,
        workspace,
        evidence,
        end=budget,
        failed=lambda: request.session.testsfailed > failed_before,
        kube_context=os.environ.get("NHX_E2E_KUBE_CONTEXT"),
        kube_namespace=os.environ.get("NHX_E2E_KUBE_NAMESPACE"),
    )
    # Registered before any submit, and torn down before `workspace` deletes the workspace.
    request.addfinalizer(driver.cancel_open)
    return driver


@pytest.mark.taskset_runs_e2e
def test_taskset_run_on_kubernetes(
    driver: RunDriver,
    subtests: pytest.Subtests,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    fresh = driver.evidence.data["fresh_workspace"]
    exchange = {"true": True, "false": False}.get(os.environ.get("NHX_E2E_WORKLOAD_TOKEN_EXCHANGE", ""))
    if exchange is not None:  # before anything else: in the wrong mode the row would pass while proving nothing
        discovery = discover_nhx_config(driver.client.base_url)
        driver.evidence.record(workload_token_exchange=discovery.workload_token_exchange_enabled)
        check_workload_discovery(discovery, exchange=exchange)
    # The nightly's report warns when a green step used more than half its cap.
    driver.evidence.record("test_1", caps_s={"submit": TEST_1_SUBMIT_CAP, "run": RUN_CAP})
    driver.evidence.record("test_2", caps_s={"submit": TEST_2_CAP, "run": TEST_2_CAP})
    # The identity check needs every Job's pods, but a succeeded step's pods go with its Job: sample from before the
    # submit, which waits out the image builds, until the run is done.
    submitted_at = datetime.now(UTC)  # image builds created from here on are this submit's, not cache hits
    with driver.sampling_job_pods() if exchange is not None else nullcontext():
        run_id = driver.submit("test_1", "--harbor-dir", str(DATASET), "--agent", "oracle", cap=TEST_1_SUBMIT_CAP)
        record_property("run_id", run_id)
        taskset_ref = driver.evidence.data["test_1"].get("taskset_ref")
        assert taskset_ref, "[submit] `runs submit` printed no published taskset"
        before = driver.snapshot(taskset_ref)
        driver.evidence.record("test_1", run_id=run_id, image_builds=before)
        check_snapshot(before, fresh=fresh)

        status = driver.wait("test_1", run_id, cap=RUN_CAP)  # outside the subtests: every step needs a finished run
    task_jobs = {task.name: task.task.job if task.task else None for task in status.tasks}
    driver.evidence.record("test_1", task_jobs=task_jobs, bundle_job=status.bundle)
    record_property("task_jobs", task_jobs)
    check_run(status)

    if exchange is not None:
        with subtests.test("workload identity"):
            pods = driver.job_pods()  # every Job pod sampled since before the submit
            driver.evidence.record("test_1", job_pods=pods)
            assert os.environ.get("NHX_E2E_KUBE_CONTEXT"), "[identity] needs NHX_E2E_KUBE_CONTEXT"
            # The credential the CLI and SDK submitted with: the e2e fixtures resolve it into NHX_ACCESS_TOKEN.
            token = os.environ.get("NHX_ACCESS_TOKEN")
            submitter = token_subject(token) if token else None
            # The run's own Jobs, each needing a pod seen, every attempt from the records: a retry that succeeded
            # must not hide one that ran as someone else. Its task Jobs, each bundle attempt, and each default-platform
            # image-build attempt up to the build the submit followed (all of them in a workspace made for this
            # test, else those created since the submit, not cache hits). A task Job's retries share its name: every
            # pod seen for it is checked.
            attempts = driver.build_attempts(taskset_ref)
            since = None if fresh else submitted_at
            jobs = {job for job in task_jobs.values() if job} | build_jobs(attempts, since, upto=before)
            jobs |= driver.bundle_jobs(run_id, status.bundle)
            # Plus any other run Job (`<run_id>-…`) that had a pod.
            jobs |= {pod.job for pod in pods if pod.job.startswith(f"{run_id}-")}
            driver.evidence.record("test_1", submitter=submitter, identity_jobs=sorted(jobs))
            check_workload_identity(pods, exchange=exchange, jobs=jobs, submitter=submitter)

    if exchange:
        with subtests.test("sibling job cannot access the image build"):
            build_job = next(build.job for build in before.values() if build.job)
            _check_sibling_job_denied(driver, build_job)

    with subtests.test("task jobs"):
        jobs, attempts = driver.task_jobs(status)
        driver.evidence.record("test_1", task_job_attempts=attempts)
        check_task_jobs(status, jobs, attempts)

    results = driver.results(run_id)
    with subtests.test("scores"):
        driver.evidence.record("test_1", rewards=check_scores(results))

    with subtests.test("bundle"):
        out = driver.cli("evals", "runs", "download", run_id, "-o", str(tmp_path / "bundle"), cap=120)
        assert out.returncode == 0, f"[bundle] `runs download` exited {out.returncode}: {out.stderr.strip()}"
        check_bundle(tmp_path / "bundle" / "agent-eval-results", results)

    with subtests.test("no sandbox left"):
        context = os.environ.get("NHX_E2E_KUBE_CONTEXT")
        if not context:
            pytest.skip("NHX_E2E_KUBE_CONTEXT is not set; the nightly sets it")
        left = subprocess.run(
            ["kubectl", "--context", context, "get", "batchsandboxes", "-A", "-l", f"nemo-run={run_id}", "-o", "name"],
            capture_output=True,
            text=True,
            timeout=driver.sec_left(30),
            check=False,
        )
        assert left.returncode == 0, f"[dispatch] kubectl failed: {left.stderr.strip()}"
        assert not left.stdout.strip(), f"[dispatch] sandboxes left behind: {left.stdout.split()}"

    with subtests.test("resubmit by taskset"):
        test_2_end = time.monotonic() + TEST_2_CAP
        driver.evidence.record("test_2", taskset_ref=taskset_ref)  # test_2's output never prints it
        test_2_run = driver.submit("test_2", "--taskset", taskset_ref, "--agent", "oracle", cap=TEST_2_CAP)
        test_2_status = driver.wait("test_2", test_2_run, cap=max(test_2_end - time.monotonic(), 1))
        check_run(test_2_status)
        test_2_results = driver.results(test_2_run)
        driver.evidence.record("test_2", rewards=check_scores(test_2_results))
        after = driver.snapshot(taskset_ref)
        check_snapshot_unchanged(before, after)
        driver.evidence.record("test_2", builds_unchanged=True)


_CHECK_SIBLING_JOB = """
import asyncio
import sys

from nemo_evals.image_builds.models import TaskImageBuildEntity, build_entity_name
from nemo_evals.image_builds.runner import TaskImageBuildSpec
from nemo_evals.image_builds.runtime import RuntimeBuildRecords
from nemo_helix_plugin.client.constants import is_workload_identity_token_file_set
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.client_provider import get_async_task_nemo_client


async def check():
    assert is_workload_identity_token_file_set()
    spec = TaskImageBuildSpec.model_validate_json(sys.argv[1])
    async with get_async_task_nemo_client("evals") as client:
        records = RuntimeBuildRecords(client, spec)
        build = TaskImageBuildEntity(
            name=build_entity_name(spec.revision_digest, spec.attempt),
            workspace=spec.workspace,
            task=f"{spec.workspace}/{spec.task}",
            revision_digest=spec.revision_digest,
            attempt=spec.attempt,
            job="sibling",
            status="failed",
        )
        for operation in (records.load, lambda: records.save(build)):
            try:
                await operation()
            except PermissionDeniedError as exc:
                assert exc.detail == "This job is not assigned to the image build.", str(exc)
            else:
                raise AssertionError("The sibling job accessed the image build")


asyncio.run(check())
"""


def _check_sibling_job_denied(driver: RunDriver, build_job_name: str) -> None:
    """Submit the builder's spec under a different Jobs identity in the same workspace."""
    client = driver.sdk()
    jobs = JobsClient.from_client(client)
    build_job = jobs.get_job(workspace=driver.workspace, name=build_job_name).data()
    executor = build_job.platform_spec.steps[0].executor
    assert isinstance(executor, CPUExecutionProviderSpec)
    assert executor.container is not None
    probe = jobs.create_job(
        workspace=driver.workspace,
        body=CreateHelixJobRequest(
            source=build_job.source,
            spec=build_job.spec,
            custom_fields=build_job.custom_fields,
            platform_spec=HelixJobSpec(
                steps=[
                    HelixJobStep(
                        name="check-image-build-access",
                        executor=CPUExecutionProviderSpec(
                            profile=executor.profile,
                            provider="cpu",
                            container=ContainerSpec(
                                image=executor.container.image,
                                entrypoint=["python", "-c"],
                                command=[_CHECK_SIBLING_JOB, json.dumps(build_job.spec)],
                            ),
                            resources=executor.resources,
                        ),
                    ),
                ]
            ),
        ),
    ).data()
    result = wait_for_platform_job(
        client, probe.name, driver.workspace, timeout=driver.sec_left(120), image_pull_timeout=driver.sec_left(120)
    )
    assert result.status == "completed", (result.name, result.status, result.error_details)


def _created_ref(driver: RunDriver, dataset: Path, tasks: str) -> str:
    """Publish ``tasks`` of ``dataset`` as a taskset and build its images; return its ref."""
    since = datetime.now(UTC)
    out = driver.cli("evals", "tasksets", "create", "--harbor-dir", str(dataset), "--tasks", tasks, cap=120)
    assert out.returncode == 0, f"[build] `tasksets create` exited {out.returncode}: {out.stderr.strip()}"
    ref = out.stdout.strip().splitlines()[-1]  # without --json the last line is the ref
    try:
        built = driver.cli("evals", "tasksets", "build-images", ref, "--wait", cap=900)
    except subprocess.TimeoutExpired as exc:  # a failed build Job can leave the wait hanging; name it if there is one
        if failure := driver.build_failure("build", since, driver.taskset_builds(ref)):
            raise AssertionError(failure) from exc
        raise
    if built.returncode != 0 and (failure := driver.build_failure("build", since, driver.taskset_builds(ref))):
        raise AssertionError(failure)
    assert built.returncode == 0, f"[build] `build-images {ref}` exited {built.returncode}: {built.stdout[-2000:]}"
    return ref


@pytest.mark.taskset_runs_cancel_e2e
@pytest.mark.feature("taskset-runs", "taskset-runs-cancel")  # needs the per-creator cap of 2 (taskset-runs.yaml)
def test_taskset_run_cancel_paths(driver: RunDriver) -> None:
    """E1: a run cancelled while queued never creates a task Job. C3: a task Job cancelled from outside fails only
    its task, and the run completes over the rest.

    Run H's two slow tasks hold both of the creator's slots, so run Q waits. Each cancel waits for its precondition
    (Q still queued, H's Job active) rather than sleeping a fixed time.
    """
    hold_ref = _created_ref(driver, CANCEL_DATASET, "slow-1,slow-2")  # images first: building after H starts would let
    queue_ref = _created_ref(driver, CANCEL_DATASET, "quick")  # H's tasks finish before Q is even submitted

    hold = driver.submit("hold", "--taskset", hold_ref, "--agent", "oracle", cap=120)
    held = driver.wait_for(
        "cancel",
        f"both task Jobs of {hold} active",
        lambda: driver.status(hold),
        lambda status: [task.task.job_status if task.task else None for task in status.tasks] == ["active"] * 2,
        cap=600,
    )
    hold_jobs = [task.task.job for task in held.tasks if task.task and task.task.job]

    queued = driver.submit("e1", "--taskset", queue_ref, "--agent", "oracle", cap=120)
    driver.wait_for(  # status lists the taskset's tasks before their rows exist, as task=None
        "cancel",
        f"{queued}'s task row",
        lambda: driver.status(queued),
        lambda s: bool(s.tasks) and s.tasks[0].task is not None,
        cap=60,
    )
    driver.pause(10)  # two controller cycles (interval_seconds 5): a slot would have been given by now
    still = driver.status(queued)
    row = still.tasks[0].task
    assert row is not None and row.phase in {"image_preparing", "image_ready"} and not row.job, (
        f"[cancel] {queued} got a slot while {hold} held both: {row}"
    )
    statuses = {job: driver.job_status(job) for job in hold_jobs}  # None: the Jobs API didn't find it
    assert all(status == "active" for status in statuses.values()), (
        f"[cancel] H's Jobs ended before E1's cancel: {statuses}"
    )
    out = driver.cli("evals", "runs", "cancel", queued, "--json", cap=30)
    assert out.returncode == 0, f"[cancel] `runs cancel {queued}` exited {out.returncode}: {out.stderr.strip()}"
    cancelled = driver.wait("e1", queued, cap=120)
    jobs, _ = driver.task_jobs(cancelled)
    check_cancelled_while_queued(cancelled, jobs)

    assert driver.job_status(hold_jobs[0]) == "active", f"[cancel] {hold_jobs[0]} ended before C3's cancel"
    out = driver.cli("jobs", "cancel", hold_jobs[0], cap=30)
    assert out.returncode == 0, f"[cancel] `jobs cancel {hold_jobs[0]}` exited {out.returncode}: {out.stderr.strip()}"
    driver.evidence.record("c3", run_id=hold, cancelled_job=hold_jobs[0])
    driver.wait("hold", hold, cap=SLOW_SECONDS + 300)
    results = driver.results(hold, stage="cancel")
    check_foreign_job_cancel(results, hold_jobs[0])
