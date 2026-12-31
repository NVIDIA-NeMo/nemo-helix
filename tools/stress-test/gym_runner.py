# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Gym agent-evaluate step lifecycle: bounded submit, phase telemetry, verify-before-delete, cleanup."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from cluster import Cluster, ClusterWriteError, GymCluster, JobView
from config import Step, Sweep
from gym_results import GymJobVerification, verify_agent_eval_archive
from gym_workload import build_gym_spec
from job_profile import ProfileFacts
from names import job_name, matches_step, step_prefix
from pydantic import JsonValue
from records import (
    attempt_workspaces,
    execution_inputs,
    gym_summary_path,
    gym_timeseries_path,
    gym_trials_path,
    marker_matches,
    marker_path,
    measured_step,
    measurement_matches,
    read_json,
    record_path,
    step_dir,
    write_json,
)
from redact import redact
from submit_pool import SubmitOutcome, cancel_jobs_pool, delete_jobs_pool, submit_jobs_pool

TERMINAL = frozenset({"completed", "error", "cancelled"})
_QUEUED_STATUSES = frozenset({"creation_pending", "created", "queued"})
_DEFAULT_CONCURRENCY = 16
_ABORT_ERROR_RATE = 0.05
_ABORT_MIN_JOBS = 20
_ABORT_DRAIN_SECONDS = 60.0
_MISSING_RESULT_REASON = "missing agent-eval-results"
log = logging.getLogger("stress")


