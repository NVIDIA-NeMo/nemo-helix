# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Manual regression matrix for a Gym upgrade: agent/resources-server pairs run as Evals jobs.

Each case submits one bundled example task through the platform with a mock policy model and passes
when the job completes and persists one trial with a numeric Gym reward. Rewards are not compared
with a baseline: the mock model answers the same text to every prompt, so a pass shows that Gym can
start and grade the pair, not that a model scores well. By default the cases are the pinned pairs
listed in ``e2e/gym_matrix/overrides.json``; run them before and after a Gym bump and compare.

Start it through the launcher in ``plugins/nemo-evals/scripts/gym-matrix``, which extracts the Gym
package's configs and datasets and sets the variables below.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from nemo_evals.jobs.agent_spec import GymAgentSource, GymRunnerTarget
from nemo_evals.shared.metric_bundles.bundles import bundle_metric
from nemo_evals.shared.metric_bundles.inline import InlineMetricBundlePackager
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceRequest
from nhx.testing import short_unique_name
from nhx.testing.e2e import wait_for_platform_job
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric, discover_gym_tasks

from e2e.gym_matrix.pairs import GymMatrixPair, pairs_for_run
from e2e.test_evaluator_plugin import (
    _bundle_trials,
    _chat_completion,
    _cleanup_evaluator_job,
    _create_ready_mock_model,
    _download_agent_eval_bundle,
    _internal_model_route,
    _submit_agent_eval_job,
)

#: Opt-in switch that keeps normal E2E and CI runs from collecting this matrix.
RUN_ENV = "NEMO_GYM_RUN_PLATFORM_MATRIX"

#: Directory holding the Gym package's ``resources_servers`` tree (configs and example datasets).
RESOURCES_ROOT_ENV = "NEMO_GYM_RESOURCES_ROOT"

#: Optional comma-separated filter: pair IDs, resources servers, agent instances or agent components.
CASES_ENV = "NEMO_GYM_MATRIX_CASES"

#: ``pinned`` (default) runs the pinned regression pairs; ``all`` runs every declared pair that is not skipped.
#: Ignored when a filter is given.
TIER_ENV = "NEMO_GYM_MATRIX_TIER"

#: Set to 1 to leave a failed case's job, and the workspace holding it, in place so its pod can be read.
#: Delete them by hand afterwards.
KEEP_FAILED_JOBS_ENV = "NEMO_GYM_MATRIX_KEEP_FAILED_JOBS"
KEEP_FAILED_JOBS = os.environ.get(KEEP_FAILED_JOBS_ENV) == "1"

#: Seconds to wait for each submitted job to finish.
JOB_TIMEOUT_ENV = "NEMO_GYM_MATRIX_JOB_TIMEOUT"

# Without the opt-in the module is skipped before any import-time work reads the Gym package.
if os.environ.get(RUN_ENV) != "1":
    pytest.skip(
        f"manual-only matrix; start it with the gym-matrix launcher or set {RUN_ENV}=1",
        allow_module_level=True,
    )

pytestmark = [pytest.mark.container_only, pytest.mark.gym_matrix]


def _resources_root() -> Path:
    """Return the directory of the Gym package's resources servers that the launcher extracted."""
    configured = os.environ.get(RESOURCES_ROOT_ENV)
    if not configured:
        raise RuntimeError(f"{RESOURCES_ROOT_ENV} is not set; start the matrix with the gym-matrix launcher")
    root = Path(configured).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"{RESOURCES_ROOT_ENV}={configured!r} is not a directory")
    return root


RESOURCES_ROOT = _resources_root()

# Pairs are read at import time because they are the pytest parameter source.
PAIRS = pairs_for_run(RESOURCES_ROOT, requested=os.environ.get(CASES_ENV, ""), tier=os.environ.get(TIER_ENV, "pinned"))

PARAMETERS = [
    pytest.param(pair, id=pair.id, marks=pytest.mark.skip(reason=pair.skip_reason))
    if pair.skip_reason
    else pytest.param(pair, id=pair.id)
    for pair in PAIRS
]


@pytest.fixture(scope="module")
def matrix_workspace(client: NemoClient) -> Iterator[str]:
    """Isolate every case of one worker in a workspace of its own."""
    workspaces = WorkspacesClient.from_client(client)
    name = short_unique_name("e2e-gym-matrix")
    try:
        workspaces.create_workspace(body=CreateWorkspaceRequest(name=name)).data()
        yield name
    finally:
        # A cleanup failure must not hide the failure that came first. With failed jobs kept for
        # inspection the workspace holding them stays too.
        if not KEEP_FAILED_JOBS:
            try:
                workspaces.delete_workspace(name=name).data()
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture(scope="module")
def matrix_client(client: NemoClient, matrix_workspace: str) -> NemoClient:
    """Return a client scoped to the worker's workspace, with a timeout that covers slow platform calls."""
    return client.with_workspace(matrix_workspace).with_options(timeout=900.0)


@pytest.fixture(scope="module")
def matrix_model_name(client: NemoClient, matrix_workspace: str) -> str:
    """Register the mock policy model that every case in this worker shares."""
    name = short_unique_name("gym-matrix")
    try:
        _create_ready_mock_model(
            client,
            workspace=matrix_workspace,
            name=name,
            mock_response_body=_chat_completion("NeMo Helix Gym matrix smoke response."),
        )
    except pytest.skip.Exception as skipped:
        # The shared helper skips when the platform lacks mock-provider mode. Every case would then skip
        # and the run would exit 0 having tested nothing, so fail it instead.
        pytest.fail(f"cannot register the mock policy model every case needs: {skipped}", pytrace=False)
    return name


