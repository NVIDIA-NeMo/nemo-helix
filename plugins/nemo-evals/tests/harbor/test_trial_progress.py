# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A task Job reports each Harbor trial's progress as Harbor moves it through its lifecycle."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from harbor.job import DatasetConfig, Job, JobConfig
from harbor.models.job.config import RetryConfig
from harbor.models.trial.config import AgentConfig, TrialConfig
from harbor.models.trial.result import ExceptionInfo, StepResult, TrialResult
from harbor.models.verifier.result import VerifierResult
from harbor.trial.hooks import HookCallback, TrialEvent, TrialHookEvent
from nemo_evals.harbor.trial_progress import TrialProgressReporter, trial_error, trial_reward
from nemo_evals.taskset_runs.trials import TRIAL_COUNTS_STATUS_KEY, TRIALS_STATUS_KEY, TrialPhase, TrialProgress
from nhx_evals_sdk.agent_eval.trials import UNKNOWN_ERROR_TYPE

STARTED = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


@pytest.fixture
async def job(tmp_path: Path) -> Job:
    """A planned Harbor job: two attempts at one task, each retried once on errors Harbor retries."""
    task = tmp_path / "dataset" / "hello-world"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "task.toml").write_text('[task]\nname = "trial-rec/hello-world"\n')
    (task / "instruction.md").write_text("Say hello.\n")
    (task / "environment" / "Dockerfile").write_text("FROM scratch\n")
    (task / "tests" / "test.sh").write_text("exit 0\n")
    return await Job.create(
        JobConfig(
            job_name="job",
            jobs_dir=tmp_path / "jobs",
            n_attempts=2,
            retry=RetryConfig(max_retries=1),
            agents=[AgentConfig(name="oracle")],
            datasets=[DatasetConfig(path=tmp_path / "dataset")],
        )
    )


class Harbor:
    """The hooks the reporter registers on the job, fired the way Harbor fires them."""

    def __init__(self, job: Job, monkeypatch: pytest.MonkeyPatch) -> None:
        self.hooks: dict[TrialEvent, list[HookCallback]] = {}

        def add_hook(event: TrialEvent, callback: HookCallback) -> Job:
            self.hooks.setdefault(event, []).append(callback)
            return job

        monkeypatch.setattr(job, "add_hook", add_hook)

    async def fire(self, event: TrialEvent, config: TrialConfig, result: TrialResult | None = None) -> None:
        hook_event = TrialHookEvent.model_construct(
            event=event,
            task_name="hello-world",
            config=config,
            result=result or TrialResult.model_construct(started_at=STARTED),
            timestamp=STARTED,
        )
        for hook in self.hooks.get(event, []):
            await hook(hook_event)
        await _reported()

    async def run(self, config: TrialConfig, *, error: str | None = None, reward: float | None = 1.0) -> None:
        """One attempt: started, agent, verifier, ended."""
        for event in (TrialEvent.START, TrialEvent.AGENT_START, TrialEvent.VERIFICATION_START):
            await self.fire(event, config)
        await self.fire(TrialEvent.END, config, _result(error=error, reward=reward))


def _result(
    *, error: str | None = None, reward: float | None = None, trial_name: str = "", trial_dir: Path = Path("/no-trial")
) -> TrialResult:
    return TrialResult.model_construct(
        trial_name=trial_name,
        trial_uri=trial_dir.as_uri(),
        started_at=STARTED,
        finished_at=STARTED.replace(minute=5),
        exception_info=_error(error) if error is not None else None,
        verifier_result=VerifierResult(rewards={"reward": reward}) if reward is not None else None,
    )


def _stopped_sandbox(trial_dir: Path, cause: str) -> Path:
    """A trial directory holding the record NeMo's OpenSandbox environment writes for a sandbox that stopped."""
    trial_dir.mkdir(parents=True)
    record = {"role": "agent", "sandbox_id": "sbx-1", "cause": cause, "detail": f"the sandbox stopped: {cause}"}
    (trial_dir / "nemo-sandbox-termination-sbx-1.json").write_text(json.dumps(record))
    return trial_dir