def execute_gym_step(
    sweep: Sweep,
    run_dir: Path,
    step: Step,
    owners: Mapping[str, GymCluster],
    *,
    force: bool,
    profile_name: str,
    ttl_before: int,
    ttl_active: int,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float,
    clock_id: str,
    image: str | None = None,
    profile: ProfileFacts | None = None,
    reconcile_owners: Mapping[str, GymCluster] | None = None,
    commit_marker_fn: Callable[[Path, Step, Sequence[Cluster], int], bool],
    wipe_fn: Callable[[Path, str, Sequence[Cluster]], None],
) -> bool:
    """Run one Gym agent-evaluate step end to end, verifying results before deletion."""
    spaces = list(owners)
    assignments = _assignments(sweep, step, spaces)
    reconcile: dict[str, GymCluster] = dict(reconcile_owners or owners)
    previous_spaces = attempt_workspaces(run_dir, sweep.run_key, step)
    for name in previous_spaces:
        if name not in reconcile:
            raise ClusterWriteError(f"cannot recover step {step.id}: previous workspace {name} is unavailable")

    prefix = step_prefix(sweep.run_key, step.id)
    existing = _gym_step_jobs(reconcile, prefix, clock)
    budget = float(ttl_before + ttl_active)
    workspace_count = len(spaces)
    inputs = execution_inputs(sweep, step, image, "", profile)
    directory = step_dir(run_dir, step.id)
    measurement_file = directory / "measurement.json"
    pending = directory / "pending-complete.json"
    stored = read_json(measurement_file) if measurement_file.is_file() else {}
    same_measurement = (not previous_spaces or set(previous_spaces) == set(spaces)) and (
        measurement_matches(stored, step, workspaces=workspace_count, inputs=inputs) if stored else not inputs
    )

    if (
        not force
        and not existing
        and same_measurement
        and pending.is_file()
        and measurement_matches(read_json(pending), step, workspaces=workspace_count, inputs=inputs)
    ):
        return commit_marker_fn(run_dir, step, list(owners.values()), workspace_count)

    if existing:
        log.info("%s: finalizing %d gym job(s) left from an earlier run", step.id, len(existing))
        prior_step = measured_step(run_dir, step)
        # Prior-run leftovers are drained and then discarded, so their error rate does not fail this step.
        if not _finalize_gym(
            run_dir,
            prior_step,
            prefix,
            list(existing),
            clock,
            sleep,
            prior_step.poll_seconds or poll_seconds,
            budget,
            owners=reconcile,
            clock_id=clock_id,
            abort_fails_step=False,
        ):
            return False
        if _gym_step_jobs(reconcile, prefix, clock):
            return False
    elif not force and marker_matches(run_dir, step, workspaces=workspace_count, inputs=inputs):
        log.debug("%s: already complete; use --step %s to rerun", step.id, step.id)
        return True

    if (
        not force
        and same_measurement
        and not _marker_differs(run_dir, step, workspace_count)
        and _all_gym_finalized(run_dir, sweep, step, workspace_count)
        and _all_gym_passed(run_dir, sweep, step, workspace_count)
    ):
        expected = _expected_names(sweep, step, workspace_count)
        unmarked = [name for name in expected if _record(run_dir, step.id, name).get("finalized") is not True]
        if unmarked:
            live = _gym_step_jobs(reconcile, prefix, clock)
            still_listed = [name for name in unmarked if name in live]
            if still_listed:
                if not _wait_disappeared(
                    run_dir,
                    step,
                    prefix,
                    still_listed,
                    owners=reconcile,
                    clock=clock,
                    sleep=sleep,
                    poll_seconds=step.poll_seconds or poll_seconds,
                    budget=budget,
                ):
                    return False
            absent = [name for name in unmarked if name not in still_listed]
            gone_at = clock()
            for name in absent:
                payload = _record(run_dir, step.id, name)
                payload.setdefault("disappeared_at", gone_at)
                payload["finalized"] = True
                _save(run_dir, step.id, name, payload)
        return commit_marker_fn(run_dir, step, list(owners.values()), workspace_count)

    wipe_fn(run_dir, step.id, list(reconcile.values()))
    measurement: dict[str, object] = {
        **step.measurement(),
        **inputs,
        "workspaces": workspace_count,
        "workspace_names": spaces,
    }
    if step.kind in sweep.pods:
        measurement.update(sweep.pods[step.kind].measurement())
    write_json(measurement_file, measurement)

    specs: dict[str, dict[str, object]] = {}
    for space, owner in owners.items():
        model_workspace, model_name = owner.prepare_gym_model(step, mock_prefix=sweep.mock_prefix)
        specs[space] = build_gym_spec(
            step,
            model_workspace=model_workspace,
            model_name=model_name,
        )

    submit_concurrency = step.submit_concurrency or _DEFAULT_CONCURRENCY
    cleanup_concurrency = step.cleanup_concurrency or _DEFAULT_CONCURRENCY
    step_poll = step.poll_seconds or poll_seconds
    custom_fields: dict[str, JsonValue] = {
        "stress_run_key": sweep.run_key,
        "stress_step": step.id,
        "stress_environment": step.environment or "",
        "stress_model_mode": step.model_mode or "",
    }
    across = f" across {len(owners)} workspaces" if len(owners) > 1 else ""
    log.info(
        "submitting %d gym job(s) for %s on cpu/%s (submit_concurrency=%d)%s",
        len(assignments),
        step.id,
        profile_name,
        submit_concurrency,
        across,
    )

    step_started = clock()
    submitted_names: list[str] = []

    def _before_submit(name: str, space: str, started_at: float, created_wall: str) -> None:
        submitted_names.append(name)
        write_json(
            record_path(run_dir, step.id, name),
            {
                "job_name": name,
                "step_id": step.id,
                "workspace": space,
                "submit": "submitting",
                "status_history": [],
                "terminal": False,
                "finalized": False,
                "passed": False,
                "result_registered": False,
                "download_succeeded": False,
                "fileset_copy_succeeded": False,
                "submit_started_at": started_at,
                "created_wall": created_wall,
                "clock_id": clock_id,
            },
        )

    def _on_outcome(outcome: SubmitOutcome) -> None:
        payload = _record(run_dir, step.id, outcome.name)
        payload["workspace"] = outcome.workspace
        payload["submit"] = outcome.status
        payload["submitted_at"] = outcome.submitted_at
        payload["submit_started_at"] = outcome.submit_started_at
        payload["submit_latency_s"] = max(0.0, outcome.submitted_at - outcome.submit_started_at)
        payload["created_wall"] = outcome.created_wall
        payload["clock_id"] = clock_id
        if outcome.error is not None:
            payload["submit_error"] = outcome.error
        else:
            payload.pop("submit_error", None)
        _save(run_dir, step.id, outcome.name, payload)
        if outcome.status == "accepted":
            if len(owners) == 1:
                log.info("started %s", outcome.name)
            else:
                log.info("started %s in %s", outcome.name, outcome.workspace)
        else:
            log.error("error %s: %s (%s)", outcome.name, outcome.status, outcome.error or "refused")

    def _on_submit_poll() -> bool:
        _, error_count = _sample_gym_status(
            run_dir,
            step.id,
            prefix,
            list(submitted_names),
            owners,
            clock,
            clock_id=clock_id,
            step_started=step_started,
            phase="submit",
        )
        submitted = len(submitted_names)
        if submitted < _ABORT_MIN_JOBS or error_count / submitted <= _ABORT_ERROR_RATE:
            return False
        log.error(
            "error %s: aborting submission, %d of %d submitted job(s) are in error",
            step.id,
            error_count,
            submitted,
        )
        return True

    def _reconcile_ambiguous(ambiguous: Sequence[tuple[str, str]]) -> set[str]:
        target_spaces = {space for _name, space in ambiguous}
        subset_owners = {space: owners[space] for space in target_spaces if space in owners}
        return set(_gym_step_jobs(subset_owners, prefix, clock))

    submit_result = submit_jobs_pool(
        assignments,
        lambda name, space: owners[space].create_gym_job(name, specs[space], profile_name, custom_fields),
        concurrency=submit_concurrency,
        clock=clock,
        on_before_submit=_before_submit,
        on_outcome=_on_outcome,
        reconcile_fn=_reconcile_ambiguous,
        on_poll=_on_submit_poll,
        poll_interval_s=step_poll,
    )
    if not submit_result.all_accepted:
        if submit_result.accepted:
            _log_cancel_errors(
                cancel_jobs_pool(
                    submit_result.accepted,
                    lambda name, space: owners[space].cancel_gym_job(name),
                    concurrency=cleanup_concurrency,
                )
            )
            _finalize_gym(
                run_dir,
                step,
                prefix,
                [name for name, _space in submit_result.accepted],
                clock,
                sleep,
                step_poll,
                budget,
                owners=owners,
                clock_id=clock_id,
                step_started=step_started,
            )
        return False

    expected = [name for name, _space in assignments]
    log.info("waiting for %d gym job(s) in %s", len(expected), step.id)
    if not _finalize_gym(
        run_dir,
        step,
        prefix,
        expected,
        clock,
        sleep,
        step_poll,
        budget,
        owners=owners,
        clock_id=clock_id,
        step_started=step_started,
    ):
        return False
    if _gym_step_jobs(owners, prefix, clock) or not _all_gym_finalized(run_dir, sweep, step, workspace_count):
        return False
    if not _all_gym_passed(run_dir, sweep, step, workspace_count):
        log.error("error %s: not all gym jobs passed verification; stopping before marker", step.id)
        return False
    return commit_marker_fn(run_dir, step, list(owners.values()), workspace_count)


