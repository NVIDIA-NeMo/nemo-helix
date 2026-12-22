# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reconcile a completed bundle against the original run. Publish only allowlisted fields."""

import json
import os
import tarfile
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from nemo_evals.jobs.gym_rollouts import scoring_rows
from nemo_helix_plugin.client.errors import NemoTransportError
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.jobs.client import JobsClient

from .driver import WORKSPACE, reward, verdict


def summary(ids, rows, scores, *, live, weekly=False, failed=False, min_partial_coverage=0.8):
    if len(set(ids)) != len(ids) or set(scores) - set(ids) or set(rows) - set(range(len(ids))):
        raise ValueError("Foreign or duplicate task")
    episodes = set()
    details = []
    values = []
    for i, task_id in enumerate(ids):
        row = rows.get(i, {})
        value = reward(row, live=live)
        by_role = row.get("_nhx_episode_ids", {})
        for ep in by_role.values():
            if not ep or ep in episodes:
                raise ValueError("Duplicate episode")
            episodes.add(ep)
        roles = {"agent", "verifier"} if live else {"verifier"}
        launches = row.get("_nhx_launches", {})
        if (
            not isinstance(launches, dict)
            or set(launches) - roles
            or any(state not in ("confirmed", "unknown") for state in launches.values())
        ):
            raise ValueError("Invalid launch evidence")
        if set(by_role) != roles:
            value = None
        if value is not None and scores.get(task_id) != value:
            raise ValueError("Gym reward differs from SDK result")
        if value is not None:
            values.append(value)
        delivery = (row.get("_ng_failure_record") or {}).get("delivery")
        details.append(
            dict(
                task_id=task_id,
                launches=launches,
                reward=value,
                cause=None if value is not None else ("inconclusive" if row else "missing_trial"),
                delivery=delivery if delivery in ("possibly_delivered", "not_sent", "delivered") else None,
            )
        )
    return dict(
        expected=len(ids),
        trial_count=len(rows),
        missing=len(ids) - len(values),
        unsolved=len(values) - sum(values),
        solved_over_conclusive=sum(values) / len(values) if values else None,
        solved_over_expected=sum(values) / len(ids) if ids else None,
        conclusive=len(values),
        solved=sum(values),
        tasks=details,
        verdict=verdict(len(values), len(ids), weekly=weekly, failed=failed, min_partial_coverage=min_partial_coverage),
    )


def check_cleanup(terminal, expected, *, live, complete=True):
    """Confirm closure independently from task scores or a successful Job status."""
    if not terminal or terminal.get("host_closed") is not True or terminal.get("episodes_closed") is not True:
        return False
    counts = terminal.get("episode_counts")
    maximum = {"agent": expected if live else 0, "verifier": expected}
    if (
        not isinstance(counts, dict)
        or set(counts) != set(maximum)
        or any(type(n) is not int or not 0 <= n <= maximum[k] for k, n in counts.items())
        or (complete and counts != maximum)
    ):
        raise ValueError("Invalid episode counts")
    return True


