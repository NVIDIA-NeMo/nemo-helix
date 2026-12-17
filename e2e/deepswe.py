# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Kubernetes entry point for a claimed DeepSWE run or read-only submission recovery."""

import argparse
import hashlib
import json
import logging
import os
import signal
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from kubernetes import client as kube
from kubernetes import config
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import NemoHTTPError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest, FilesetPurpose
from nemo_helix_plugin.jobs.client import JobsClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/nemo-evals/examples"))
from deepswe_gym.claims import Claims, validate_owner  # noqa:E402
from deepswe_gym.deepswe import discover  # noqa:E402
from deepswe_gym.driver import (  # noqa:E402
    WORKSPACE,
    NotSubmitted,
    Run,
    SubmissionUnknown,
    Timing,
    TransitionError,
    anchored_clock,
)
from deepswe_gym.reconcile import atomic_report, check_cleanup, reconcile  # noqa:E402
from deepswe_gym.submit import approved_refs, golden_request, submit_once  # noqa:E402


def manual_timing(slot, started, now):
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
    )


def owner_timing(env, batch, slot, now):
    if env.get("NHX_WORKSPACE") != WORKSPACE or not all(
        env.get(k) for k in ("DRIVER_NAMESPACE", "DRIVER_JOB_NAME", "DRIVER_JOB_UID")
    ):
        raise ValueError("Missing driver identity or dedicated workspace")
    name = env["DRIVER_JOB_NAME"]
    job = batch.read_namespaced_job(name, env["DRIVER_NAMESPACE"])
    validate_owner(job, name, env["DRIVER_JOB_UID"], recovery=False)
    if not job.status.start_time or job.metadata.owner_references:
        raise ValueError("Expected a started manual Job")
    timing = manual_timing(slot, int(job.status.start_time.timestamp()), now)
    if job.spec.active_deadline_seconds != timing.driver_active_s:
        raise ValueError("Unexpected driver deadline")
    return timing


def execute(
    client,
    run,
    tasks,
    request,
    report,
    *,
    live=False,
    check_budget=None,
    prepare_request=None,
    weekly=False,
):
    """Keep the single submitter and recovery on the same observation path."""
    jobs = JobsClient.from_client(client)

    def submit(timeout):
        return submit_once(client, WORKSPACE, request, timeout=timeout)

    fields = {
        "deployment": os.environ["DRIVER_NAMESPACE"],
        "run_id": run.run_id,
        "workspace": WORKSPACE,
        "verdict": "failed",
        "submission": "unknown" if request is None else "not_submitted",
    }
    failed = False
    try:
        if request is not None:
            if prepare_request is not None:
                prepare_request(request)
            FilesClient.from_client(client).with_options(
                timeout=run.remaining(), retry=RetryPolicy(max_retries=0)
            ).create_fileset(
                workspace=WORKSPACE,
                body=CreateFilesetRequest(name=request.output_location, purpose=FilesetPurpose.GENERIC),
            ).data()
        parent = run.resolve(submit if request is not None else None)
        fields.update(job_id=run.job_id, attempt_id=run.attempt_id, submission="observed")
        atomic_report(report, fields)
        parent = run.wait(parent, check_budget=check_budget)
    except NotSubmitted:
        fields.update(cause="not_submitted")
        atomic_report(report, fields)
        return fields
    except (Exception, KeyboardInterrupt) as error:
        failed = not isinstance(error, TransitionError) or str(error) != "platform_transition_stuck"
        fields["cause"] = failure_code(error)
        if request is not None:
            run.until = run.times.driver_deadline_at
        if run.job_id:
            # Both steps are terminal in the stuck-parent case. There is nothing to cancel.
            if failed:
                parent = run.cancel(jobs)
        else:
            if run.submitted or request is None:
                fields["submission"] = "unknown"
                run.sleep(max(0, run.times.release_not_before - run.clock()))
            atomic_report(report, fields)
            return fields
    if request is not None:
        run.until = run.times.driver_deadline_at
    try:
        result, teardown = reconcile(
            client, run, parent, tasks, report.parent / run.run_id, live=live, weekly=weekly, failed=failed
        )
    except Exception as error:
        # Staging may have failed before the evaluation Pod or its writer existed.
        # Invalid evidence never becomes partial, even with many valid siblings.
        result = dict(
            verdict="failed", cause=failure_code(error), expected=len(tasks), missing=len(tasks), conclusive=0, solved=0
        )
        teardown = None
    try:
        closed = check_cleanup(teardown, len(tasks), live=live, complete=result["conclusive"] == len(tasks))
    except ValueError:
        result.update(verdict="failed", cause="episode_count_mismatch")
        closed = True  # Both closure confirmations were present.
    if not closed:
        run.sleep(max(0, run.times.release_not_before - run.clock()))
    run.remaining()
    fields.update(job_id=run.job_id, attempt_id=run.attempt_id)
    if teardown:
        for key in ("host_closed", "episodes_closed", "episode_counts"):
            fields[key] = teardown.get(key)
    fields.update(result, cleanup="worker" if closed else "ttl", submission="observed")
    atomic_report(report, fields)
    return fields


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--slot-at", type=int)
    parser.add_argument("--expires-at", type=int)
    args = parser.parse_args()
    if not args.report_only and (args.slot_at is None or args.expires_at is None):
        parser.error("manual runs require an approved slot and expiry")
    return report_action(lambda: run_job(args))