def _error(kind: str) -> ExceptionInfo:
    return ExceptionInfo(
        exception_type=kind, exception_message=f"{kind}: boom", exception_traceback="", occurred_at=STARTED
    )


async def _reported() -> None:
    """Let the reports the hooks scheduled in the background reach ``publish``."""
    await asyncio.sleep(0)


class Reports:
    """Every report the reporter published, as the task Job's status details would receive them."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    async def __call__(self, details: dict[str, Any]) -> None:
        self.published.append(details)

    def last(self) -> list[TrialProgress]:
        return [TrialProgress.model_validate(item) for item in self.published[-1][TRIALS_STATUS_KEY]]

    def phases(self) -> list[TrialPhase]:
        return [trial.phase for trial in self.last()]


@pytest.fixture
def harbor(job: Job, monkeypatch: pytest.MonkeyPatch) -> Harbor:
    return Harbor(job, monkeypatch)


def _reporter(reports: Reports) -> TrialProgressReporter:
    return TrialProgressReporter(reports, reward_key="reward", session_id=lambda trial: f"run-1-task-0:{trial}")


async def test_every_planned_trial_is_reported_pending_with_its_session(job: Job, harbor: Harbor) -> None:
    reports = Reports()
    configs = job._remaining_trial_configs

    async with _reporter(reports).job_scope()(job):
        await _reported()
        trials = reports.last()

    assert [trial.trial for trial in trials] == [config.trial_name for config in configs]
    assert {trial.phase for trial in trials} == {TrialPhase.PENDING}
    assert [trial.session_id for trial in trials] == [f"run-1-task-0:{config.trial_name}" for config in configs]


async def test_a_resumed_job_reports_the_trials_it_already_finished(job: Job, harbor: Harbor) -> None:
    """Harbor resumes per trial: finished trials aren't run again, but they're still the task's trials."""
    reports = Reports()
    succeeded, cancelled = job._remaining_trial_configs
    job._existing_trial_results = [
        _result(reward=0.5, trial_name=succeeded.trial_name),
        _result(error="CancelledError", trial_name=cancelled.trial_name),  # how Harbor records a cancelled trial
    ]
    job._remaining_trial_configs = []

    async with _reporter(reports).job_scope()(job):
        pass

    done, stopped = reports.last()
    assert (done.trial, done.phase, done.reward) == (succeeded.trial_name, TrialPhase.SUCCEEDED, 0.5)
    assert (stopped.trial, stopped.phase) == (cancelled.trial_name, TrialPhase.CANCELLED)


async def test_each_lifecycle_event_is_reported_as_it_happens(job: Job, harbor: Harbor) -> None:
    reports = Reports()
    first, second = job._remaining_trial_configs

    async with _reporter(reports).job_scope()(job):
        await harbor.fire(TrialEvent.START, first)
        assert reports.phases() == [TrialPhase.STARTING, TrialPhase.PENDING]

        await harbor.fire(TrialEvent.AGENT_START, first)
        assert reports.phases() == [TrialPhase.AGENT_RUNNING, TrialPhase.PENDING]

        await harbor.fire(TrialEvent.VERIFICATION_START, first)
        assert reports.phases() == [TrialPhase.VERIFYING, TrialPhase.PENDING]

        await harbor.fire(TrialEvent.END, first, _result(reward=0.5))
        await harbor.run(second, reward=1.0)

    done, other = reports.last()
    assert reports.phases() == [TrialPhase.SUCCEEDED, TrialPhase.SUCCEEDED]
    assert (done.attempts, done.reward, done.started_at, done.finished_at) == (
        1,
        0.5,
        STARTED,
        STARTED.replace(minute=5),
    )
    assert other.reward == 1.0
    assert done.error is None and done.error_type is None