def atomic_report(path: Path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(json.dumps(data, sort_keys=True, allow_nan=False).encode())
    Path(stream.name).replace(path)


def _scores(trials, scores):
    by_id = {t["task_id"]: t for t in trials}
    if len(by_id) != len(trials) or len({s["task_id"] for s in scores}) != len(scores):
        raise ValueError("Multiple trials or scores")
    values = {}
    for score in scores:
        trial = by_id[score["task_id"]]
        if trial["id"] != score["trial_id"] or score["metric_type"] != "gym_reward":
            raise ValueError("Unmatched score")
        if score["status"] == "completed" and trial["status"] == "completed":
            (output,) = score["outputs"]
            if output["name"] != "reward" or type(output["value"]) not in (int, float) or output["value"] not in (0, 1):
                raise ValueError("Unknown metric output")
            values[score["task_id"]] = output["value"]
    return values


class _BundleStream:
    """Let tarfile read a streamed Jobs response without buffering private captures."""

    def __init__(self, chunks, remaining):
        self.chunks = chunks
        self.remaining = remaining
        self.buffer = bytearray()

    def read(self, size):
        while len(self.buffer) < size:
            self.remaining()
            chunk = next(self.chunks, None)
            if chunk is None:
                break
            self.buffer.extend(chunk)
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data


def _members(stream):
    parts = {}
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for member in archive:
            key = Path(member.name).name
            if key not in ("trials.jsonl", "scores.jsonl", "gym-collection.json"):
                continue
            if key in parts or not member.isfile() or member.size > 128 * 1024 * 1024:
                raise ValueError("Invalid results archive")
            source = archive.extractfile(member)
            if source is None:
                raise ValueError("Missing result data")
            if key == "gym-collection.json":
                parts[key] = json.load(source)
            else:
                parts[key] = [json.loads(line) for line in source if line.strip()]
    return parts


def _download(jobs, run):
    # A named GET is job-wide. Check the immutable registration on the saved attempt first.
    listing = (
        jobs.with_options(timeout=run.remaining())
        .list_job_results(workspace=WORKSPACE, name=run.job_id, query_params={"attempt_id": run.attempt_id})
        .data()
        .data
    )
    bundles = [r for r in listing if r.name == "agent-eval-results"]
    if len(bundles) != 1 or any(
        r.workspace != WORKSPACE or r.job != run.job_id or r.attempt_id != run.attempt_id for r in listing
    ):
        raise ValueError("Missing or foreign result registration")
    for attempt in range(2):
        try:
            response = jobs.with_options(timeout=run.remaining()).download_job_result(
                workspace=WORKSPACE, job=run.job_id, name="agent-eval-results"
            )
            with response.stream() as chunks:
                return _members(_BundleStream(chunks, run.remaining))
        except NemoTransportError:
            if attempt:
                raise


def read_bundle(jobs, run, ids, records):
    """Join the final SDK scores with the same worker's collector and broker evidence."""
    pods = {}
    for step, tasks in records.items():
        if len(tasks) != 1:
            raise ValueError("Expected one Pod per step")
        name = tasks[0].name
        uid = name.removeprefix("task-")
        if uid == name or str(UUID(uid)) != uid:
            raise ValueError("Invalid worker identity")
        pods[step] = uid
    parts = _download(jobs, run)
    audit = parts["gym-collection.json"]
    if (
        audit["job_id"] != run.job_id
        or audit["attempt_id"] != run.attempt_id
        or audit["pod_uid"] != pods["agent-evaluate"]
        or audit["task_ids"] != ids
        or not audit["run_id"]
    ):
        raise ValueError("Unexpected collection identity")
    rows = audit["rows"]
    scoring_rows(rows, len(ids))
    trials = parts["trials.jsonl"]
    if {trial["task_id"] for trial in trials} != set(ids):
        raise ValueError("Unexpected task IDs in bundle")
    for trial in trials:
        meta = trial["metadata"]
        i = meta["_ng_task_index"]
        if (
            meta["gym_run_id"] != audit["run_id"]
            or type(i) is not int
            or not 0 <= i < len(ids)
            or trial["task_id"] != ids[i]
            or meta["_ng_rollout_index"] != 0
        ):
            raise ValueError("Unexpected SDK trial identity")
    return {r["_ng_task_index"]: r for r in rows}, _scores(trials, parts["scores.jsonl"]), audit["teardown"]


def reconcile(client, run, parent, tasks, directory, *, live, weekly=False, failed=False, min_partial_coverage=0.8):
    """Read only one original attempt. Neither successful nor interrupted runs launch new work."""
    if client.require_workspace(None) != WORKSPACE or not run.job_id or not run.attempt_id:
        raise ValueError("Missing workspace or attempt")
    run._owned(parent)
    jobs = JobsClient.from_client(client).with_options(timeout=run.remaining(), retry=RetryPolicy(max_retries=0))
    steps = run.steps(parent, run.remaining())
    if (
        len(steps) != 2
        or {s.name for s in steps} != {"stage-environment", "agent-evaluate"}
        or any(s.job_id != run.job_id or s.attempt_id != run.attempt_id for s in steps)
    ):
        raise ValueError("Unexpected executed steps")
    if parent.status != "completed" or any(step.status != "completed" for step in steps):
        raise ValueError("Evaluation did not complete")
    if not live:
        attempt = jobs.get_job_attempt(workspace=WORKSPACE, job=run.job_id, attempt=run.attempt_id).data()
        target = parent.spec["target"]
        if (
            attempt.workspace != WORKSPACE
            or attempt.job != run.job_id
            or attempt.id != run.attempt_id
            or attempt.seq != 0
            or not attempt.is_current
            or attempt.status != "completed"
            or any(step.status != "completed" for step in steps)
            or target["model_type"] != "none"
            or target.get("env_secrets")
            or target["num_repeats"] != 1
            or not target.get("start_not_after")
            or parent.output_location != "output-" + run.run_id
        ):
            raise ValueError("Expected a completed model-free first attempt")
    records = {
        s.name: jobs.with_options(timeout=run.remaining())
        .list_attempt_step_tasks(workspace=WORKSPACE, job=run.job_id, attempt=run.attempt_id, step=s.name)
        .data()
        .data
        for s in steps
    }
    ids = [task.id for task in tasks]
    rows, scores, teardown = read_bundle(jobs, run, ids, records)
    if not check_cleanup(teardown, len(tasks), live=live, complete=False):
        failed = True
    run.remaining()
    result = summary(
        ids,
        rows,
        scores,
        live=live,
        weekly=weekly,
        failed=failed,
        min_partial_coverage=min_partial_coverage,
    )
    if live:
        from .live import UnresolvedUsage, audit

        try:
            source = Path(os.environ.get("DEEPSWE_DELIVERIES", "/budget/deliveries")) / f"{run.run_id}.json"
            records = json.loads(source.read_bytes()) if source.is_file() else []
            required = {
                rows[i]["_ng_rollout_id"] for i, item in enumerate(result["tasks"]) if item["reward"] is not None
            }
            result.update(audit(list(rows.values()), records, required))
        except UnresolvedUsage as error:
            result.update(error.evidence, verdict="failed", cause="unresolved_usage")
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            result.update(verdict="failed", cause="invalid_model_evidence")
    return result, teardown
