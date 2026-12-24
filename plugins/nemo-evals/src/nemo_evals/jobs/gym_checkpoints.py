# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Attempt-scoped Gym checkpoints. Registration commits each uploaded row."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import UUID

from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.job_results import HelixJobResults
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.constants import NEMO_JOB_TASK_ENVVAR
from nhx_evals_sdk.agent_eval.results import AgentEvalResult
from nhx_evals_sdk.agent_eval.reward_keys import GYM_OMITTED_KEY
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric
from nhx_evals_sdk.agent_eval.runtimes.gym.records import NG_FAILURE_CLASS, NG_ROLLOUT_INDEX, NG_TASK_INDEX
from nhx_evals_sdk.agent_eval.runtimes.gym.results import trials_from_rollouts
from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import _unpack_model_call_captures, _write_records
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig, AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial
from sandboxed_gym.rollout_events import reliable_rollout_events

COLLECTOR_RECORD = "_nhx_collector_record"
ROLLOUT_ID = "_ng_rollout_id"
COUNT_AS_ZERO = "_ng_failure_counts_as_zero"


def require_checkpoint_metrics(tasks: Sequence[AgentEvalTask]) -> None:
    """Imported trials must score identically without runner hooks or inference."""
    default = GymRewardMetric()
    for task in tasks:
        if len(task.metrics) != 1 or type(task.metrics[0]) is not GymRewardMetric or task.metrics[0] != default:
            raise ValueError("Gym checkpoints require exactly one default GymRewardMetric per task")


def _matches(row: Any, index: int) -> bool:
    return (
        isinstance(row, dict)
        and type(row.get(NG_TASK_INDEX)) is int
        and row[NG_TASK_INDEX] == index
        and type(row.get(NG_ROLLOUT_INDEX)) is int
        and row[NG_ROLLOUT_INDEX] == 0
    )


def _validate_row(row: dict[str, Any], index: int) -> None:
    if not _matches(row, index):
        raise ValueError("invalid rollout identity")
    rollout_id = row.get(ROLLOUT_ID)
    if ROLLOUT_ID in row and (not isinstance(rollout_id, str) or not rollout_id):
        raise ValueError("invalid rollout identity")
    merged = row.get(COLLECTOR_RECORD)
    if merged is not None and (
        not _matches(merged, index) or rollout_id is None or merged.get(ROLLOUT_ID) != rollout_id
    ):
        raise ValueError("invalid collector identity")


def _for_scoring(row: dict[str, Any]) -> dict[str, Any]:
    """Project the registered row into the SDK's scalar reward or failure sidecar."""
    if row.get("reward_components"):
        raise ValueError("Gym checkpoints do not support reward_components")
    result = row.copy()
    merged = result.pop(COLLECTOR_RECORD, None)
    # Only the matched collector can authorize a metric zero, never the reply alone.
    result.pop(COUNT_AS_ZERO, None)
    if row.get(GYM_OMITTED_KEY) is True:
        result[NG_FAILURE_CLASS] = "skipped"
    elif merged is None or not all(
        reliable_rollout_events(source) and source.get("mask_sample") is not True for source in (row, merged)
    ):
        result[NG_FAILURE_CLASS] = row.get(NG_FAILURE_CLASS) or "unconfirmed_collection"
    elif any(
        source.get(NG_FAILURE_CLASS) is not None or source.get("_ng_failure_record") is not None
        for source in (row, merged)
    ):
        failure = row.get(NG_FAILURE_CLASS) or merged.get(NG_FAILURE_CLASS)
        result[NG_FAILURE_CLASS] = failure or "unconfirmed_collection"
        if failure and failure == merged.get(NG_FAILURE_CLASS) and merged.get(COUNT_AS_ZERO) is True:
            result[COUNT_AS_ZERO] = True
    else:
        return result
    result.pop("reward", None)
    return result