def clean_gym_jobs(
    cluster: GymCluster,
    prefix: str,
    *,
    concurrency: int = _DEFAULT_CONCURRENCY,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    budget: float,
    poll_seconds: float = 2.0,
) -> bool:
    """Cancel and delete all Gym agent-evaluate jobs under ``prefix`` in bounded parallel batches."""
    started = clock()
    while True:
        live = [job for job in cluster.gym_jobs(prefix) if job.name.startswith(prefix)]
        if not live:
            return True
        non_terminal = [(job.name, "") for job in live if job.status not in TERMINAL]
        if non_terminal:
            _log_cancel_errors(
                cancel_jobs_pool(non_terminal, lambda name, _s: cluster.cancel_gym_job(name), concurrency=concurrency)
            )
        live = [job for job in cluster.gym_jobs(prefix) if job.name.startswith(prefix)]
        terminal = [job for job in live if job.status in TERMINAL]
        if terminal:
            result = delete_jobs_pool(
                [(job.name, "") for job in terminal],
                lambda name, _s: cluster.delete_gym_job(name),
                concurrency=concurrency,
                clock=clock,
            )
            if result.errors:
                for name, err in sorted(result.errors.items()):
                    log.error("error deleting gym job %s: %s", name, err)
                return False
            remaining = [job for job in cluster.gym_jobs(prefix) if job.name.startswith(prefix)]
            if not remaining:
                return True
        if clock() - started >= budget:
            return False
        sleep(poll_seconds)


