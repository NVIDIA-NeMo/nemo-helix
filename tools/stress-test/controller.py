# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Submit one sweep step at a time and mark it finished only after cleanup."""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Callable, cast
from uuid import UUID, uuid4

from bundle import WORKER_PATH, barrier_exit_path, barrier_ready_path, barrier_release_path, job_environment
from cluster import Cluster, ClusterWriteError, GymCluster, JobView
from config import Step, Sweep, _step_line
from gym_runner import execute_gym_step
from job_profile import ProfileFacts
from names import job_name, matches_step, run_prefix, step_prefix, workspace_names
from records import (
    EXECUTION_FIELDS,
    attempt_workspaces,
    cohort_path,
    execution_inputs,
    marker_matches,
    marker_path,
    measured_step,
    measurement_matches,
    read_json,
    record_path,
    recorded_measurement,
    step_dir,
    write_json,
)

TERMINAL = frozenset({"completed", "error", "cancelled"})
DELETION_PENDING_STATUS = "deletion_pending"
POLL_SECONDS = 2.0
_CLOCK_ID = uuid4().hex
log = logging.getLogger("stress")


def selected_steps(
    sweep: Sweep,
    run_dir: Path,
    only: str | None,
    *,
    force: bool = False,
    image: str | None = None,
    worker_digest: str = "",
    profile: ProfileFacts | None = None,
) -> list[tuple[Step, bool]]:
    """Steps to execute. ``--step`` replaces that step; a bare run skips finished steps."""
    if only is not None:
        return [(sweep.step(only), True)]
    if force:
        return [(step, True) for step in sweep.steps]
    return [
        (step, False)
        for step in sweep.steps
        if not marker_matches(run_dir, step, inputs=execution_inputs(sweep, step, image, worker_digest, profile))
    ]


def execute_steps(
    sweep: Sweep,
    run_dir: Path,
    steps: list[tuple[Step, bool]],
    cluster: Cluster,
    *,
    profile_name: str,
    provider: str,
    fileset: str,
    ttl_before: int,
    ttl_active: int,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float = POLL_SECONDS,
    image: str | None = None,
    worker_digest: str = "",
    profile: ProfileFacts | None = None,
    clusters: list[Cluster] | None = None,
    workspaces: list[str] | None = None,
    workspace_clusters: Mapping[str, Cluster] | None = None,
    internal_base_url: str | None = None,
) -> int:
    """Run steps in order. A step that does not finalize stops the sweep."""
    total = len(steps)
    if total:
        log.info("running %d step(s): %s", total, ", ".join(step.id for step, _force in steps))
    for index, (step, force) in enumerate(steps, start=1):
        log.info("preparing step %d/%d %s", index, total, _step_line(step))
        finished = execute_step(
            sweep,
            run_dir,
            step,
            cluster,
            force=force,
            profile_name=profile_name,
            provider=provider,
            fileset=fileset,
            ttl_before=ttl_before,
            ttl_active=ttl_active,
            clock=clock,
            sleep=sleep,
            poll_seconds=poll_seconds,
            image=image,
            worker_digest=worker_digest,
            profile=profile,
            clusters=clusters,
            workspaces=workspaces,
            workspace_clusters=workspace_clusters,
            internal_base_url=internal_base_url,
        )
        log.info("step %s: %s", step.id, step_summary(run_dir, step.id))
        if not finished:
            log.error("error %s: did not finish; rerun to resume", step.id)
            return 1
    return 0


def step_summary(run_dir: Path, step_id: str) -> str:
    """One line of counts from the local records for a step."""
    counts: dict[str, int] = {}
    results = 0
    passed = 0
    finalized = 0
    is_gym = False
    directory = step_dir(run_dir, step_id)
    records = sorted(directory.glob("*.record.json")) if directory.is_dir() else []
    if not records:
        return "not run"
    for path in records:
        payload = read_json(path)
        if "finalized" in payload or "passed" in payload:
            is_gym = True
        submit = payload.get("submit")
        if submit != "accepted":
            key = str(submit) if submit in {"ambiguous", "submitting"} else "refused"
            counts[key] = counts.get(key, 0) + 1
            continue
        history = _history(payload)
        last = history[-1] if history else "unseen"
        counts[last] = counts.get(last, 0) + 1
        if payload.get("result_registered") is True:
            results += 1
        if payload.get("passed") is True:
            passed += 1
        if payload.get("finalized") is True:
            finalized += 1
    parts = [f"{len(records)} submitted"] + [f"{count} {status}" for status, count in sorted(counts.items())]
    if is_gym:
        parts.append(f"{passed} passed")
        parts.append(f"{finalized} finalized")
    else:
        parts.append(f"{results} with results")
    complete = "marker written" if marker_path(run_dir, step_id).is_file() else "no marker"
    return ", ".join(parts) + f"; {complete}"