class CheckpointWriter:
    """One writer per worker attempt. Reserve indices before yielding to any upload."""

    def __init__(
        self,
        *,
        save: Callable[[str, Path], object],
        job_id: str,
        attempt_id: str,
        pod_uid: str,
        run_id: str,
        tasks: Sequence[AgentEvalTask],
    ):
        if not job_id or not attempt_id or not run_id or str(UUID(pod_uid)) != pod_uid:
            raise ValueError("missing checkpoint identity")
        self.save = save
        self.pod_uid = pod_uid
        self.index = {str(i): task.id for i, task in enumerate(tasks)}
        self.identity = dict(job_id=job_id, attempt_id=attempt_id, pod_uid=pod_uid, run_id=run_id)
        self._lock = Lock()
        self._reserved: set[int] = set()
        self._rollouts: set[str] = set()
        self._failed = False

    @classmethod
    def from_job(cls, ctx: JobContext, run_id: str, tasks: Sequence[AgentEvalTask]) -> CheckpointWriter:
        if not isinstance(ctx.results, HelixJobResults) or not ctx.job_uid or not ctx.attempt_id:
            raise ValueError("durable Gym checkpoints require platform job results")
        return cls(
            save=ctx.results.save_once,
            job_id=ctx.job_uid,
            attempt_id=ctx.attempt_id,
            pod_uid=os.environ.get(NEMO_JOB_TASK_ENVVAR, ""),
            run_id=run_id,
            tasks=tasks,
        )

    def _publish(self, name: str, data: bytes) -> None:
        with tempfile.TemporaryDirectory() as private:
            path = Path(private) / "record.json"
            path.write_bytes(data)
            self.save(name, path)

    async def _invalidate(self, cause: str, index: int | None) -> None:
        with self._lock:
            first = not self._failed
            self._failed = True
        if first:
            payload = json.dumps({**self.identity, "cause": cause, "task_index": index}).encode()
            await asyncio.to_thread(self._publish, f"validation-failed-{self.pod_uid}", payload)
        raise ValueError(cause)

    async def duplicate_launch(self, index: int) -> None:
        """Called by the trusted launch observer as soon as a duplicate is confirmed."""
        await self._invalidate("duplicate launch", index)

    async def __call__(self, chunk: list[dict[str, Any]], results: list[Any]) -> None:
        index = chunk[0].get(NG_TASK_INDEX) if len(chunk) == 1 else None
        if (
            type(index) is not int
            or str(index) not in self.index
            or not _matches(chunk[0], index)
            or len(results) != 1
            or not isinstance(results[0], dict)
        ):
            await self._invalidate("invalid rollout identity", None)
            return
        row = results[0]
        try:
            _validate_row(row, index)
        except ValueError:
            await self._invalidate("invalid rollout identity", index)
        rollout_id = row.get(ROLLOUT_ID)
        with self._lock:
            duplicate = index in self._reserved or rollout_id in self._rollouts
            self._reserved.add(index)
            if rollout_id is not None:
                self._rollouts.add(rollout_id)
        if duplicate:
            await self._invalidate("duplicate rollout identity", index)
        payload = json.dumps(
            {**self.identity, "index_to_task_id": self.index, "task_id": self.index[str(index)], "row": row},
            allow_nan=False,
        ).encode()
        await asyncio.to_thread(self._publish, f"checkpoint-{index}-{self.pod_uid}", payload)
        results[0] = _for_scoring(row)