def _finalize_gym(
    run_dir: Path,
    step: Step,
    prefix: str,
    names: list[str],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float,
    budget: float,
    *,
    owners: Mapping[str, GymCluster],
    clock_id: str,
    step_started: float | None = None,
    abort_fails_step: bool = True,
) -> bool:
    origin = clock() if step_started is None else step_started
    waited_ok, abort_reason = _wait_gym(
        run_dir,
        step,
        prefix,
        names,
        clock,
        sleep,
        poll_seconds,
        budget,
        owners,
        clock_id=clock_id,
        step_started=origin,
    )
    if not waited_ok and abort_reason is None:
        return False
    abort_ok = abort_reason is None or not abort_fails_step
    live = _gym_step_jobs(owners, prefix, clock)
    expected_trials = (step.tasks_per_job or 2) * (step.num_repeats or 1)
    require_perfect_reward = step.model_mode == "igw_mock"
    collected: list[tuple[str, str, JobView, dict[str, object]]] = []

    for name in names:
        payload = _record(run_dir, step.id, name)
        listed = live.get(name)
        if listed is None:
            if payload.get("terminal") is True and payload.get("finalized") is not True:
                payload["finalized"] = True
                _save(run_dir, step.id, name, payload)
            continue
        workspace, job, _ = listed
        payload["workspace"] = workspace
        if payload.get("submit") == "submitting":
            payload["submit"] = "accepted"
        is_terminal = job.status in TERMINAL
        payload["terminal"] = is_terminal
        if is_terminal:
            payload["finished_at"] = _terminal_seen_at(payload, clock())
            _stamp_phase_durations(payload)
        collected.append((name, workspace, job, payload))

    cleanup_concurrency = step.cleanup_concurrency or _DEFAULT_CONCURRENCY
    collection_errors: dict[str, Exception] = {}
    with ThreadPoolExecutor(max_workers=cleanup_concurrency) as pool:
        future_map = {
            pool.submit(
                _collect_gym_result,
                run_dir,
                step,
                owners[workspace],
                name,
                job,
                payload,
                expected_trials=expected_trials,
                require_perfect_reward=require_perfect_reward,
            ): name
            for name, workspace, job, payload in collected
        }
        for future, name in future_map.items():
            try:
                future.result()
            except Exception as exc:
                collection_errors[name] = exc
                log.error("error collecting gym result for %s: %s", name, redact(str(exc)))

    delete_targets: list[tuple[str, str]] = []
    for name, workspace, job, payload in collected:
        if name in collection_errors:
            continue
        if job.status in TERMINAL:
            payload["deletion_requested"] = True
            delete_targets.append((name, workspace))
        _save(run_dir, step.id, name, payload)

    if not delete_targets:
        return abort_ok and not collection_errors

    delete_result = delete_jobs_pool(
        delete_targets,
        lambda name, space: owners[space].delete_gym_job(name),
        concurrency=cleanup_concurrency,
        clock=clock,
    )
    for name, deleted_at in delete_result.deleted_at.items():
        payload = _record(run_dir, step.id, name)
        payload["deleted_at"] = deleted_at
        payload["delete_clock_id"] = clock_id
        _save(run_dir, step.id, name, payload)
    if delete_result.errors:
        for name, err in sorted(delete_result.errors.items()):
            log.error("error deleting gym job %s: %s", name, err)
        return False

    disappeared = _wait_disappeared(
        run_dir,
        step,
        prefix,
        [name for name, _space in delete_targets],
        owners=owners,
        clock=clock,
        sleep=sleep,
        poll_seconds=poll_seconds,
        budget=budget,
    )
    return disappeared and abort_ok and not collection_errors