def execute_step(
    sweep: Sweep,
    run_dir: Path,
    step: Step,
    cluster: Cluster,
    *,
    force: bool,
    profile_name: str,
    provider: str,
    fileset: str,
    ttl_before: int,
    ttl_active: int,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float,
    image: str | None = None,
    worker_digest: str = "",
    profile: ProfileFacts | None = None,
    clusters: list[Cluster] | None = None,
    workspaces: list[str] | None = None,
    workspace_clusters: Mapping[str, Cluster] | None = None,
    internal_base_url: str | None = None,
) -> bool:
    """Finalize leftovers, submit the configured count once, then require no unaccounted jobs."""
    owners = _owners(sweep, step, cluster, fileset, clusters, workspaces, workspace_clusters)
    spaces = list(owners)
    assignments = _assignments(sweep, step, spaces)
    previous_spaces = attempt_workspaces(run_dir, sweep.run_key, step)
    reconcile = dict(owners)
    for name in previous_spaces:
        if name in reconcile:
            continue
        if workspace_clusters is None or name not in workspace_clusters:
            raise ClusterWriteError(f"cannot recover step {step.id}: previous workspace {name} is unavailable")
        reconcile[name] = workspace_clusters[name]
    if step.kind == "gym":
        return execute_gym_step(
            sweep,
            run_dir,
            step,
            cast(Mapping[str, GymCluster], owners),
            force=force,
            profile_name=profile_name,
            ttl_before=ttl_before,
            ttl_active=ttl_active,
            clock=clock,
            sleep=sleep,
            poll_seconds=poll_seconds,
            clock_id=_CLOCK_ID,
            image=image,
            profile=profile,
            internal_base_url=internal_base_url or sweep.internal_base_url or "",
            reconcile_owners=cast(Mapping[str, GymCluster], reconcile),
            commit_marker_fn=_commit_marker,
            wipe_fn=_wipe_all,
        )
    prefix = step_prefix(sweep.run_key, step.id)
    existing = _step_jobs(reconcile, prefix, clock)
    budget = float(ttl_before + ttl_active)
    workspace_count = len(spaces)
    pod = sweep.pods[step.kind]
    inputs = execution_inputs(sweep, step, image, worker_digest, profile)
    directory = step_dir(run_dir, step.id)
    measurement_file = directory / "measurement.json"
    pending = directory / "pending-complete.json"
    release_file = directory / "barrier-release.json"
    stored = read_json(measurement_file) if measurement_file.is_file() else {}
    attempt = stored.get("barrier_attempt")
    barrier_scope = f"{step.id}/{UUID(attempt).hex}" if isinstance(attempt, str) else step.id
    same_measurement = (not previous_spaces or set(previous_spaces) == set(spaces)) and (
        measurement_matches(stored, step, workspaces=workspace_count, inputs=inputs) if stored else not inputs
    )
    if (
        not force
        and not existing
        and same_measurement
        and pending.is_file()
        and measurement_matches(read_json(pending), step, workspaces=workspace_count, inputs=inputs)
        and (step.kind != "barrier" or cohort_path(run_dir, step.id).is_file())
    ):
        return _commit_marker(run_dir, step, list(owners.values()), workspace_count)
    if existing:
        log.info("%s: finalizing %d job(s) left from an earlier run", step.id, len(existing))
        if not _finalize(
            run_dir,
            measured_step(run_dir, step),
            prefix,
            list(existing),
            clock,
            sleep,
            poll_seconds,
            budget,
            owners=reconcile,
            barrier_scope=barrier_scope,
        ):
            return False
        if _has_blocking_jobs(run_dir, step.id, reconcile, prefix, clock):
            return False
    elif not force and marker_matches(run_dir, step, workspaces=workspace_count, inputs=inputs):
        log.debug("%s: already complete; use --step %s to rerun", step.id, step.id)
        return True
    if (
        not force
        and same_measurement
        and not _marker_differs(run_dir, step, workspace_count)
        and _all_finalized(run_dir, sweep, step, workspace_count)
        and (step.kind != "barrier" or release_file.is_file() or cohort_path(run_dir, step.id).is_file())
    ):
        return _finish_step(run_dir, step, owners, clock)
    if existing:
        remaining = _step_jobs(reconcile, prefix, clock)
        if remaining:
            summary = ", ".join(f"{name}={job.status}" for name, (_, job, _) in remaining.items())
            log.error("%s: cannot replace step while %d job(s) are still listed (%s)", step.id, len(remaining), summary)
            return False
    _wipe_all(run_dir, step.id, list(reconcile.values()))
    measurement = {
        **step.measurement(),
        **pod.measurement(),
        **inputs,
        "workspaces": workspace_count,
        "workspace_names": spaces,
    }
    if step.kind == "barrier":
        attempt = uuid4().hex
        barrier_scope = f"{step.id}/{attempt}"
        measurement["barrier_attempt"] = attempt
    write_json(measurement_file, measurement)
    submitted_at = clock()
    if not _submit(
        sweep,
        run_dir,
        step,
        owners,
        profile_name,
        provider,
        clock,
        sleep,
        poll_seconds,
        ttl_before,
        ttl_active,
        image,
        worker_digest,
        barrier_scope,
        assignments,
    ):
        return False
    submit_seconds = clock() - submitted_at
    if step.kind == "barrier":
        try:
            release = _release_barrier(
                run_dir,
                step,
                barrier_scope,
                assignments,
                owners,
                prefix=prefix,
                started=submitted_at,
                clock=clock,
                sleep=sleep,
                poll_seconds=poll_seconds,
            )
        except ClusterWriteError:
            write_json(directory / "barrier-release-failed.json", {"released": False})
            for name, (workspace, job, _) in _step_jobs(owners, prefix, clock).items():
                if job.status not in TERMINAL:
                    owners[workspace].cancel(name)
            log.error(
                "barrier %s: release did not reach every workspace; rerun to drain and replace the cohort", step.id
            )
            return False
        release["submit_seconds"] = submit_seconds
        if release.get("released") is True:
            release["released_at"] = clock()
            release["clock_id"] = _CLOCK_ID
            total_jobs = step.count * workspace_count
            log.info("waiting for %d job(s) to exit after the barrier in %s", total_jobs, step.id)
        write_json(release_file, release)
    expected = [name for name, _space in assignments]
    if not _finalize(
        run_dir, step, prefix, expected, clock, sleep, poll_seconds, budget, owners=owners, barrier_scope=barrier_scope
    ):
        return False
    if _has_blocking_jobs(run_dir, step.id, owners, prefix, clock) or not _all_finalized(
        run_dir, sweep, step, workspace_count
    ):
        return False
    return _finish_step(run_dir, step, owners, clock)


