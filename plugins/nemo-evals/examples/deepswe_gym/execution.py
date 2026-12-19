# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the approved customer example through the SDK without Kubernetes credentials."""

import hashlib
import json
from pathlib import Path

from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest, FilesetPurpose
from nemo_helix_plugin.jobs.client import JobsClient

from .deepswe import PILOT, DeadlineBudget, digest, discover
from .driver import WORKSPACE, Run, Timing, anchored_clock, validate_run_id
from .reconcile import check_cleanup, reconcile
from .submit import approved_refs, golden_request, require_workspace, submit_once


def manual_timing(slot, started, now, *, budget=DeadlineBudget()):
    return Timing.create(
        slot_at=slot,
        started_at=started,
        claim_time=now,
        startup_s=1800,
        clock_skew_s=30,
        termination_grace_s=30,
        preclaim_s=600,
        driver_termination_allowance_s=300,
        recovery_s=3600,
        budget=budget,
    )


def load_approval(path: Path, sha: str):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError("Unapproved input")
    approval = json.loads(raw)
    tasks, mapping = discover(approval["rows"], tuple(x["task_id"] for x in approval["mapping"]))
    if mapping != approval["mapping"] or digest(approval["files"]) != approval["digest"]:
        raise ValueError("Unexpected task mapping or environment digest")
    return approval, tasks


def approved_request(approval, sha, profile, run_id, timing, *, build=golden_request, **options):
    validate_run_id(run_id)
    if build is golden_request and (profile != "deepswe-golden" or "runtime/codex.tar.gz" in approval["files"]):
        raise ValueError("Expected a model-free package and profile")
    return build(
        WORKSPACE,
        profile,
        run_id,
        "deepswe-env-" + sha[:16],
        "deepswe-tasks-" + sha[:16],
        approval["digest"],
        approval["concurrency"],
        start_not_after=timing.start_not_after,
        output_location="output-" + run_id,
        **options,
    )


def start_evaluation(client, run, tasks, request, sha, *, before_submit=None):
    """Resolve a lost reply without ever reissuing either write. Recovery does no setup."""
    if request is None:
        return run.resolve(None)
    refs = approved_refs(client, "deepswe-tasks-" + sha[:16], tasks)
    request.spec["tasks"] = [r.root for r in refs]
    FilesClient.from_client(client).with_options(
        timeout=run.remaining(), retry=RetryPolicy(max_retries=0)
    ).create_fileset(
        workspace=WORKSPACE,
        body=CreateFilesetRequest(name=request.output_location, purpose=FilesetPurpose.GENERIC),
    ).data()
    if before_submit is not None:
        before_submit()
    return run.resolve(lambda timeout: submit_once(client, WORKSPACE, request, timeout=timeout))


def run_golden(client, approval_path, sha, run_id, profile, directory, *, report=None):
    """Submit an opt-in golden smoke or check a completed driver report without writing."""
    clock = anchored_clock()
    now = int(clock())
    timing = manual_timing(now, now, now)
    require_workspace(client, WORKSPACE)
    approval, tasks = load_approval(approval_path, sha)
    if tuple(row["task_id"] for row in approval["rows"]) != PILOT or approval["concurrency"] != 3:
        raise ValueError("Expected the three approved golden tasks at concurrency three")
    request = approved_request(approval, sha, profile, run_id, timing)
    run = Run.from_client(client, run_id, timing, clock=clock)
    if report is not None:
        saved = json.loads(report.read_bytes())
        expected = dict(workspace=WORKSPACE, run_id=run_id, verdict="complete", expected=3, conclusive=3, solved=3)
        if (
            any(saved.get(k) != v for k, v in expected.items())
            or saved.get("approval_sha256", sha) != sha
            or not saved.get("job_id")
            or not saved.get("attempt_id")
        ):
            raise ValueError("Expected the original completed golden report")
        run.job_id, run.attempt_id = saved["job_id"], saved["attempt_id"]
        parent = run.resolve()
    else:
        try:
            parent = start_evaluation(client, run, tasks, request, sha)
            parent = run.wait(parent)
        except (Exception, KeyboardInterrupt):
            if run.job_id:
                run.until = timing.driver_deadline_at
                run.cancel(JobsClient.from_client(client))
            raise
    target = parent.spec["target"]
    if (
        parent.status != "completed"
        or target["concurrency"] != 3
        or target["environment"] != request.spec["target"]["environment"]
        or target["env_vars"]["NHX_GYM_ENVIRONMENT_SHA256"] != approval["digest"]
    ):
        raise ValueError("Golden Job does not match the approved environment")
    result, teardown = reconcile(client, run, parent, tasks, directory, live=False)
    if result["verdict"] != "complete" or not check_cleanup(teardown, 3, live=False):
        raise ValueError("Incomplete golden checkpoint or cleanup evidence")
    return dict(result, job_id=run.job_id, attempt_id=run.attempt_id)
