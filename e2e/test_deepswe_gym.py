# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in smoke. Check a claimed Kubernetes run or submit one model-free diagnostic."""

import hashlib
import json
import os
import time
from pathlib import Path

import pytest
from nemo_helix_plugin.jobs.client import JobsClient

from e2e.deepswe import WORKSPACE, Run, approved_refs, discover, golden_request, manual_timing, submit_once

BUDGET = manual_timing(0, 0, 600)
pytestmark = [
    pytest.mark.feature("deepswe-gym"),
    pytest.mark.platform("kubernetes"),
    pytest.mark.external_network,
    pytest.mark.timeout(BUDGET.pytest_timeout_s),
]


def test_smoke_golden(client, request):
    """No automatic workspace, publication, credentials or inference."""
    from deepswe_gym.reconcile import bundle_scores

    if request.config.getoption("--workspace") != WORKSPACE:
        pytest.fail("Use --workspace deepswe-e2e")
    client = client.with_workspace(WORKSPACE)
    raw = Path(os.environ["DEEPSWE_APPROVAL"]).read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    assert sha == os.environ["DEEPSWE_APPROVAL_SHA256"]
    record = json.loads(raw)
    assert len(record["rows"]) == record["concurrency"] == 3
    tasks, mapping = discover(record["rows"], [m["task_id"] for m in record["mapping"]])
    assert mapping == record["mapping"]
    run_id = os.environ["DEEPSWE_RUN_ID"]
    refs = approved_refs(client, "deepswe-tasks-" + sha[:16], tasks)
    job_request = golden_request(
        WORKSPACE, os.environ["DEEPSWE_PROFILE"], run_id, "deepswe-env-" + sha[:16], refs, record["digest"], 3
    )
    now = int(time.time())
    run = Run.from_client(client, run_id, manual_timing(now, now, now))
    jobs = JobsClient.from_client(client)
    if os.environ.get("DEEPSWE_DIAGNOSTIC") == "1":
        try:
            parent = run.resolve(lambda timeout: submit_once(client, WORKSPACE, job_request, timeout=timeout))
            parent = run.wait(parent)
        except BaseException:
            if run.job_id:
                run.until = run.times.driver_deadline_at
                run.cancel(jobs)
            raise
    else:
        # Acceptance must have been submitted in the dedicated Kubernetes Job.
        report = json.loads(Path(os.environ["DEEPSWE_REPORT"]).read_text())
        assert report["workspace"] == WORKSPACE and report["run_id"] == run_id and report["verdict"] == "complete"
        assert report["expected"] == report["conclusive"] == report["solved"] == 3
        run.job_id = report["job_id"]
        run.attempt_id = report["attempt_id"]
        parent = run.resolve()
    assert parent.status == "completed"
    assert parent.spec["target"]["model_type"] == "none"
    ids = [t.id for t in tasks]
    assert bundle_scores(jobs.with_options(timeout=run.remaining()), parent.id, ids) == dict.fromkeys(ids, 1)