def _finish_step(run_dir: Path, step: Step, owners: dict[str, Cluster], clock: Callable[[], float]) -> bool:
    if step.kind == "barrier" and not cohort_path(run_dir, step.id).is_file():
        release = read_json(step_dir(run_dir, step.id) / "barrier-release.json")
        _store_cohort(run_dir, step, list(owners), release, clock)
    return _commit_marker(run_dir, step, list(owners.values()), len(owners))


def clean_jobs(
    cluster: Cluster,
    prefix: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    budget: float,
    poll_seconds: float = POLL_SECONDS,
) -> bool:
    """Cancel non-terminal jobs, delete them, and fail if any prefix job is neither gone nor deleting."""
    started = clock()
    while True:
        live = _undeleted(cluster, prefix)
        if not live:
            return True
        for job in live:
            if job.status not in TERMINAL:
                cluster.cancel(job.name)
        live = _undeleted(cluster, prefix)
        if live and all(job.status in TERMINAL for job in live):
            for job in live:
                cluster.delete(job.name)
            return not _undeleted(cluster, prefix)
        if clock() - started >= budget:
            return False
        sleep(poll_seconds)


def clean_results(clusters: Sequence[Cluster], run_dir: Path, output_dir: Path) -> None:
    """Delete this run's fileset objects, local bundle, and report directory."""
    for cluster in clusters:
        for prefix in ("steps/", "barrier/", "reports/", WORKER_PATH):
            cluster.remove_prefix(prefix)
    for directory in (output_dir, run_dir):
        _remove_directory(directory)