def failure_code(error):
    if isinstance(error, (TransitionError, SubmissionUnknown)) and str(error) in {
        "successor_missing",
        "platform_transition_stuck",
        "submission_unknown",
    }:
        return str(error)
    if isinstance(error, NemoHTTPError):
        return "helix_request_failed"
    if isinstance(error, ValueError):
        return "invalid_evidence"
    if isinstance(error, TimeoutError):
        return "deadline_exceeded"
    if isinstance(error, OSError):
        return "storage_failed"
    if isinstance(error, KeyboardInterrupt):
        return "interrupted"
    return "driver_failed"


def report_action(action):
    """Only the driver owns process diagnostics. SDK errors can contain private HTTP bodies."""
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with open(os.devnull, "w") as sink, redirect_stderr(sink), redirect_stdout(sink):
            result = action()
    except (Exception, KeyboardInterrupt) as error:
        result = dict(verdict="failed", cause=failure_code(error))
    finally:
        logging.disable(previous)
    allowed = {
        "workspace",
        "deployment",
        "run_id",
        "job_id",
        "attempt_id",
        "verdict",
        "cause",
        "cleanup",
        "expected",
        "conclusive",
        "solved",
        "unsolved",
        "missing",
        "solved_over_conclusive",
        "solved_over_expected",
    }
    print(json.dumps({k: v for k, v in result.items() if k in allowed}, allow_nan=False))
    return int(result["verdict"] == "failed")


def original_identity(report, expected):
    """Retain the proven original parent and attempt even after the controller records a rerun."""
    if not report.exists():
        return {}
    saved = json.loads(report.read_bytes())
    if any(saved.get(k) != expected[k] for k in ("workspace", "deployment", "run_id")):
        raise ValueError("Report identity changed")
    if "job_id" not in saved and "attempt_id" not in saved:
        return {}
    keys = ("job_id", "attempt_id")
    if not all(isinstance(saved.get(k), str) and saved[k] for k in keys):
        raise ValueError("Incomplete original identity")
    return {k: saved[k] for k in keys}


def run_job(args):
    env = os.environ
    clock = anchored_clock()
    if env["NHX_WORKSPACE"] != WORKSPACE:
        raise ValueError("Expected deepswe-e2e")
    config.load_incluster_config()
    batch = kube.BatchV1Api()
    claims = Claims(kube.CoreV1Api(), env["DRIVER_NAMESPACE"], clock)
    raw = Path(env["DEEPSWE_APPROVAL"]).read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    if sha != env["DEEPSWE_APPROVAL_SHA256"]:
        raise ValueError("Unapproved input")
    approval = json.loads(raw)
    tasks, mapping = discover(approval["rows"], tuple(x["task_id"] for x in approval["mapping"]))
    if mapping != approval["mapping"]:
        raise ValueError("Unexpected task mapping")
    request = None
    if args.report_only:
        lease, timing = claims.recover(args.run_id, batch)
        report = Path(lease.data["report"])
    else:
        timing = owner_timing(env, batch, args.slot_at, int(clock()))
        report = Path(env["DEEPSWE_REPORTS"]) / f"{args.run_id}.json"
        lease = claims.acquire(
            run_id=args.run_id,
            owner=env["DRIVER_JOB_NAME"],
            owner_uid=env["DRIVER_JOB_UID"],
            expiry=args.expires_at,
            timing=timing,
            live=False,
            report=str(report),
        )
        request = golden_request(
            WORKSPACE,
            env["DEEPSWE_PROFILE"],
            args.run_id,
            "deepswe-env-" + sha[:16],
            "deepswe-tasks-" + sha[:16],
            approval["digest"],
            approval["concurrency"],
            start_not_after=timing.start_not_after,
            output_location="output-" + args.run_id,
        )

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with NemoClient(base_url=env["NHX_BASE_URL"], auth=env["NHX_ACCESS_TOKEN"], workspace=WORKSPACE) as client:

        def prepare_request(submission):
            refs = approved_refs(client, "deepswe-tasks-" + sha[:16], tasks)
            submission.spec["tasks"] = [r.root for r in refs]

        identity = dict(workspace=WORKSPACE, deployment=env["DRIVER_NAMESPACE"], run_id=args.run_id)
        run = Run.from_client(
            client,
            args.run_id,
            timing,
            clock=clock,
            observe_until=timing.report_by if args.report_only else None,
            **(original_identity(report, identity) if args.report_only else {}),
        )
        result = execute(client, run, tasks, request, report, live=args.report_only, prepare_request=prepare_request)
        claims.finish(lease)
        return result


if __name__ == "__main__":
    raise SystemExit(main())