async def test_an_error_is_retrying_until_harbor_stops_retrying_it(job: Job, harbor: Harbor) -> None:
    reports = Reports()
    first, second = job._remaining_trial_configs

    async with _reporter(reports).job_scope()(job):
        await harbor.run(first, error="RuntimeError", reward=None)
        retrying = reports.last()[0]

        await harbor.run(first, error="RuntimeError", reward=None)

        # Harbor scores an agent that timed out, and never retries the timeout.
        await harbor.run(second, error="AgentTimeoutError", reward=0.0)

    assert (retrying.phase, retrying.finished_at, retrying.error_type) == (TrialPhase.RETRYING, None, "RuntimeError")

    errored, timed_out = reports.last()
    assert (errored.phase, errored.attempts, errored.error) == (TrialPhase.ERRORED, 2, "RuntimeError: boom")
    assert errored.finished_at is not None
    assert (timed_out.phase, timed_out.attempts, timed_out.reward) == (TrialPhase.ERRORED, 1, 0.0)


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("verifier_reward", [None, 0.6])
async def test_settled_timeout_counts_as_completed_and_contributes_to_mean(
    job: Job, harbor: Harbor, resumed: bool, verifier_reward: float | None
) -> None:
    reports = Reports()
    success, timeout = job._remaining_trial_configs
    if resumed:
        job._existing_trial_results = [
            _result(trial_name=success.trial_name, reward=1.0),
            _result(trial_name=timeout.trial_name, error="AgentTimeoutError", reward=verifier_reward),
        ]
        job._remaining_trial_configs = []

    async with _reporter(reports).job_scope()(job):
        if not resumed:
            await harbor.run(success, reward=1.0)
            await harbor.run(timeout, error="AgentTimeoutError", reward=verifier_reward)

    expected_reward = verifier_reward if verifier_reward is not None else 0.0
    _, timed_out = reports.last()
    assert (timed_out.phase, timed_out.reward, timed_out.error_type) == (
        TrialPhase.ERRORED,
        expected_reward,
        "AgentTimeoutError",
    )
    assert reports.published[-1][TRIAL_COUNTS_STATUS_KEY] == {
        "total": 2,
        "completed": 2,
        "phases": {"succeeded": 1, "errored": 1},
        "rewarded": 2,
        "reward": (1.0 + expected_reward) / 2,
        "errors": {"AgentTimeoutError": 1},
    }


async def test_retried_timeout_contributes_only_its_final_reward(job: Job, harbor: Harbor) -> None:
    reports = Reports()
    trial, _ = job._remaining_trial_configs
    job.config.retry = RetryConfig(max_retries=1, exclude_exceptions=[])

    async with _reporter(reports).job_scope()(job):
        await harbor.run(trial, error="AgentTimeoutError", reward=0.6)
        assert reports.last()[0].phase is TrialPhase.RETRYING
        assert reports.published[-1][TRIAL_COUNTS_STATUS_KEY]["rewarded"] == 0
        assert reports.published[-1][TRIAL_COUNTS_STATUS_KEY]["completed"] == 0

        await harbor.run(trial, reward=1.0)
        assert reports.published[-1][TRIAL_COUNTS_STATUS_KEY]["reward"] == 1.0
        assert reports.published[-1][TRIAL_COUNTS_STATUS_KEY]["completed"] == 1
        assert reports.published[-1][TRIAL_COUNTS_STATUS_KEY]["errors"] == {}


async def test_a_trial_whose_sandbox_stopped_reports_the_error_type_its_final_result_has(
    job: Job, harbor: Harbor, tmp_path: Path
) -> None:
    """Harbor reports whichever call hit the dead sandbox; the final result names the sandbox, and so must live progress.

    Retrying still follows Harbor's own exception, since that is what Harbor's retry rule matches.
    """
    reports = Reports()
    first, second = job._remaining_trial_configs
    out_of_memory = _stopped_sandbox(tmp_path / "first", "out_of_memory")
    evicted = _stopped_sandbox(tmp_path / "second", "evicted")

    async with _reporter(reports).job_scope()(job):
        await harbor.fire(TrialEvent.END, first, _result(error="ExecInterrupted", trial_dir=out_of_memory))
        await harbor.fire(TrialEvent.END, second, _result(error="ExecInterrupted", trial_dir=evicted))
        oom, stopped = reports.last()

    assert (oom.phase, oom.error_type) == (TrialPhase.RETRYING, "SandboxOutOfMemory")
    assert oom.error == (
        "agent sandbox sbx-1 out_of_memory: the sandbox stopped: out_of_memory. "
        "Harbor then reported ExecInterrupted: ExecInterrupted: boom"
    )
    assert stopped.error_type == "SandboxTerminated"