def _remove_directory(directory: Path) -> None:
    try:
        shutil.rmtree(directory)
    except FileNotFoundError:
        if directory.exists():
            raise


def run_job_prefix(run_key: str) -> str:
    return run_prefix(run_key)


def _live(cluster: Cluster, prefix: str) -> list[JobView]:
    return [job for job in cluster.jobs(prefix) if job.name.startswith(prefix)]


def is_active(job: JobView) -> bool:
    return job.status not in TERMINAL and job.status != DELETION_PENDING_STATUS


def _undeleted(cluster: Cluster, prefix: str) -> list[JobView]:
    return [job for job in _live(cluster, prefix) if job.status != DELETION_PENDING_STATUS]


def _marker_differs(run_dir: Path, step: Step, workspaces: int) -> bool:
    path = marker_path(run_dir, step.id)
    return path.is_file() and not measurement_matches(read_json(path), step, workspaces=workspaces)


def _expected_names(sweep: Sweep, step: Step, workspaces: int) -> list[str]:
    total = step.count * workspaces
    return [job_name(sweep.run_key, step.id, index, total) for index in range(1, total + 1)]


def _assignments(sweep: Sweep, step: Step, spaces: list[str]) -> list[tuple[str, str]]:
    total = step.count * len(spaces)
    return [
        (job_name(sweep.run_key, step.id, index, total), spaces[(index - 1) % len(spaces)])
        for index in range(1, total + 1)
    ]


def _wipe_all(run_dir: Path, step_id: str, clusters: Sequence[Cluster]) -> None:
    for cluster in clusters:
        cluster.remove_prefix(f"steps/{step_id}/")
        cluster.remove_prefix(f"barrier/{step_id}/")
    _remove_directory(step_dir(run_dir, step_id))


def _step_jobs(
    owners: dict[str, Cluster],
    prefix: str,
    clock: Callable[[], float],
) -> dict[str, tuple[str, JobView, float]]:
    found: dict[str, tuple[str, JobView, float]] = {}
    for workspace, cluster in owners.items():
        jobs = _live(cluster, prefix)
        observed_at = clock()
        for job in jobs:
            if matches_step(job.name, prefix):
                if job.name in found:
                    raise ClusterWriteError(f"job {job.name} appears in multiple workspaces")
                found[job.name] = (workspace, job, observed_at)
    return found


def _drained(payload: dict[str, object], job: JobView) -> bool:
    """A job the platform is deleting after this run already finalized it as terminal."""
    return (
        job.status == DELETION_PENDING_STATUS
        and payload.get("terminal") is True
        and any(status in TERMINAL for status in _history(payload))
    )


def _has_blocking_jobs(
    run_dir: Path,
    step_id: str,
    owners: dict[str, Cluster],
    prefix: str,
    clock: Callable[[], float],
) -> bool:
    for name, (_workspace, job, _observed_at) in _step_jobs(owners, prefix, clock).items():
        path = record_path(run_dir, step_id, name)
        if not path.is_file() or not _drained(read_json(path), job):
            log.error("error %s: still listed as %s", name, job.status)
            return True
    return False


def _all_finalized(run_dir: Path, sweep: Sweep, step: Step, workspaces: int) -> bool:
    for name in _expected_names(sweep, step, workspaces):
        path = record_path(run_dir, step.id, name)
        if not path.is_file():
            return False
        record = read_json(path)
        if record.get("job_name") != name or record.get("submit") != "accepted" or record.get("terminal") is not True:
            return False
    return True