def _collect_gym_result(
    run_dir: Path,
    step: Step,
    owner: GymCluster,
    name: str,
    job: JobView,
    payload: dict[str, object],
    *,
    expected_trials: int,
    require_perfect_reward: bool,
) -> None:
    body = owner.read_gym_result(name) if job.status in TERMINAL else None
    payload["result_registered"] = body is not None
    payload["download_succeeded"] = body is not None
    if body is None:
        _record_missing_result(payload, owner, name, job.status)
        return
    verification = verify_agent_eval_archive(
        body,
        expected_trials=expected_trials,
        require_perfect_reward=require_perfect_reward,
    )
    _record_verification(run_dir, step, owner, name, job, payload, verification, expected_trials)


def _record_missing_result(payload: dict[str, object], owner: GymCluster, name: str, status: str) -> None:
    payload["fileset_copy_succeeded"] = False
    payload["passed"] = False
    payload["trial_count"] = 0
    payload["completed_trials"] = 0
    payload["error_trials"] = 0
    payload["mean_reward"] = None
    payload["verification_error"] = _MISSING_RESULT_REASON
    _explain(payload, owner.diagnose_gym_job(name), status, _MISSING_RESULT_REASON)


def _record_verification(
    run_dir: Path,
    step: Step,
    owner: GymCluster,
    name: str,
    job: JobView,
    payload: dict[str, object],
    verification: GymJobVerification,
    expected_trials: int,
) -> None:
    payload["trial_count"] = verification.trial_count
    payload["completed_trials"] = verification.completed_trials
    payload["error_trials"] = verification.error_trials
    payload["mean_reward"] = verification.mean_reward
    payload["verification_error"] = verification.reason
    payload["fileset_copy_succeeded"] = False
    if verification.trials_bytes is not None:
        trials_out = gym_trials_path(run_dir, step.id, name)
        trials_out.parent.mkdir(parents=True, exist_ok=True)
        trials_out.write_bytes(verification.trials_bytes)
        try:
            owner.write_file(f"steps/{step.id}/{name}.trials.jsonl", verification.trials_bytes)
            payload["fileset_copy_succeeded"] = True
        except ClusterWriteError:
            payload["fileset_copy_succeeded"] = False
    if verification.summary_bytes is not None:
        summary_out = gym_summary_path(run_dir, step.id, name)
        summary_out.parent.mkdir(parents=True, exist_ok=True)
        summary_out.write_bytes(verification.summary_bytes)
    passed = job.status == "completed" and verification.passed
    payload["passed"] = passed
    if passed:
        reward_text = f"{verification.mean_reward:.3f}" if verification.mean_reward is not None else "n/a"
        log.info(
            "stopped %s (trials=%d/%d, mean_reward=%s)",
            name,
            verification.completed_trials,
            expected_trials,
            reward_text,
        )
    else:
        _explain(payload, owner.diagnose_gym_job(name), job.status, verification.reason)