def _task_payloads(dataset: Path) -> list[dict[str, object]]:
    """Turn the first row of a bundled example dataset into an agent-evaluate task."""
    # One row is enough to show the pair starts and grades; the matrix is about breadth.
    tasks = discover_gym_tasks(dataset)[:1]
    if not tasks:
        raise ValueError(f"Gym discovered no tasks in {dataset}")
    reward = bundle_metric(GymRewardMetric(), InlineMetricBundlePackager()).model_dump(mode="json")
    return [
        {
            "id": task.id,
            "intent": task.intent,
            "inputs": task.inputs or {},
            "reference": task.reference or {},
            "metrics": [reward],
            "metadata": [{"key": key, "value": value} for key, value in (task.metadata or {}).items()],
        }
        for task in tasks
    ]


def _target(pair: GymMatrixPair, *, workspace: str, model_name: str) -> GymRunnerTarget:
    """Build the target that runs exactly the pair's own config."""
    hydra_params: dict[str, Any] = {
        "policy_base_url": _internal_model_route(workspace, model_name),
        "policy_api_key": "not-used-mock-provider",
        "policy_model_name": model_name,
    }
    # Judge and reward models answer through the same mock route; only the Gym wiring is under test.
    for model_server in pair.model_servers:
        hydra_params[model_server] = {
            "responses_api_models": {
                "inference_provider": {
                    "entrypoint": "app.py",
                    "base_url": "${policy_base_url}",
                    "api_key": "${policy_api_key}",
                    "model": "${policy_model_name}",
                }
            }
        }
    return GymRunnerTarget(
        source=GymAgentSource(component=pair.agent_instance, config=pair.config),
        resources_server=pair.selector,
        # The config already binds its own resources server.
        bind_resources_server=False,
        num_repeats=1,
        concurrency=1,
        startup_timeout_s=300,
        collection_timeout_s=300,
        hydra_params=hydra_params,
    )


def _job_diagnostics(client: NemoClient, workspace: str, job_name: str) -> str:
    """Collect the job's status and the tail of its logs for an assertion message."""
    jobs = JobsClient.from_client(client)
    details: list[str] = []
    # Diagnostics are best-effort, but a failure to fetch them should show rather than vanish.
    try:
        details.append(str(jobs.get_job_status(name=job_name, workspace=workspace).data()))
    except Exception as error:  # noqa: BLE001
        details.append(f"Could not retrieve job status: {error}")
    try:
        logs = list(jobs.list_job_logs(name=job_name, workspace=workspace).items())
        # A structured log line puts its exception last, so keep the end of a long message, not the start.
        details.extend(entry.message[-1200:] for entry in logs[-20:])
    except Exception as error:  # noqa: BLE001
        details.append(f"Could not retrieve job logs: {error}")
    return "\n".join(details)[-8000:]


@pytest.mark.parametrize("pair", PARAMETERS)
@pytest.mark.timeout(1800)
def test_gym_pair_runs_as_evals_job(
    matrix_client: NemoClient,
    matrix_workspace: str,
    matrix_model_name: str,
    tmp_path: Path,
    pair: GymMatrixPair,
) -> None:
    """Run one declared pair through the platform and check its trial and reward."""
    job_timeout = float(os.environ.get(JOB_TIMEOUT_ENV, "900"))
    if job_timeout <= 0:
        raise ValueError(f"{JOB_TIMEOUT_ENV} must be positive")

    dataset = RESOURCES_ROOT / pair.resources_server / "data" / "example.jsonl"
    if not dataset.is_file():
        raise FileNotFoundError(f"{pair.id} has no bundled example dataset at {dataset}")

    target = _target(pair, workspace=matrix_workspace, model_name=matrix_model_name)
    job_name = _submit_agent_eval_job(
        matrix_client,
        matrix_workspace,
        {"tasks": _task_payloads(dataset), "target": target.model_dump(mode="json")},
    )
    failed = False
    try:
        job = wait_for_platform_job(matrix_client, job_name, matrix_workspace, timeout=job_timeout)
        assert job.status.lower() == "completed", (
            f"{pair.id}: job {job_name} ended {job.status!r}\n"
            f"{_job_diagnostics(matrix_client, matrix_workspace, job_name)}"
        )

        # A completed job is not enough: the resources server must have graded the rollout.
        trials = _bundle_trials(_download_agent_eval_bundle(matrix_client, matrix_workspace, job_name, tmp_path))
        assert len(trials) == 1, f"{pair.id}: expected one trial from job {job_name}, got {len(trials)}"
        trial = trials[0]
        assert trial.get("status") == "completed", f"{pair.id}: trial ended {trial.get('status')!r}: {trial}"
        reward = (trial.get("metadata") or {}).get("reward")
        assert isinstance(reward, int | float) and not isinstance(reward, bool), (
            f"{pair.id}: Gym reward is not numeric: {reward!r}"
        )
    except BaseException:
        failed = True
        raise
    finally:
        # Free the job's resources before the next case starts, unless the failed job is wanted for inspection.
        if not (failed and KEEP_FAILED_JOBS):
            _cleanup_evaluator_job(matrix_client, job_name)