def _owners(
    sweep: Sweep,
    step: Step,
    cluster: Cluster,
    fileset: str,
    clusters: list[Cluster] | None,
    workspaces: list[str] | None,
    workspace_clusters: Mapping[str, Cluster] | None,
) -> dict[str, Cluster]:
    if workspaces is not None:
        group = clusters if clusters is not None else [cluster]
        return {space: item for space, item in zip(workspaces, group, strict=True)}
    if workspace_clusters is not None:
        names = workspace_names(sweep.run_key, step.workspaces)
        return {name: workspace_clusters[name] for name in names}
    return {fileset: cluster}


def _record(run_dir: Path, step_id: str, name: str) -> dict[str, object]:
    path = record_path(run_dir, step_id, name)
    if path.is_file():
        return read_json(path)
    payload: dict[str, object] = {
        "job_name": name,
        "submit": "accepted",
        "status_history": [],
        "terminal": False,
        "result_registered": False,
        "download_succeeded": False,
        "fileset_copy_succeeded": False,
    }
    write_json(path, payload)
    return payload


def _save(run_dir: Path, step_id: str, name: str, payload: dict[str, object]) -> None:
    write_json(record_path(run_dir, step_id, name), payload)


def _submitted_at(payload: dict[str, object], fallback: float) -> float:
    value = payload.get("submitted_at")
    if payload.get("clock_id") == _CLOCK_ID and isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return fallback


def _terminal_seen_at(payload: dict[str, object], fallback: float) -> float:
    """When the wait first saw the job terminal. Cleanup deletes jobs one at a time, so the clock then is later."""
    value = payload.get("terminal_seen_at")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return fallback


def _observe_terminal(payload: dict[str, object], observed_at: float) -> None:
    if "terminal_seen_at" not in payload:
        payload["terminal_seen_at"] = observed_at
        payload["terminal_clock_id"] = _CLOCK_ID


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


def _wait(
    run_dir: Path,
    step: Step,
    prefix: str,
    names: list[str],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float,
    budget: float,
    owners: dict[str, Cluster],
) -> bool:
    started = clock()
    while True:
        live = _step_jobs(owners, prefix, clock)
        pending = False
        now = clock()
        for name in names:
            payload = _record(run_dir, step.id, name)
            listed = live.get(name)
            if listed is None:
                seen_terminal = any(status in TERMINAL for status in _history(payload))
                if not seen_terminal:
                    pending = True
                    if now >= _submitted_at(payload, started) + budget:
                        log.error("error %s: not listed within %.0fs", name, budget)
                        return False
                continue
            workspace, job, observed_at = listed
            if _drained(payload, job):
                continue
            previous = payload.copy()
            payload["workspace"] = workspace
            _note(payload, job.status)
            if job.status in TERMINAL:
                _observe_terminal(payload, observed_at)
            if payload != previous:
                _save(run_dir, step.id, name, payload)
            if job.status not in TERMINAL:
                pending = True
                if now >= _submitted_at(payload, started) + budget:
                    log.error("error %s: still %s after %.0fs", name, job.status, budget)
                    return False
        if not pending:
            return True
        sleep(poll_seconds)