def _sample_gym_status(
    run_dir: Path,
    step_id: str,
    prefix: str,
    names: Sequence[str],
    owners: Mapping[str, GymCluster],
    clock: Callable[[], float],
    *,
    clock_id: str,
    step_started: float,
    phase: str,
) -> tuple[dict[str, tuple[str, JobView, float]], int]:
    scan_started = clock()
    live = _gym_step_jobs(owners, prefix, clock)
    scan_duration_s = max(0.0, clock() - scan_started)
    now = clock()
    counts: dict[str, int] = {
        "queued": 0,
        "pending": 0,
        "active": 0,
        "completed": 0,
        "error": 0,
        "cancelled": 0,
        "other": 0,
        "unlisted": 0,
    }
    for name in names:
        payload = _record(run_dir, step_id, name)
        listed = live.get(name)
        if listed is None:
            history = _history(payload)
            last_known = history[-1] if history else ""
            if last_known in TERMINAL:
                counts[last_known] += 1
            else:
                counts["unlisted"] += 1
            continue
        workspace, job, observed_at = listed
        previous = payload.copy()
        payload["workspace"] = workspace
        if job.status in {"deletion_pending", "deleting"}:
            payload["deletion_status"] = job.status
        else:
            _note(payload, job.status)
        if job.status in _QUEUED_STATUSES and "queued_at" not in payload:
            payload["queued_at"] = observed_at
        if job.status == "pending":
            payload.setdefault("queued_at", observed_at)
            if "pending_at" not in payload:
                payload["pending_at"] = observed_at
        if job.status == "active" and "active_at" not in payload:
            payload["active_at"] = observed_at
        if job.status in TERMINAL:
            _observe_terminal(payload, observed_at, clock_id=clock_id)
        if payload != previous:
            _save(run_dir, step_id, name, payload)
        if job.status in _QUEUED_STATUSES:
            counts["queued"] += 1
        elif job.status in {"pending", "active", "completed", "error", "cancelled"}:
            counts[job.status] += 1
        else:
            counts["other"] += 1

    ts_path = gym_timeseries_path(run_dir, step_id)
    ts_path.parent.mkdir(parents=True, exist_ok=True)
    sample = {
        "elapsed_s": round(max(0.0, now - step_started), 3),
        "wall_utc": datetime.now(UTC).isoformat(),
        "phase": phase,
        "scan_duration_s": round(scan_duration_s, 4),
        "tracked": len(names),
        "counts": counts,
    }
    with ts_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(sample, sort_keys=True) + "\n")
    return live, counts["error"]


def _wait_gym(
    run_dir: Path,
    step: Step,
    prefix: str,
    names: list[str],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float,
    budget: float,
    owners: Mapping[str, GymCluster],
    *,
    clock_id: str,
    step_started: float,
) -> tuple[bool, str | None]:
    started = clock()
    abort_reason: str | None = None
    abort_deadline: float | None = None
    while True:
        live, error_count = _sample_gym_status(
            run_dir,
            step.id,
            prefix,
            names,
            owners,
            clock,
            clock_id=clock_id,
            step_started=step_started,
            phase="abort_drain" if abort_reason is not None else "wait",
        )
        pending = False
        now = clock()
        active_to_cancel: list[tuple[str, str]] = []
        timed_out_name: str | None = None
        timed_out_status: str | None = None

        # Scan every job, not just up to the first timed-out one, so every still-running job gets cancelled.
        for name in names:
            payload = _record(run_dir, step.id, name)
            submitted_at = _submitted_at(payload, started, clock_id=clock_id)
            listed = live.get(name)
            if listed is None:
                seen_terminal = any(status in TERMINAL for status in _history(payload))
                if not seen_terminal:
                    pending = True
                    if timed_out_name is None and now >= submitted_at + budget:
                        timed_out_name = name
                        timed_out_status = "unlisted"
                continue
            workspace, job, _observed_at = listed
            if job.status not in TERMINAL:
                pending = True
                active_to_cancel.append((name, workspace))
                if timed_out_name is None and now >= submitted_at + budget:
                    timed_out_name = name
                    timed_out_status = job.status

        if timed_out_name is not None:
            if active_to_cancel:
                _log_cancel_errors(
                    cancel_jobs_pool(
                        active_to_cancel,
                        lambda jname, space: owners[space].cancel_gym_job(jname),
                        concurrency=step.cleanup_concurrency or _DEFAULT_CONCURRENCY,
                    )
                )
            log.error("error %s: still %s after %.0fs", timed_out_name, timed_out_status, budget)
            return False, abort_reason

        if abort_reason is None and len(names) >= _ABORT_MIN_JOBS and error_count / len(names) > _ABORT_ERROR_RATE:
            rate_pct = 100.0 * error_count / len(names)
            abort_reason = f"job error rate {rate_pct:.1f}% ({error_count}/{len(names)}) exceeds 5.0%"
            log.error("error %s: aborting step — %s", step.id, abort_reason)
            if active_to_cancel:
                _log_cancel_errors(
                    cancel_jobs_pool(
                        active_to_cancel,
                        lambda jname, space: owners[space].cancel_gym_job(jname),
                        concurrency=step.cleanup_concurrency or _DEFAULT_CONCURRENCY,
                    )
                )
            abort_deadline = now + min(_ABORT_DRAIN_SECONDS, budget)
            if not pending:
                return False, abort_reason
            remaining = abort_deadline - clock()
            if remaining <= 0:
                return False, abort_reason
            sleep(min(poll_seconds, remaining))
            continue

        if abort_deadline is not None and (not pending or now >= abort_deadline):
            return not pending, abort_reason

        if not pending:
            return True, None
        if abort_deadline is not None:
            remaining = abort_deadline - clock()
            if remaining <= 0:
                return False, abort_reason
            sleep(min(poll_seconds, remaining))
        else:
            sleep(poll_seconds)