@dataclass(frozen=True)
class RecoveredRollouts:
    run_id: str | None
    rows: dict[int, dict[str, Any]]
    task_ids: tuple[str, ...]

    @property
    def missing(self) -> list[str]:
        return [task_id for i, task_id in enumerate(self.task_ids) if i not in self.rows]

    async def score(self, tasks: Sequence[AgentEvalTask], work_dir: Path) -> AgentEvalResult | None:
        """Score only covered tasks. Pass imported trials so recovery cannot start a runner."""
        from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator

        require_checkpoint_metrics(tasks)
        trials = self.trials(tasks, work_dir)
        if not trials:
            return None
        return await AgentEvaluator().run(
            tasks=[tasks[i] for i in sorted(self.rows)],
            trials=trials,
            config=AgentEvalRunConfig(run_id=self.run_id, work_dir=work_dir),
        )

    def trials(self, tasks: Sequence[AgentEvalTask], work_dir: Path) -> list[AgentEvalTrial]:
        """Replay the SDK parser with the original indices, including holes."""
        if tuple(task.id for task in tasks) != self.task_ids:
            raise ValueError("task order differs from the checkpoint index")
        if not self.run_id:
            return []
        records = [_for_scoring(self.rows[i]) for i in sorted(self.rows)]
        directory = Path(tempfile.mkdtemp(dir=work_dir, prefix="gym-recovery-"))
        captures = _unpack_model_call_captures(records, directory)
        path = directory / "rollouts.jsonl"
        _write_records(records, path)
        return trials_from_rollouts(
            path, tasks, dict(enumerate(self.task_ids)), run_id=self.run_id, capture_dir=captures
        )


def read_checkpoints(
    jobs: JobsClient, *, workspace: str, job_id: str, attempt_id: str, tasks: Sequence[AgentEvalTask]
) -> RecoveredRollouts:
    """Reconcile the original attempt for both normal reporting and report-only recovery."""
    if not workspace or not job_id or not attempt_id or attempt_id == "current":
        raise ValueError("checkpoint recovery requires the original job and attempt")
    registrations = (
        jobs.list_job_results(workspace=workspace, name=job_id, query_params={"attempt_id": attempt_id}).data().data
    )
    writers = set()
    checkpoints = {}
    names = set()
    index = {str(i): task.id for i, task in enumerate(tasks)}
    for record in registrations:
        if record.job != job_id or record.attempt_id != attempt_id or record.workspace != workspace:
            raise ValueError("foreign checkpoint registration")
        if record.name in names:
            raise ValueError("duplicate job result name")
        names.add(record.name)
        if record.name.startswith("validation-failed-"):
            raise ValueError("worker reported a validation failure")
        if record.name.startswith("worker-final-"):
            writers.add(record.name.removeprefix("worker-final-"))
        if record.name.startswith("checkpoint-"):
            _, number, pod_uid = record.name.split("-", 2)
            if number not in index or int(number) in checkpoints or str(UUID(pod_uid)) != pod_uid:
                raise ValueError("invalid checkpoint registration")
            writers.add(pod_uid)
            checkpoints[int(number)] = record.name
    if len(writers) > 1:
        raise ValueError("multiple checkpoint writers")
    rows = {}
    run_id = None
    seen = set()
    for i, name in checkpoints.items():
        raw = jobs.download_job_result(workspace=workspace, job=job_id, name=name).read()
        try:
            data = json.loads(raw)
        except ValueError:
            raise ValueError("unreadable checkpoint") from None
        if (
            not isinstance(data, dict)
            or data.get("job_id") != job_id
            or data.get("attempt_id") != attempt_id
            or data.get("pod_uid") not in writers
            or data.get("index_to_task_id") != index
            or data.get("task_id") != index[str(i)]
            or not isinstance(data.get("run_id"), str)
            or not data["run_id"]
            or (run_id is not None and run_id != data["run_id"])
            or not isinstance(data.get("row"), dict)
        ):
            raise ValueError("inconsistent checkpoint identity")
        run_id = data["run_id"]
        row = data["row"]
        _validate_row(row, i)
        rollout_id = row.get(ROLLOUT_ID)
        if rollout_id is not None:
            if rollout_id in seen:
                raise ValueError("duplicate checkpoint rollout identity")
            seen.add(rollout_id)
        rows[i] = row
    return RecoveredRollouts(run_id, rows, tuple(index.values()))