def _finalize(
    run_dir: Path,
    step: Step,
    prefix: str,
    names: list[str],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float,
    budget: float,
    *,
    owners: dict[str, Cluster],
    barrier_scope: str,
) -> bool:
    if not _wait(run_dir, step, prefix, names, clock, sleep, poll_seconds, budget, owners):
        return False
    live = _step_jobs(owners, prefix, clock)
    for name in names:
        payload = _record(run_dir, step.id, name)
        listed = live.get(name)
        if listed is None:
            continue
        workspace, job, _ = listed
        if _drained(payload, job):
            continue
        owner = owners[workspace]
        payload["workspace"] = workspace
        shell = step.kind in {"exit", "idle"}
        if step.kind == "barrier":
            _record_barrier_exit(payload, owner, barrier_scope, name, job, clock)
            if job.status in TERMINAL:
                payload["deletion_pending"] = True
            _save(run_dir, step.id, name, payload)
            if job.status in TERMINAL:
                owner.delete(name)
                payload["deleted_at"] = clock()
                payload["delete_clock_id"] = _CLOCK_ID
                payload.pop("deletion_pending")
                _save(run_dir, step.id, name, payload)
            continue
        body = owner.read_result(name) if not shell and job.status in TERMINAL else None
        payload["terminal"] = job.status in TERMINAL
        payload["result_registered"] = body is not None
        if shell and payload["terminal"]:
            payload["finished_at"] = _terminal_seen_at(payload, clock())
        if shell and job.status == "completed":
            payload["download_succeeded"] = False
            payload["fileset_copy_succeeded"] = False
            log.info("stopped %s", name)
        elif body is None:
            payload["download_succeeded"] = False
            payload["fileset_copy_succeeded"] = False
            _explain(payload, owner.diagnose(name), job.status)
        else:
            history = step_dir(run_dir, step.id) / f"{name}.jsonl"
            history.parent.mkdir(parents=True, exist_ok=True)
            history.write_bytes(body)
            payload["download_succeeded"] = True
            try:
                owner.write_file(f"steps/{step.id}/{name}.jsonl", body)
                payload["fileset_copy_succeeded"] = True
            except ClusterWriteError:
                payload["fileset_copy_succeeded"] = False
            if payload["fileset_copy_succeeded"]:
                log.info("stopped %s", name)
            else:
                log.error("error %s: fileset copy failed", name)
            log.debug("%s: result saved", name)
        _save(run_dir, step.id, name, payload)
        if job.status in TERMINAL:
            owner.delete(name)
    return True


def _explain(payload: dict[str, object], found: dict[str, object], status: str) -> None:
    raw_errors = found.get("errors")
    raw_tail = found.get("log_tail")
    errors = [str(item) for item in raw_errors] if isinstance(raw_errors, list) else []
    tail = [str(item).rstrip() for item in raw_tail] if isinstance(raw_tail, list) else []
    payload["platform_errors"] = errors
    payload["log_tail"] = tail
    reason = "; ".join(errors) if errors else f"{status}, no service-stress result"
    log.error("error %s: %s", payload.get("job_name"), reason)
    for line in tail:
        log.debug("%s: %s", payload.get("job_name"), line)


def _submit(
    sweep: Sweep,
    run_dir: Path,
    step: Step,
    owners: dict[str, Cluster],
    profile_name: str,
    provider: str,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float,
    ttl_before: int,
    ttl_active: int,
    image: str | None,
    worker_digest: str,
    barrier_scope: str,
    assignments: list[tuple[str, str]],
) -> bool:
    pod = sweep.pods[step.kind]
    prefix = step_prefix(sweep.run_key, step.id)
    accepted: list[str] = []
    budget = float(ttl_before + ttl_active)
    target = f" on {provider}/{profile_name}"
    across = f" across {len(owners)} workspaces" if len(owners) > 1 else ""
    log.info("submitting %d job(s) for %s%s%s", len(assignments), step.id, target, across)
    for name, space in assignments:
        environment = job_environment(sweep, step, space, worker_digest)
        if step.kind == "barrier":
            environment["STRESS_BARRIER_SCOPE"] = barrier_scope
        owner = owners[space]
        submit_started_at = clock()
        ok = owner.create_job(name, environment, pod, profile_name, provider, image)
        payload: dict[str, object] = {
            "job_name": name,
            "workspace": space,
            "submit": "accepted" if ok else "rejected",
            "status_history": [],
            "terminal": False,
            "result_registered": False,
            "download_succeeded": False,
            "fileset_copy_succeeded": False,
            "submitted_at": clock(),
            "submit_started_at": submit_started_at,
            "clock_id": _CLOCK_ID,
        }
        _save(run_dir, step.id, name, payload)
        if ok and len(owners) == 1:
            log.info("started %s", name)
        elif ok:
            log.info("started %s in %s", name, space)
        if not ok:
            if accepted:
                if step.kind == "barrier":
                    for accepted_name, accepted_space in assignments[: len(accepted)]:
                        owners[accepted_space].cancel(accepted_name)
                _finalize(
                    run_dir,
                    step,
                    prefix,
                    accepted,
                    clock,
                    sleep,
                    poll_seconds,
                    budget,
                    owners=owners,
                    barrier_scope=barrier_scope,
                )
            return False
        accepted.append(name)
    if step.kind == "barrier":
        log.info("submitted %d job(s) for %s; waiting for them to reach the barrier", len(accepted), step.id)
    else:
        log.info("waiting for %d job(s) in %s", len(accepted), step.id)
    return True