def _log_cancel_errors(errors: Mapping[str, str]) -> None:
    for name, err in sorted(errors.items()):
        log.error("error cancelling gym job %s: %s", name, err)


def _wait_disappeared(
    run_dir: Path,
    step: Step,
    prefix: str,
    deleted_names: list[str],
    *,
    owners: Mapping[str, GymCluster],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float,
    budget: float,
) -> bool:
    remaining = set(deleted_names)
    deadline = clock() + budget
    while remaining:
        live = _gym_step_jobs(owners, prefix, clock)
        gone_at = clock()
        absent = [name for name in remaining if name not in live]
        for name in absent:
            payload = _record(run_dir, step.id, name)
            payload["disappeared_at"] = gone_at
            payload["finalized"] = True
            _save(run_dir, step.id, name, payload)
            remaining.remove(name)
        if not remaining:
            return True
        if clock() >= deadline:
            log.error(
                "error %s: %d deleted gym job(s) still listed after %.0fs",
                step.id,
                len(remaining),
                budget,
            )
            return False
        sleep(poll_seconds)
    return True


def _assignments(sweep: Sweep, step: Step, spaces: list[str]) -> list[tuple[str, str]]:
    total = step.count * len(spaces)
    return [
        (job_name(sweep.run_key, step.id, index, total), spaces[(index - 1) % len(spaces)])
        for index in range(1, total + 1)
    ]


def _expected_names(sweep: Sweep, step: Step, workspaces: int) -> list[str]:
    total = step.count * workspaces
    return [job_name(sweep.run_key, step.id, index, total) for index in range(1, total + 1)]


def _gym_step_jobs(
    owners: Mapping[str, GymCluster],
    prefix: str,
    clock: Callable[[], float],
) -> dict[str, tuple[str, JobView, float]]:
    found: dict[str, tuple[str, JobView, float]] = {}
    for workspace, cluster in owners.items():
        jobs = [job for job in cluster.gym_jobs(prefix) if job.name.startswith(prefix)]
        observed_at = clock()
        for job in jobs:
            if matches_step(job.name, prefix):
                if job.name in found:
                    if found[job.name][0] == workspace:
                        # Offset pages can repeat a job when new jobs shift the listing mid-scan.
                        continue
                    raise ClusterWriteError(f"job {job.name} appears in multiple workspaces")
                found[job.name] = (workspace, job, observed_at)
    return found


def _marker_differs(run_dir: Path, step: Step, workspaces: int) -> bool:
    path = marker_path(run_dir, step.id)
    return path.is_file() and not measurement_matches(read_json(path), step, workspaces=workspaces)