@pytest.mark.parametrize("kind", ["", "  "], ids=["empty", "blank"])
async def test_an_error_without_a_type_is_reported_as_unknown_as_its_final_result_is(
    job: Job, harbor: Harbor, kind: str
) -> None:
    reports = Reports()
    first, _ = job._remaining_trial_configs

    async with _reporter(reports).job_scope()(job):
        await harbor.fire(TrialEvent.END, first, _result(error=kind))
        reported, _ = reports.last()

    assert reported.error_type == UNKNOWN_ERROR_TYPE


async def test_a_resumed_trial_whose_sandbox_stopped_reports_the_error_type_its_final_result_has(
    job: Job, tmp_path: Path
) -> None:
    reports = Reports()
    first, _ = job._remaining_trial_configs
    trial_dir = _stopped_sandbox(tmp_path / "first", "out_of_memory")
    job._existing_trial_results = [_result(error="ExecInterrupted", trial_name=first.trial_name, trial_dir=trial_dir)]
    job._remaining_trial_configs = []

    async with _reporter(reports).job_scope()(job):
        pass

    (resumed,) = reports.last()
    assert (resumed.phase, resumed.error_type) == (TrialPhase.ERRORED, "SandboxOutOfMemory")


async def test_an_error_only_a_step_recorded_is_not_retried_and_stays_errored(job: Job, harbor: Harbor) -> None:
    """Harbor retries on the trial's own exception; a multi-step trial's step-only error ends the trial."""
    reports = Reports()
    first, _ = job._remaining_trial_configs
    step_only = TrialResult.model_construct(
        trial_name=first.trial_name,
        trial_uri=Path("/no-trial").as_uri(),
        started_at=STARTED,
        finished_at=STARTED.replace(minute=5),
        exception_info=None,
        step_results=[StepResult.model_construct(exception_info=_error("RuntimeError"))],
        verifier_result=None,
    )

    async with _reporter(reports).job_scope()(job):
        for event in (TrialEvent.START, TrialEvent.AGENT_START, TrialEvent.VERIFICATION_START):
            await harbor.fire(event, first)
        await harbor.fire(TrialEvent.END, first, step_only)
        ended = reports.last()[0]

    settled = reports.last()[0]  # after the scope exits, which cancels whatever hadn't settled
    assert (ended.phase, ended.error_type, ended.finished_at) == (
        TrialPhase.ERRORED,
        "RuntimeError",
        STARTED.replace(minute=5),
    )
    assert (settled.phase, settled.finished_at) == (TrialPhase.ERRORED, STARTED.replace(minute=5))


async def test_a_cancelled_trial_stays_cancelled_when_its_attempt_ends(job: Job, harbor: Harbor) -> None:
    reports = Reports()
    first, _ = job._remaining_trial_configs

    async with _reporter(reports).job_scope()(job):
        await harbor.fire(TrialEvent.START, first)
        await harbor.fire(TrialEvent.CANCEL, first)
        await harbor.fire(TrialEvent.END, first, _result(error="CancelledError"))

    assert reports.last()[0].phase is TrialPhase.CANCELLED


async def test_trials_left_unsettled_when_the_job_stops_are_reported_cancelled(job: Job, harbor: Harbor) -> None:
    reports = Reports()
    first, _ = job._remaining_trial_configs

    with pytest.raises(RuntimeError, match="stopped"):
        async with _reporter(reports).job_scope()(job):
            await harbor.run(first)
            await harbor.fire(TrialEvent.START, job._remaining_trial_configs[1])
            raise RuntimeError("stopped")

    assert reports.phases() == [TrialPhase.SUCCEEDED, TrialPhase.CANCELLED]
    assert reports.last()[1].finished_at is not None