def _commit_marker(run_dir: Path, step: Step, clusters: Sequence[Cluster], workspaces: int) -> bool:
    body = dict(step.measurement())
    body["workspaces"] = workspaces
    measured = recorded_measurement(run_dir, step.id)
    body.update({key: measured[key] for key in EXECUTION_FIELDS if key in measured})
    encoded = json.dumps(body, indent=2, sort_keys=True).encode() + b"\n"
    pending = step_dir(run_dir, step.id) / "pending-complete.json"
    write_json(pending, body)
    cohort = cohort_path(run_dir, step.id).read_bytes() if step.kind == "barrier" else None
    try:
        for cluster in clusters:
            if cohort is not None:
                cluster.write_file(f"steps/{step.id}/cohort.json", cohort)
            cluster.write_file(f"steps/{step.id}/complete.json", encoded)
    except ClusterWriteError:
        return False
    write_json(marker_path(run_dir, step.id), body)
    pending.unlink(missing_ok=True)
    return True


def _record_barrier_exit(
    payload: dict[str, object], owner: Cluster, step_id: str, name: str, job: JobView, clock: Callable[[], float]
) -> None:
    raw = owner.read_file(barrier_exit_path(step_id, name))
    text = raw.decode().strip() if isinstance(raw, bytes) else ""
    reason = text if text in {"barrier", "timeout"} else "unknown"
    payload["exit_reason"] = reason
    payload["terminal"] = job.status in TERMINAL
    if job.status in TERMINAL:
        payload["finished_at"] = _terminal_seen_at(payload, clock())
    if reason == "barrier" and job.status == "completed":
        log.info("stopped %s: barrier", name)
        return
    if reason == "timeout":
        log.error("error %s: timed out waiting for the barrier", name)
        return
    log.error("error %s: exit %s (%s)", name, reason, job.status)


def _release_barrier(
    run_dir: Path,
    step: Step,
    barrier_scope: str,
    assignments: list[tuple[str, str]],
    owners: dict[str, Cluster],
    *,
    prefix: str,
    started: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float,
) -> dict[str, object]:
    timeout = float(step.timeout_seconds or 0)
    deadline = started + timeout
    names_by_space: dict[str, list[str]] = {}
    for name, space in assignments:
        names_by_space.setdefault(space, []).append(name)
    peak = 0
    peak_by_space = {space: 0 for space in names_by_space}
    ready_by_space = {space: 0 for space in names_by_space}
    ready_names: set[str] = set()
    terminal_names: set[str] = set()
    ready_total = 0
    released = False
    while True:
        ready_total = 0
        active_total = 0
        for space, names in names_by_space.items():
            owner = owners[space]
            ready_names.update(
                name
                for name in names
                if name not in ready_names and owner.read_file(barrier_ready_path(barrier_scope, name)) is not None
            )
            ready = sum(name in ready_names for name in names)
            ready_by_space[space] = ready
            ready_total += ready
            assigned = set(names)
            live = {job.name: job.status for job in _live(owner, prefix) if job.name in assigned}
            observed_at = clock()
            for name, status in live.items():
                if status in TERMINAL and name not in terminal_names:
                    terminal_names.add(name)
                    payload = _record(run_dir, step.id, name)
                    _note(payload, status)
                    _observe_terminal(payload, observed_at)
                    _save(run_dir, step.id, name, payload)
            active = sum(1 for name in names if live.get(name) == "active")
            peak_by_space[space] = max(peak_by_space[space], active)
            active_total += active
        peak = max(peak, active_total)
        now = clock()
        if now < deadline and ready_total == len(assignments) and not terminal_names:
            for space in names_by_space:
                if clock() >= deadline:
                    raise ClusterWriteError(f"barrier {step.id}: deadline expired during release")
                owners[space].write_file(barrier_release_path(barrier_scope), b"release\n")
                if clock() >= deadline:
                    raise ClusterWriteError(f"barrier {step.id}: release upload finished after the deadline")
            released = True
            log.info("barrier %s: %d/%d ready; releasing", step.id, ready_total, len(assignments))
            break
        if now >= deadline:
            log.error(
                "barrier %s: %d/%d ready after %.0fs; not releasing",
                step.id,
                ready_total,
                len(assignments),
                timeout,
            )
            break
        sleep(poll_seconds)
    return {
        "ready_count": ready_total,
        "ready_seconds": now - started,
        "released": released,
        "peak_active": peak,
        "ready_by_workspace": ready_by_space,
        "peak_by_workspace": peak_by_space,
    }