def _all_gym_finalized(run_dir: Path, sweep: Sweep, step: Step, workspaces: int) -> bool:
    for name in _expected_names(sweep, step, workspaces):
        path = record_path(run_dir, step.id, name)
        if not path.is_file():
            return False
        record = read_json(path)
        if record.get("job_name") != name or record.get("submit") != "accepted":
            return False
        # Deletion only happens after verification is saved, so a job with deletion requested or recorded
        # is done once confirmed absent; re-running must not replay the workload.
        if (
            record.get("finalized") is not True
            and record.get("deleted_at") is None
            and record.get("deletion_requested") is not True
        ):
            return False
    return True


def _all_gym_passed(run_dir: Path, sweep: Sweep, step: Step, workspaces: int) -> bool:
    for name in _expected_names(sweep, step, workspaces):
        path = record_path(run_dir, step.id, name)
        if not path.is_file():
            return False
        record = read_json(path)
        if record.get("passed") is not True:
            return False
    return True


def _record(run_dir: Path, step_id: str, name: str) -> dict[str, object]:
    path = record_path(run_dir, step_id, name)
    if path.is_file():
        return read_json(path)
    payload: dict[str, object] = {
        "job_name": name,
        "submit": "accepted",
        "status_history": [],
        "terminal": False,
        "finalized": False,
        "passed": False,
        "result_registered": False,
        "download_succeeded": False,
        "fileset_copy_succeeded": False,
    }
    write_json(path, payload)
    return payload


def _save(run_dir: Path, step_id: str, name: str, payload: dict[str, object]) -> None:
    write_json(record_path(run_dir, step_id, name), payload)


def _submitted_at(payload: dict[str, object], fallback: float, *, clock_id: str) -> float:
    value = payload.get("submitted_at")
    if payload.get("clock_id") == clock_id and isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return fallback


def _terminal_seen_at(payload: dict[str, object], fallback: float) -> float:
    value = payload.get("terminal_seen_at")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return fallback


def _observe_terminal(payload: dict[str, object], observed_at: float, *, clock_id: str) -> None:
    if "terminal_seen_at" not in payload:
        payload["terminal_seen_at"] = observed_at
        payload["terminal_clock_id"] = clock_id


def _stamp_phase_durations(payload: dict[str, object]) -> None:
    sub_end = payload.get("submitted_at")
    active_at = payload.get("active_at")
    term_at = payload.get("terminal_seen_at")
    if (
        payload.get("clock_id") == payload.get("terminal_clock_id")
        and isinstance(sub_end, (int, float))
        and not isinstance(sub_end, bool)
        and isinstance(term_at, (int, float))
        and not isinstance(term_at, bool)
    ):
        payload["total_duration_s"] = max(0.0, float(term_at) - float(sub_end))
        if isinstance(active_at, (int, float)) and not isinstance(active_at, bool):
            payload["queue_wait_s"] = max(0.0, float(active_at) - float(sub_end))
            payload["active_duration_s"] = max(0.0, float(term_at) - float(active_at))


def _note(payload: dict[str, object], status: str) -> None:
    raw = payload.get("status_history")
    history = [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []
    if not history or history[-1] != status:
        history.append(status)
        log.debug("%s: %s", payload.get("job_name"), status)
    payload["status_history"] = history


def _history(payload: dict[str, object]) -> list[str]:
    raw = payload.get("status_history")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str)]


def _explain(payload: dict[str, object], found: dict[str, object], status: str, reason: str | None) -> None:
    raw_errors = found.get("errors")
    raw_tail = found.get("log_tail")
    errors = [str(item) for item in raw_errors] if isinstance(raw_errors, list) else []
    tail = [str(item).rstrip() for item in raw_tail] if isinstance(raw_tail, list) else []
    payload["platform_errors"] = errors
    payload["log_tail"] = tail
    message = "; ".join(errors) if errors else (reason or f"{status}, no agent-eval result")
    log.error("error %s: %s", payload.get("job_name"), message)
    for line in tail:
        log.debug("%s: %s", payload.get("job_name"), line)