async def test_a_failed_or_slow_report_never_fails_the_trial(job: Job, harbor: Harbor) -> None:
    first, _ = job._remaining_trial_configs
    calls = 0

    async def failing(details: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        if calls % 2:
            raise RuntimeError("jobs unavailable")
        await asyncio.Event().wait()  # never answers

    reporter = TrialProgressReporter(failing, reward_key="reward", publish_timeout=0.01)

    async with reporter.job_scope()(job):
        await harbor.run(first)

    assert reporter.trials[0].phase is TrialPhase.SUCCEEDED
    assert calls == 6  # planned, started, agent, verifying, ended, then the unrun trial cancelled at exit


def test_reward_and_error_are_read_off_the_attempts_result() -> None:
    def result(rewards: dict[str, float | int] | None) -> TrialResult:
        return TrialResult.model_construct(verifier_result=VerifierResult(rewards=rewards))

    assert trial_reward(result({"reward": 1, "style": 0.2}), "reward") == 1.0
    # The configured key or nothing, as in the final evaluation: a lone differently named reward isn't guessed at.
    assert trial_reward(result({"accuracy": 0.25}), "reward") is None
    assert trial_reward(result({"accuracy": 0.25, "style": 1}), "reward") is None
    assert trial_reward(result({"reward": float("nan")}), "reward") is None

    step = StepResult.model_construct(exception_info=_error("StepError"))
    multi_step = TrialResult.model_construct(exception_info=None, step_results=[StepResult.model_construct(), step])

    assert trial_error(multi_step) == step.exception_info


async def test_a_job_with_many_trials_reports_their_counts_without_the_list(job: Job, harbor: Harbor) -> None:
    """An agent-evaluate job's status shows its trials finished, failed and total as each one moves."""
    reports = Reports()
    first, second = job._remaining_trial_configs
    reporter = TrialProgressReporter(reports, reward_key="reward", report_trials=False)

    async with reporter.job_scope()(job):
        await harbor.run(first, reward=1.0)
        await harbor.fire(TrialEvent.START, second)

    published = reports.published
    assert all(TRIALS_STATUS_KEY not in details for details in published)
    assert published[0][TRIAL_COUNTS_STATUS_KEY]["phases"] == {"pending": 2}
    assert published[-2][TRIAL_COUNTS_STATUS_KEY] == {
        "total": 2,
        "completed": 1,
        "phases": {"succeeded": 1, "starting": 1},
        "rewarded": 1,
        "reward": 1.0,
        "errors": {},
    }
    # The job stopped before the second trial ended.
    assert published[-1][TRIAL_COUNTS_STATUS_KEY]["phases"] == {"succeeded": 1, "cancelled": 1}


async def test_a_hook_returns_before_a_slow_report_is_written(job: Job, harbor: Harbor) -> None:
    """Harbor waits for each hook before the trial moves on, so a slow status write never holds up the trials."""
    first, _ = job._remaining_trial_configs
    release = asyncio.Event()
    written: list[dict[str, Any]] = []

    async def slow(details: dict[str, Any]) -> None:
        await release.wait()
        written.append(details)

    reporter = TrialProgressReporter(slow, reward_key="reward", report_trials=False)
    scope = reporter.job_scope()(job)
    await scope.__aenter__()

    await asyncio.wait_for(harbor.run(first), timeout=1)  # every hook returned while no write had finished

    assert written == []
    release.set()
    await scope.__aexit__(None, None, None)
    assert len(written) == 6  # planned, started, agent, verifying, ended, then the unrun trial cancelled at exit


async def test_the_last_report_is_written_before_the_scope_exits(job: Job, harbor: Harbor) -> None:
    """The job's final counts reach its status details even when every write is slow."""
    first, second = job._remaining_trial_configs
    written: list[dict[str, Any]] = []

    async def slow(details: dict[str, Any]) -> None:
        await asyncio.sleep(0.01)
        written.append(details)

    async with TrialProgressReporter(slow, reward_key="reward", report_trials=False).job_scope()(job):
        await harbor.run(first)
        await harbor.run(second, reward=0.0)

    assert written[-1][TRIAL_COUNTS_STATUS_KEY]["phases"] == {"succeeded": 2}