def _store_cohort(
    run_dir: Path,
    step: Step,
    spaces: list[str],
    release: dict[str, object],
    clock: Callable[[], float],
) -> None:
    ready_by = release.get("ready_by_workspace")
    peak_by = release.get("peak_by_workspace")
    ready_map = ready_by if isinstance(ready_by, dict) else {}
    peak_map = peak_by if isinstance(peak_by, dict) else {}
    by_workspace: dict[str, dict[str, int]] = {}
    for space in spaces:
        ready = ready_map.get(space, 0)
        peak = peak_map.get(space, 0)
        by_workspace[space] = {
            "accepted": 0,
            "ready": ready if isinstance(ready, int) else 0,
            "peak_active": peak if isinstance(peak, int) else 0,
            "barrier": 0,
            "timeout": 0,
            "unknown": 0,
        }
    directory = step_dir(run_dir, step.id)
    deleted_at: list[float] = []
    inferred = False
    absence_seen_at = clock()
    release_clock = release.get("clock_id")
    if directory.is_dir():
        for path in directory.glob("*.record.json"):
            payload = read_json(path)
            space = payload.get("workspace")
            if not isinstance(space, str) or space not in by_workspace or payload.get("submit") != "accepted":
                continue
            bucket = by_workspace[space]
            bucket["accepted"] += 1
            if payload.pop("deletion_pending", False) is True:
                payload["delete_observed_at"] = absence_seen_at
                payload["delete_clock_id"] = _CLOCK_ID
                write_json(path, payload)
            observed = payload.get("delete_observed_at")
            deleted = payload.get("deleted_at", observed)
            inferred = inferred or observed is not None
            if (
                isinstance(release_clock, str)
                and release_clock
                and payload.get("delete_clock_id") == release_clock
                and isinstance(deleted, (int, float))
                and not isinstance(deleted, bool)
            ):
                deleted_at.append(float(deleted))
            reason = payload.get("exit_reason")
            if reason == "barrier":
                bucket["barrier"] += 1
            elif reason == "timeout":
                bucket["timeout"] += 1
            else:
                bucket["unknown"] += 1
    barrier = sum(item["barrier"] for item in by_workspace.values())
    timeout = sum(item["timeout"] for item in by_workspace.values())
    unknown = sum(item["unknown"] for item in by_workspace.values())
    released_at = release.get("released_at")
    finalized_at = max(deleted_at) if len(deleted_at) == step.count * len(spaces) else None
    body: dict[str, object] = {
        "workspaces": spaces,
        "jobs_per_workspace": step.count,
        "submit_seconds": release.get("submit_seconds"),
        "ready_count": release.get("ready_count", 0),
        "ready_seconds": release.get("ready_seconds", 0),
        "released": release.get("released") is True,
        "peak_active": release.get("peak_active", 0),
        "release_to_finalized_seconds": (
            finalized_at - released_at
            if finalized_at is not None and isinstance(released_at, (int, float)) and released_at <= finalized_at
            else None
        ),
        "finalized_time_inferred": inferred,
        "barrier": barrier,
        "timeout": timeout,
        "unknown": unknown,
        "by_workspace": by_workspace,
    }
    write_json(cohort_path(run_dir, step.id), body)
    log.info("barrier %s: barrier=%d timeout=%d unknown=%d", step.id, barrier, timeout, unknown)
