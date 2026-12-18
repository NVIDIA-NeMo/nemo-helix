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
from deepswe_gym import live as policy  # noqa:E402
from deepswe_gym import reporting
from deepswe_gym.claims import Claims, validate_owner, weekly_slot  # noqa:E402
from deepswe_gym.deepswe import DeadlineBudget, discover  # noqa:E402
from deepswe_gym.driver import (  # noqa:E402
    TERMINAL,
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


def owner_timing(env, batch, slot, now, *, scheduled=False, budget=DeadlineBudget()):
    if env.get("NHX_WORKSPACE") != WORKSPACE or not all(
        env.get(k) for k in ("DRIVER_NAMESPACE", "DRIVER_JOB_NAME", "DRIVER_JOB_UID")
    ):
        raise ValueError("Missing driver identity or dedicated workspace")
    name = env["DRIVER_JOB_NAME"]
    job = batch.read_namespaced_job(name, env["DRIVER_NAMESPACE"])
    validate_owner(job, name, env["DRIVER_JOB_UID"], recovery=False)
    if scheduled:
        run_id, slot = weekly_slot(job, env["DRIVER_NAMESPACE"], env["DEEPSWE_CRON_UID"])
    if not job.status.start_time or (job.metadata.owner_references and not scheduled):
        raise ValueError("Expected a started manual Job")
    timing = manual_timing(slot, int(job.status.start_time.timestamp()), now, budget=budget)
    if job.spec.active_deadline_seconds != timing.driver_active_s:
        raise ValueError("Unexpected driver deadline")
    return (run_id, timing) if scheduled else timing


def execute(
    client,
    run,
    tasks,
    request,
    report,
    *,
    live=False,
    check_budget=None,
    before_submit=None,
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
        if request is not None and live:
            if check_budget is None or before_submit is None or run.clock() + 120 > run.times.start_not_after:
                raise NotSubmitted("missing live preflight budget")
            check_budget(run.remaining())
            proof = before_submit()
            fields.update(preflight_tokens=proof["tokens"])
            atomic_report(report, fields)
            check_budget(run.remaining())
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
    if fields.get("cause") == "shared_budget_exhausted":
        result.update(cause="shared_budget_exhausted", verdict="failed")
    if teardown:
        for key in ("host_closed", "episodes_closed", "episode_counts"):
            fields[key] = teardown.get(key)
    fields.update(result, cleanup="worker" if closed else "ttl", submission="observed")
    atomic_report(report, fields)
    return fields


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use an approved live package and provider")
    parser.add_argument("--weekly", action="store_true")
    parser.add_argument("--run-id")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--slot-at", type=int)
    parser.add_argument("--expires-at", type=int)
    args = parser.parse_args()
    if args.weekly:
        if (
            not args.live
            or args.report_only
            or any(x is not None for x in (args.run_id, args.slot_at, args.expires_at))
        ):
            parser.error("weekly runs use only --live --weekly")
    elif not args.run_id:
        parser.error("manual and recovery Jobs require a run ID")
    elif not args.report_only and (args.slot_at is None or args.expires_at is None):
        parser.error("manual runs require an approved slot and expiry")
    # Capture only the driver's event stream before report_action suppresses SDK diagnostics.
    events = sys.stderr
    return report_action(lambda: run_job(args, events=events))


def failure_code(error):
    if isinstance(error, (TransitionError, SubmissionUnknown)) and str(error) in {
        "successor_missing",
        "platform_transition_stuck",
        "submission_unknown",
    }:
        return str(error)
    if isinstance(error, policy.Exhausted):
        return "shared_budget_exhausted"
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


def verified_teardown(run, final, expected):
    """Recheck the exact terminal attempt after publication. Score and usage verdicts are independent."""
    if (
        not run.job_id
        or not run.attempt_id
        or final.get("run_id") != run.run_id
        or final.get("job_id") != run.job_id
        or final.get("attempt_id") != run.attempt_id
        or final.get("submission") != "observed"
        or final.get("cleanup") != "worker"
        or final.get("cause") == "episode_count_mismatch"
        or final.get("checkpoint_count") != expected
        or not expected
    ):
        return False
    try:
        if not check_cleanup(final, expected, live=True):
            return False
        if any(final["launches"][role] != {"confirmed": expected, "unknown": 0} for role in ("agent", "verifier")):
            return False
        parent = run.read(run.job_id, run.remaining())
        if not parent or parent.status not in TERMINAL or parent.attempt_id != run.attempt_id:
            return False
        run._owned(parent)
        steps = run.steps(parent, run.remaining())
        run.remaining()
        return (
            len(steps) == 2
            and {s.name for s in steps} == {"stage-environment", "agent-evaluate"}
            and all(s.status in TERMINAL and s.job_id == run.job_id and s.attempt_id == run.attempt_id for s in steps)
        )
    except Exception:
        # The report is durable. A failed optional read must preserve the original guard deadline.
        return False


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


def budget_monitor(path, clock, events, run_id):
    def emit(state):
        event = dict(event="deepswe_budget", run_id=run_id, state=state)
        print(json.dumps(event), file=events, flush=True)

    return policy.Budget(path, clock=clock, on_change=emit)


def run_job(args, *, events):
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
    live = args.live or args.report_only
    if live != ("runtime/codex.tar.gz" in approval["files"]):
        raise ValueError("Wrong package variant")
    if live and not args.report_only and env["DEEPSWE_PROFILE"] != "deepswe-live":
        raise ValueError("Missing qualified live profile")
    weekly = args.weekly
    if args.report_only:
        lease, timing = claims.recover(args.run_id, batch)
        if lease.data.get("approval") != sha:
            raise ValueError("Use the original approval during recovery")
        weekly = lease.data.get("weekly") == "true"
        report = Path(lease.data["report"])
        if report != Path(env["DEEPSWE_REPORTS"]) / f"{args.run_id}.json":
            raise ValueError("Expected the original report mount")
    else:
        limits = DeadlineBudget(collection_window_s=int(env.get("DEEPSWE_WINDOW_S", "9000")))
        if weekly:
            if len(tasks) != 113:
                raise ValueError("Weekly requires the approved full suite")
            args.run_id, timing = owner_timing(env, batch, None, int(clock()), scheduled=True, budget=limits)
            args.expires_at = timing.slot_at + 3600
        else:
            timing = owner_timing(env, batch, args.slot_at, int(clock()), budget=limits)
        report = Path(env["DEEPSWE_REPORTS"]) / f"{args.run_id}.json"
        lease = claims.acquire(
            run_id=args.run_id,
            owner=env["DRIVER_JOB_NAME"],
            owner_uid=env["DRIVER_JOB_UID"],
            expiry=args.expires_at,
            timing=timing,
            live=live,
            report=str(report),
            approval=sha,
            weekly=weekly,
        )
        build = policy.live_request if live else golden_request
        route = (
            dict(
                endpoint=env["NHX_BASE_URL"].rstrip("/"),
                secret=env["DEEPSWE_GATEWAY_SECRET"],
                packaged_gateway_ca=policy.GATEWAY_CA in approval["files"],
            )
            if live
            else {}
        )
        request = build(
            WORKSPACE,
            env["DEEPSWE_PROFILE"],
            args.run_id,
            "deepswe-env-" + sha[:16],
            "deepswe-tasks-" + sha[:16],
            approval["digest"],
            approval["concurrency"],
            budget=limits,
            start_not_after=timing.start_not_after,
            output_location="output-" + args.run_id,
            **route,
        )

    ids = [task.id for task in tasks]
    directory = report.parent / args.run_id / "public"
    if args.report_only and (directory / "deepswe-evidence.json").is_file():
        final = json.loads((directory / "deepswe-evidence.json").read_bytes())
        if (
            final["run_id"] != args.run_id
            or final["approval_sha256"] != sha
            or final["workspace"] != WORKSPACE
            or final["deployment"] != env["DRIVER_NAMESPACE"]
            or not (directory / "deepswe-junit.xml").is_file()
        ):
            raise ValueError("Invalid original report")
        claims.finish(lease)
        return final
    metadata = dict(
        run_id=args.run_id,
        workspace=WORKSPACE,
        deployment=env["DRIVER_NAMESPACE"],
        profile=env["DEEPSWE_PROFILE"],
        builder=approval["builder"],
        gym=approval["gym"],
        data=approval["data"],
        approval_sha256=sha,
        environment_sha256=approval["digest"],
        concurrency=approval["concurrency"],
        slot_at=timing.slot_at,
        deadline_at=timing.deadline_at,
        release_not_before=timing.release_not_before,
    )
    if live:
        metadata.update(runtime_sha256=approval["files"]["runtime/codex.tar.gz"])
    if not args.report_only:
        atomic_report(report, metadata | dict(expected=len(ids), verdict="failed", missing=len(ids)))

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with NemoClient(base_url=env["NHX_BASE_URL"], auth=env["NHX_ACCESS_TOKEN"], workspace=WORKSPACE) as client:

        def prepare_request(submission):
            refs = approved_refs(client, "deepswe-tasks-" + sha[:16], tasks)
            submission.spec["tasks"] = [r.root for r in refs]

        run = Run.from_client(
            client,
            args.run_id,
            timing,
            clock=clock,
            observe_until=timing.report_by if args.report_only else None,
            **(original_identity(report, metadata) if args.report_only else {}),
        )
        budget = budget_monitor(Path(env.get("DEEPSWE_BALANCE", "/budget/balance.json")), clock, events, args.run_id)

        def prepare_live():
            proof = policy.preflight(client, request, env, budget, run.remaining())
            atomic_report(report.with_suffix(".preflight.json"), proof)
            return proof

        result = execute(
            client,
            run,
            tasks,
            request,
            report,
            live=live,
            check_budget=budget.check if live else None,
            prepare_request=prepare_request,
            before_submit=prepare_live,
            weekly=weekly,
        )
        if live:
            result["budget"] = budget.latest
            if args.report_only and report.with_suffix(".preflight.json").is_file():
                proof = json.loads(report.with_suffix(".preflight.json").read_bytes())
                if proof.get("stage") == "preflight" and type(proof.get("tokens")) is int:
                    result["preflight_tokens"] = proof["tokens"]
            if not result.get("preflight_tokens"):
                result.update(verdict="failed")
                result.setdefault("cause", "missing_preflight")
            atomic_report(report, result)
        if clock() > timing.report_by:
            result["late"] = True
        final = reporting.publish(directory, ids, metadata | result)
        claims.finish(lease, release=live and verified_teardown(run, final, len(ids)))
        return final


if __name__ == "__main__":
    raise SystemExit(main())
