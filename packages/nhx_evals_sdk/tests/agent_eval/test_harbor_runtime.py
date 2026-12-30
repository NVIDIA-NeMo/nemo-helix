# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import hashlib
import importlib
import json
import logging
import os
import shutil
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from unittest.mock import Mock

import pytest

pytest.importorskip("harbor", reason="Harbor tests require the optional harbor extra")

from harbor_fixtures import ErrorAwareQualityMetric, write_harbor_trial_result
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.metrics import AgentPhaseSuccessMetric
from nhx_evals_sdk.agent_eval.results import AgentEvalResult, AgentEvalSummary, RunMetadata
from nhx_evals_sdk.agent_eval.runtimes.harbor.mcp_servers import HarborMcpServer
from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import (
    HOST_ALIAS_JOB,
    NETWORK_RESTRICTED_JOB,
    HarborAgentTaskRunner,
    HarborEnvironmentConfig,
    HarborRewardMetric,
    HarborRuntimeConfig,
    HarborTasksetLoader,
    _build_native_job,
    build_trials_from_job_dir,
    discover_harbor_tasks,
    scoped_harbor_agent_import,
)
from nhx_evals_sdk.agent_eval.runtimes.harbor.setup_slots import MAX_CONCURRENT_SETUPS_ENV
from nhx_evals_sdk.agent_eval.runtimes.harbor.trial_adapter import (
    HARBOR_SPLIT_MARKER,
    _rewards_mapping,
    _trial_from_harbor_result,
)
from nhx_evals_sdk.agent_eval.tasks import (
    AgentEvalRunConfig,
    AgentEvalTask,
    SemanticReducer,
    SemanticView,
    ViewSignal,
    as_base_task,
)
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial, AgentEvalTrialStatus, RunnerInfo, TrialError
from nhx_evals_sdk.agent_eval.usage import RunUsage, TrialUsage, run_usage
from nhx_evals_sdk.metrics.protocol import CandidateOutput, DatasetRow, MetricInput
from nhx_evals_sdk.metrics.utils import metric_type_name
from nhx_evals_sdk.values.common import SecretRef
from nhx_evals_sdk.values.evidence import (
    ATIFTraceHandle,
    OTLPTraceHandle,
    final_agent_message,
    read_atif,
)
from pydantic import BaseModel, ValidationError

_HELLO_WORLD_DATASET = Path(__file__).resolve().parents[2] / "examples" / "harbor" / "hello_world_dataset"
_FIXTURES = Path(__file__).parent / "fixtures"
# A verbatim Harbor result.json from a real agent-timeout run, host paths scrubbed.
_HARBOR_ERROR_RESULT = _FIXTURES / "harbor_error_result.json"
_EXPECTED_MAX_TRACEBACK_CHARS = 8192
_MISSING = object()


@pytest.mark.asyncio
async def test_custom_environment_reaches_native_harbor_job(tmp_path, monkeypatch):
    captured = []

    async def create(job_config):
        captured.append(job_config)
        return _FakeJob()

    class EnvironmentJobConfig(_DriftConfig):
        environment: dict[str, Any]

    _stub_harbor(monkeypatch, create, job_config=EnvironmentJobConfig)
    environment = HarborEnvironmentConfig(
        import_path="custom.environment:Environment", kwargs={"use_server_proxy": True}
    )
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", environment=environment)
    _, run_job = _build_native_job(config, tmp_path / "dataset", None, env_templates={})
    await run_job()
    assert captured[0].environment == environment.model_dump()


def test_custom_environment_rejects_persisted_api_key():
    with pytest.raises(ValidationError, match="environment.kwargs"):
        HarborEnvironmentConfig(import_path="custom:Environment", kwargs={"api_key": "do-not-persist-this"})


@pytest.mark.parametrize("directory", ["omitted", "none", "path"])
def test_jobs_dir_is_optional_until_execution(directory, tmp_path):
    options = {} if directory == "omitted" else {"jobs_dir": None if directory == "none" else tmp_path}
    config = HarborRuntimeConfig.model_validate(options)
    assert config.jobs_dir == (tmp_path if directory == "path" else None)
    info = HarborAgentTaskRunner(config=config).runner_info()
    assert info.config["jobs_dir"] == (str(tmp_path) if directory == "path" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["runner", "convenience"])
async def test_missing_jobs_dir_fails_before_loading_or_running(entrypoint, tmp_path, monkeypatch):
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    config = HarborRuntimeConfig()
    dependencies = [
        (harbor_runtime, "_dataset_path_from_tasks"),
        (harbor_runtime.HarborTasksetLoader, "load"),
        (harbor_runtime, "_cache_stamp"),
        (harbor_runtime, "_build_native_job"),
    ]
    guards = []
    for owner, name in dependencies:
        guard = Mock(side_effect=AssertionError(f"unexpected {name}"))
        monkeypatch.setattr(owner, name, guard)
        guards.append(guard)
    with pytest.raises(ValueError, match="jobs_dir is required for local Harbor execution"):
        if entrypoint == "runner":
            await HarborAgentTaskRunner(config=config).run_tasks([])
        else:
            await harbor_runtime.run_harbor_eval(config, tmp_path / "missing-dataset")
    for guard in guards:
        guard.assert_not_called()


@pytest.mark.parametrize("helper", ["resolve", "cache", "build", "build_named"])
def test_native_helpers_require_jobs_dir(helper, tmp_path):
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    config = HarborRuntimeConfig()
    with pytest.raises(ValueError, match="jobs_dir is required for local Harbor execution"):
        if helper == "resolve":
            harbor_runtime._resolve_job_dir(config)
        elif helper == "cache":
            harbor_runtime._cache_stamp(config, tmp_path, [])
        else:
            harbor_runtime._build_native_job(
                config, tmp_path, None, job_name="named" if helper == "build_named" else None, env_templates={}
            )


@pytest.mark.asyncio
async def test_native_job_captures_validated_jobs_dir(tmp_path, monkeypatch):
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    jobs_dir = tmp_path / "jobs"
    config = HarborRuntimeConfig(jobs_dir=jobs_dir, agent_import_path="wrapper:Agent", agent_dir=tmp_path)
    captured = []

    async def create(job_config):
        captured.append(job_config)
        return _FakeJob()

    class StorageConfig(_DriftConfig):
        jobs_dir: Path

    _stub_harbor(monkeypatch, create, job_config=StorageConfig)
    exclusions = []

    @contextmanager
    def scoped_import(agent_dir, import_path, *, exclude):
        exclusions.append(exclude)
        yield import_path

    monkeypatch.setattr(harbor_runtime, "scoped_harbor_agent_import", scoped_import)
    _, run_job = _build_native_job(config, tmp_path / "dataset", None, job_name="named", env_templates={})
    config.jobs_dir = None
    await run_job()
    assert captured[0].jobs_dir == jobs_dir
    assert exclusions == [frozenset({jobs_dir.resolve()})]


class _BadFloat(float):
    def __float__(self) -> float:
        raise RuntimeError("must not be called")


class _BadStr(str):
    def __len__(self) -> int:
        raise RuntimeError("must not be called")


def _write_trial(
    job_dir: Path,
    trial_name: str,
    task_name: str,
    *,
    reward: float | None,
    exception: str | Mapping[str, object] | None = None,
) -> None:
    """Write one complete Harbor-valid trial result."""
    write_harbor_trial_result(
        job_dir / trial_name,
        task_name=task_name,
        rewards=None if reward is None else {"reward": reward},
        exception=exception,
    )


def _write_rewards_trial(job_dir: Path, trial_name: str, task_name: str, rewards: Mapping[str, float | int]) -> None:
    write_harbor_trial_result(job_dir / trial_name, task_name=task_name, rewards=rewards)


def _adapt_raw_trial(
    tmp_path: Path,
    *,
    rewards: Mapping[object, object] | None,
    exception_info: object | None = None,
    reward_key: str = "reward",
) -> AgentEvalTrial:
    """Exercise defensive normalization below the Harbor-valid file boundary."""
    trial_dir = tmp_path / "raw__trial"
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "verifier").mkdir()
    return _trial_from_harbor_result(
        trial_dir,
        {
            "task_name": "t",
            "trial_name": trial_dir.name,
            "verifier_result": None if rewards is None else {"rewards": rewards},
            "exception_info": exception_info,
        },
        reward_key=reward_key,
    )


@pytest.mark.parametrize(
    ("value", "expected", "reason"),
    [
        (1, 1.0, None),
        ("1.25", 1.25, None),
        (True, None, "boolean"),
        ("bad", None, "non_numeric"),
        (float("nan"), None, "non_finite"),
        (float("inf"), None, "non_finite"),
        (float("-inf"), None, "non_finite"),
    ],
)
def test_harbor_reward_parser_is_total_and_finite(value: object, expected: float | None, reason: str | None) -> None:
    parsed = _rewards_mapping({"verifier_result": {"rewards": {"score": value, "sibling": 2}}})

    assert parsed.values == ({"score": expected, "sibling": 2.0} if expected is not None else {"sibling": 2.0})
    assert parsed.rejected_by_key == ({} if reason is None else {"score": reason})
    assert parsed.rejected_entries == ()


def test_harbor_reward_parser_preserves_punctuation_and_redacts_bad_keys() -> None:
    parsed = _rewards_mapping(
        {
            "verifier_result": {
                "rewards": {
                    "criteria.legal": 1,
                    "": 2,
                    "bad\nkey": 3,
                    "x" * 256: 4,
                    "score.pass@2": 5,
                }
            }
        }
    )

    assert parsed.values == {"criteria.legal": 1.0}
    assert parsed.rejected_by_key == {}
    assert parsed.rejected_entries == ("invalid_key", "invalid_key", "invalid_key", "reserved_key")


def test_harbor_reward_parser_rejects_hostile_subclasses_without_losing_siblings() -> None:
    parsed = _rewards_mapping(
        {
            "verifier_result": {
                "rewards": {
                    "reward": 1.0,
                    "bad_value": _BadFloat(2.0),
                    _BadStr("bad_key"): 3.0,
                }
            }
        }
    )

    assert parsed.values == {"reward": 1.0}
    assert parsed.rejected_by_key == {"bad_value": "non_numeric"}
    assert parsed.rejected_entries == ("invalid_key",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "expected_value", "reason"),
    [
        pytest.param(_MISSING, 0.0, "absent", id="missing"),
        pytest.param(True, 0.0, "boolean", id="boolean"),
        pytest.param("1.25", 1.25, None, id="finite-numeric-string"),
        pytest.param("bad", 0.0, "non_numeric", id="non-numeric-string"),
        pytest.param(float("nan"), 0.0, "non_finite", id="nan"),
        pytest.param(float("inf"), 0.0, "non_finite", id="positive-infinity"),
        pytest.param(float("-inf"), 0.0, "non_finite", id="negative-infinity"),
    ],
)
async def test_primary_reward_matrix_survives_adaptation_and_metric_diagnostics(
    tmp_path: Path,
    raw: object,
    expected_value: float,
    reason: str | None,
) -> None:
    rewards: dict[object, object] = {"sibling": 0.5}
    if raw is not _MISSING:
        rewards["score"] = raw
    trial = _adapt_raw_trial(tmp_path, rewards=rewards, reward_key="score")
    assert trial.metadata["harbor_primary_reward_key"] == "score"
    result = await HarborRewardMetric(output_name="score", reward_keys=("score",)).compute_scores(
        MetricInput(row=DatasetRow(data={}), candidate=CandidateOutput(metadata=trial.metadata))
    )

    assert [(output.name, output.value) for output in result.outputs] == [("score", expected_value)]
    if reason is None:
        assert trial.metadata["reward_details"]["score"] == expected_value
        assert "score" not in trial.metadata["reward_rejections"]
        assert result.diagnostics == []
        assert trial.status is AgentEvalTrialStatus.COMPLETED
    else:
        expected_rejections = {} if raw is _MISSING else {"score": reason}
        assert trial.metadata["reward_rejections"] == expected_rejections
        assert [diagnostic.details for diagnostic in result.diagnostics] == [{"output": "score", "reason": reason}]
        assert trial.status is AgentEvalTrialStatus.PARTIAL


@pytest.mark.asyncio
async def test_harbor_valid_boolean_primary_remains_unusable_after_file_validation(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_rewards_trial(job_dir, "t__a", "t", {"score": 1.0, "sibling": 0.5})
    result_path = job_dir / "t__a" / "result.json"
    payload = json.loads(result_path.read_text())
    payload["verifier_result"]["rewards"]["score"] = True
    result_path.write_text(json.dumps(payload))
    task = AgentEvalTask(id="t", intent="t", inputs={"instruction": "t"}, metrics=[HarborRewardMetric()])

    trial = build_trials_from_job_dir(job_dir, [task], reward_key="score")[0]
    result = await HarborRewardMetric(output_name="score", reward_keys=("score",)).compute_scores(
        MetricInput(row=DatasetRow(data={}), candidate=CandidateOutput(metadata=trial.metadata))
    )

    assert trial.status is AgentEvalTrialStatus.PARTIAL
    assert trial.metadata["reward"] is None
    assert trial.metadata["reward_rejections"] == {"score": "boolean"}
    assert [(output.name, output.value) for output in result.outputs] == [("score", 0.0)]
    assert [diagnostic.details for diagnostic in result.diagnostics] == [{"output": "score", "reason": "boolean"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "expected_secondary", "reason"),
    [
        pytest.param(_MISSING, None, "absent", id="missing"),
        pytest.param(True, None, "boolean", id="boolean"),
        pytest.param("1.25", 1.25, None, id="finite-numeric-string"),
        pytest.param("bad", None, "non_numeric", id="non-numeric-string"),
        pytest.param(float("nan"), None, "non_finite", id="nan"),
        pytest.param(float("inf"), None, "non_finite", id="positive-infinity"),
        pytest.param(float("-inf"), None, "non_finite", id="negative-infinity"),
    ],
)
async def test_secondary_reward_matrix_survives_adaptation_and_metric_diagnostics(
    tmp_path: Path,
    raw: object,
    expected_secondary: float | None,
    reason: str | None,
) -> None:
    rewards: dict[object, object] = {"score": 1.0}
    if raw is not _MISSING:
        rewards["format_ok"] = raw
    trial = _adapt_raw_trial(tmp_path, rewards=rewards, reward_key="score")
    result = await HarborRewardMetric(output_name="score", reward_keys=("score", "format_ok")).compute_scores(
        MetricInput(row=DatasetRow(data={}), candidate=CandidateOutput(metadata=trial.metadata))
    )

    expected_outputs = [("score", 1.0)]
    if expected_secondary is not None:
        expected_outputs.append(("format_ok", expected_secondary))
    assert [(output.name, output.value) for output in result.outputs] == expected_outputs
    assert trial.status is AgentEvalTrialStatus.COMPLETED
    if reason is None:
        assert trial.metadata["reward_details"]["format_ok"] == expected_secondary
        assert "format_ok" not in trial.metadata["reward_rejections"]
        assert result.diagnostics == []
    else:
        expected_rejections = {} if raw is _MISSING else {"format_ok": reason}
        assert trial.metadata["reward_rejections"] == expected_rejections
        assert [diagnostic.details for diagnostic in result.diagnostics] == [{"output": "format_ok", "reason": reason}]


@pytest.mark.parametrize("reward_key", ["", "bad\tkey", "x" * 256, "score.pass@2"])
def test_harbor_runner_rejects_invalid_primary_before_running(tmp_path: Path, reward_key: str) -> None:
    with pytest.raises(ValueError, match="reward_key"):
        HarborAgentTaskRunner(job_dir=tmp_path, reward_key=reward_key)
    with pytest.raises(ValueError, match="reward_key"):
        build_trials_from_job_dir(tmp_path, [], reward_key=reward_key)


@pytest.mark.asyncio
async def test_harbor_runner_scores_through_agent_evaluator_and_adapts_legacy_payload(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    # Top-level aggregate result.json must be ignored (only */result.json are trials).
    (job_dir / "result.json").write_text(json.dumps({"stats": {}}))
    _write_trial(job_dir, "pass-task__aaa", "pass-task", reward=1.0)
    _write_trial(job_dir, "fail-task__bbb", "fail-task", reward=0.0, exception="NonZeroAgentExitCodeError")
    # A trial whose verifier emitted no reward at all (verifier_result=None).
    _write_trial(job_dir, "noreward-task__ccc", "noreward-task", reward=None)

    tasks = [
        AgentEvalTask(id="pass-task", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()]),
        AgentEvalTask(id="fail-task", intent="y", inputs={"instruction": "q"}, metrics=[HarborRewardMetric()]),
        AgentEvalTask(id="noreward-task", intent="z", inputs={"instruction": "r"}, metrics=[HarborRewardMetric()]),
    ]

    # Direct adaptation: reward stays metadata while usage is typed; exceptions remain scoreable.
    trials = {t.task_id: t for t in build_trials_from_job_dir(job_dir, tasks)}
    assert trials["pass-task"].status == AgentEvalTrialStatus.COMPLETED
    assert trials["pass-task"].metadata["reward"] == 1.0
    assert trials["pass-task"].measurements.prompt_tokens == 100
    assert trials["pass-task"].measurements.cost_usd == 0.25
    assert "prompt_tokens" not in trials["pass-task"].metadata
    assert "cost_usd" not in trials["pass-task"].metadata
    assert trials["pass-task"].evidence is not None
    assert trials["fail-task"].status == AgentEvalTrialStatus.PARTIAL
    assert trials["fail-task"].error is not None
    assert trials["fail-task"].error.type == "NonZeroAgentExitCodeError"
    # The typed field replaced the metadata stamp outright: one source of truth, no mirror to drift.
    assert "exception_type" not in trials["fail-task"].metadata
    # Missing reward: no explicit reward -> PARTIAL, metadata reward is None, scores as 0.0.
    assert trials["noreward-task"].status == AgentEvalTrialStatus.PARTIAL
    assert trials["noreward-task"].metadata["reward"] is None

    # run_job is awaited exactly once, then the job dir is adapted and scored end-to-end.
    calls = []
    runner = HarborAgentTaskRunner(job_dir=job_dir, run_job=lambda: _record(calls))
    result = await AgentEvaluator().run(tasks=tasks, target=runner, config=AgentEvalRunConfig())
    assert calls == ["ran"]

    rewards_by_task = {score.task_id: score.outputs[0].value for score in result.scores if score.outputs}
    assert rewards_by_task == {"pass-task": 1.0, "fail-task": 0.0, "noreward-task": 0.0}

    # ...and the summary carries Harbor's own trial-keyed shape, with no reconstruction needed.
    assert result.summary.error_trial_ids == {"NonZeroAgentExitCodeError": ["fail-task__bbb"]}
    assert result.summary.error_count == 1


async def _record(calls: list[str]) -> None:
    calls.append("ran")


def _reward_stats_from_summary(
    summary: AgentEvalSummary,
    *,
    metric_type: str = "harbor_reward",
    output_name: str = "reward",
) -> dict[str, dict[float, list[str]]]:
    """Rebuild Harbor's *own* ``reward_stats`` — ``{reward_key: {value: [trial_name, ...]}}``.

    Harbor builds it as ``reward_stats.setdefault(value, []).append(trial_result.trial_name)``: keyed
    by the raw numeric value, listing trial names. ``_trial_from_harbor_result`` stamps Harbor's
    ``trial_name`` straight onto ``AgentEvalTrial.id``, which is the ``trial_id`` each record now
    carries, so this reproduces Harbor's shape rather than approximating it.

    A ``None`` value is a trial that died before the verifier ran, and is skipped here — as is any
    non-numeric value, since Harbor keys ``reward_stats`` by the reward value itself.

    One caveat this does *not* reproduce: Harbor files a trial in ``reward_stats`` only when
    ``verifier_result.rewards`` exists, so a trial that crashed before the verifier ran appears in
    ``exception_stats`` alone. The SDK synthesises ``0.0`` for it (see ``HarborRewardMetric``), so it
    also lands in ``task_metric_values`` — ``gamma__a`` below is exactly that case. Reconciling the
    two is covered by a separate test, not this helper.
    """
    key = f"{metric_type}.{output_name}"
    stats: dict[str, dict[float, list[str]]] = {}
    for values_by_key in summary.task_metric_values.values():
        for record in values_by_key.get(key, []):
            if not isinstance(record.value, bool | int | float):
                continue
            stats.setdefault(output_name, {}).setdefault(float(record.value), []).append(record.trial_id)
    return stats


@pytest.mark.asyncio
async def test_harbor_reward_stats_is_derivable_from_summary_task_metric_values(tmp_path: Path) -> None:
    """The summary alone reproduces Harbor's ``reward_stats``, which the summary exists to enable.

    Harbor groups rewards by ``trial_name`` and keys them by the raw ``float | int``. Both were out of
    reach while values were bare numbers indexed by position; now that each record names its trial,
    A consumer can rebuild the real shape without re-walking ``result.scores``.

    ``exception_stats`` is now covered too, by
    :func:`test_harbor_exception_stats_is_read_straight_off_the_summary` below.
    """
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    # Two trials each for alpha (flaky) and beta (solved); one for gamma, whose verifier emitted
    # no reward at all -> PARTIAL trial that still scores 0.0.
    _write_trial(job_dir, "alpha__a", "alpha", reward=1.0)
    _write_trial(job_dir, "alpha__b", "alpha", reward=0.0)
    _write_trial(job_dir, "beta__a", "beta", reward=1.0)
    _write_trial(job_dir, "beta__b", "beta", reward=1.0)
    _write_trial(job_dir, "gamma__a", "gamma", reward=None)

    tasks = [
        AgentEvalTask(id=task_id, intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])
        for task_id in ("alpha", "beta", "gamma")
    ]
    runner = HarborAgentTaskRunner(job_dir=job_dir, run_job=lambda: _record([]))
    result = await AgentEvaluator().run(tasks=tasks, target=runner, config=AgentEvalRunConfig())

    recorded = {
        task_id: {key: [(a.trial_id, a.value) for a in records] for key, records in by_key.items()}
        for task_id, by_key in result.summary.task_metric_values.items()
    }
    assert recorded == {
        "alpha": {"harbor_reward.reward": [("alpha__a", 1.0), ("alpha__b", 0.0)]},
        "beta": {"harbor_reward.reward": [("beta__a", 1.0), ("beta__b", 1.0)]},
        "gamma": {"harbor_reward.reward": [("gamma__a", 0.0)]},
    }

    # Harbor's own shape: raw float keys, trial names in the lists.
    assert _reward_stats_from_summary(result.summary) == {
        "reward": {1.0: ["alpha__a", "beta__a", "beta__b"], 0.0: ["alpha__b", "gamma__a"]}
    }


@pytest.mark.asyncio
async def test_harbor_exception_stats_is_read_straight_off_the_summary(tmp_path: Path) -> None:
    """``summary.error_trial_ids`` *is* Harbor's ``exception_stats``, not an approximation.

    The proof is the absence of a helper. ``reward_stats`` needs ``_reward_stats_from_summary`` above
    to re-key task-major records into Harbor's shape; this needs nothing — the field is already
    ``{exception type: [trial_name, ...]}``, because Harbor's ``trial_name`` is ``AgentEvalTrial.id``.

    Two things this pins that a later refactor could plausibly "tidy" away:

    - ``beta__a`` errored *and* scored 1.0. It appears in the rollup **and** counts as a pass in
      ``task_metric_values`` — Harbor double-files it the same way, because its reward and exception
      branches are independent.
    - ``gamma__a`` is ``PARTIAL``, not ``FAILED`` (an errored Harbor trial stays scoreable). Filtering
      this rollup by status would drop exactly the trials it exists to name.
    """
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_trial(job_dir, "alpha__a", "alpha", reward=1.0)  # clean
    _write_trial(job_dir, "alpha__b", "alpha", reward=0.0, exception={"exception_type": "RuntimeError"})
    _write_trial(job_dir, "beta__a", "beta", reward=1.0, exception={"exception_type": "RuntimeError"})
    _write_trial(job_dir, "gamma__a", "gamma", reward=None, exception={"exception_type": "TimeoutError"})

    tasks = [
        AgentEvalTask(id=task_id, intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])
        for task_id in ("alpha", "beta", "gamma")
    ]
    runner = HarborAgentTaskRunner(job_dir=job_dir, run_job=lambda: _record([]))
    result = await AgentEvaluator().run(tasks=tasks, target=runner, config=AgentEvalRunConfig())

    assert result.summary.error_trial_ids == {
        "RuntimeError": ["alpha__b", "beta__a"],
        "TimeoutError": ["gamma__a"],
    }
    assert result.summary.error_count == 3

    # The errored-but-rewarded trial keeps its reward and its pass, exactly as Harbor reports it.
    assert _reward_stats_from_summary(result.summary)["reward"][1.0] == ["alpha__a", "beta__a"]
    by_trial = {t.id: t for t in result.trials}
    assert by_trial["beta__a"].status is AgentEvalTrialStatus.PARTIAL
    assert by_trial["gamma__a"].status is AgentEvalTrialStatus.PARTIAL


@pytest.mark.asyncio
async def test_errored_harbor_rewards_and_metric_owned_exclusions_are_independent(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_rewards_trial(job_dir, "t__a_success", "t", {"reward": 1.0, "format_ok": 1.0})
    _write_trial(job_dir, "t__b_runtime_reward", "t", reward=0.8, exception="RuntimeError")
    _write_trial(job_dir, "t__c_runtime_missing", "t", reward=None, exception="RuntimeError")
    _write_trial(job_dir, "t__d_timeout", "t", reward=0.6, exception="AgentTimeoutError")
    _write_trial(job_dir, "t__e_timeout", "t", reward=None, exception="AgentTimeoutError")
    task = AgentEvalTask(
        id="t",
        intent="test",
        inputs={"instruction": "test"},
        metrics=[HarborRewardMetric(), ErrorAwareQualityMetric()],
        views={
            "quality": SemanticView(
                reducer=SemanticReducer.MEAN,
                signals=[ViewSignal(metric="error_aware_quality", output="quality")],
            )
        },
    )

    result = await AgentEvaluator().run(tasks=[task], target=HarborAgentTaskRunner(job_dir=job_dir))

    assert all(trial.metadata["harbor_primary_reward_key"] == "reward" for trial in result.trials)

    assert [(trial.id, trial.status) for trial in result.trials] == [
        ("t__a_success", AgentEvalTrialStatus.COMPLETED),
        ("t__b_runtime_reward", AgentEvalTrialStatus.PARTIAL),
        ("t__c_runtime_missing", AgentEvalTrialStatus.PARTIAL),
        ("t__d_timeout", AgentEvalTrialStatus.COMPLETED),
        ("t__e_timeout", AgentEvalTrialStatus.COMPLETED),
    ]
    harbor_scores = [score for score in result.scores if score.metric_type == "harbor_reward"]
    assert [(score.trial_id, score.outputs[0].value) for score in harbor_scores] == [
        ("t__a_success", 1.0),
        ("t__b_runtime_reward", 0.8),
        ("t__c_runtime_missing", 0.0),
        ("t__d_timeout", 0.6),
        ("t__e_timeout", 0.0),
    ]
    missing_reward_score = next(score for score in harbor_scores if score.trial_id == "t__c_runtime_missing")
    assert {"output": "reward", "reason": "absent"} in [
        diagnostic.details for diagnostic in missing_reward_score.diagnostics
    ]
    assert result.summary.score("harbor_reward.reward").mean == pytest.approx(0.48)
    assert result.summary.metric_coverage["harbor_reward"]["format_ok"].model_dump() == {
        "total": 5,
        "scored": 1,
        "failed": 0,
        "missing": 4,
    }

    quality_scores = [score for score in result.scores if score.metric_type == "error_aware_quality"]
    assert [[output.value for output in score.outputs] for score in quality_scores] == [[1.0], [], [], [1.0], [1.0]]
    assert [
        diagnostic.details
        for score in quality_scores
        for diagnostic in score.diagnostics
        if diagnostic.details is not None
    ] == [
        {"output": "quality", "reason": "excluded_error_type"},
        {"output": "quality", "reason": "excluded_error_type"},
    ]
    assert result.summary.metric_coverage["error_aware_quality"]["quality"].model_dump() == {
        "total": 5,
        "scored": 3,
        "failed": 0,
        "missing": 2,
    }
    quality_view = result.summary.score("view.quality")
    assert (quality_view.count, quality_view.nan_count, quality_view.mean) == (3, 2, 1.0)
    assert result.summary.error_trial_ids == {
        "RuntimeError": ["t__b_runtime_reward", "t__c_runtime_missing"],
        "AgentTimeoutError": ["t__d_timeout", "t__e_timeout"],
    }
    assert result.summary.trial_count == 5


def test_reward_with_no_matching_reward_key_is_partial_and_warns(tmp_path: Path, caplog) -> None:
    # Verifier emitted a reward, but under a key we didn't ask for: no guessing —
    # the trial is treated as having no reward (None -> PARTIAL, scores 0.0) and warns.
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_trial(job_dir, "t__aaa", "t", reward=1.0)  # emitted under "reward"
    tasks = [AgentEvalTask(id="t", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])]

    with caplog.at_level(logging.WARNING):
        trials = build_trials_from_job_dir(job_dir, tasks, reward_key="missing")

    assert trials[0].metadata["reward"] is None
    assert trials[0].status == AgentEvalTrialStatus.PARTIAL
    assert "none matches reward_key" in caplog.text


def test_rejected_primary_is_distinguished_and_trial_metadata_is_sanitized(tmp_path: Path, caplog) -> None:
    with caplog.at_level(logging.WARNING):
        trial = _adapt_raw_trial(
            tmp_path,
            rewards={
                "score": True,
                "format_ok": "1",
                "shape_ok": "bad",
                "": 1,
                "derived.pass@2": 1,
            },
            reward_key="score",
        )

    assert trial.metadata["reward"] is None
    assert trial.metadata["reward_details"] == {"format_ok": 1.0}
    assert trial.metadata["reward_rejections"] == {"score": "boolean", "shape_ok": "non_numeric"}
    assert trial.metadata["reward_entry_rejections"] == ["invalid_key", "reserved_key"]
    assert "emitted but rejected as boolean" in caplog.text
    assert "derived.pass@2" not in repr(trial.metadata)


@pytest.mark.asyncio
async def test_harbor_runner_finalizes_sparse_outputs_per_task(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_rewards_trial(job_dir, "a__1", "A", {"score": 1, "format_ok": 1, "shape.ok": 0.5})
    _write_rewards_trial(job_dir, "a__2", "A", {"score": 0})
    _write_rewards_trial(job_dir, "b__1", "B", {"score": 1})

    view = SemanticView(
        reducer=SemanticReducer.MEAN,
        signals=[ViewSignal(metric="agent_phase_success", output="agent_phase_success")],
    )
    tasks = [
        AgentEvalTask(
            id="A",
            intent="A",
            inputs={"instruction": "a"},
            metrics=[HarborRewardMetric(), AgentPhaseSuccessMetric()],
            views={"agent_ok": view},
        ),
        AgentEvalTask(id="B", intent="B", inputs={"instruction": "b"}, metrics=[HarborRewardMetric()]),
    ]

    result = await AgentEvaluator().run(
        tasks=tasks,
        target=HarborAgentTaskRunner(job_dir=job_dir, reward_key="score"),
    )

    by_task = {task.id: task for task in result.tasks}
    a_metric = next(metric for metric in by_task["A"].metrics if metric_type_name(metric) == "harbor_reward")
    b_metric = next(metric for metric in by_task["B"].metrics if metric_type_name(metric) == "harbor_reward")
    assert [spec.name for spec in a_metric.output_spec()] == ["score", "format_ok", "shape.ok"]
    assert [spec.required for spec in a_metric.output_spec()] == [True, False, False]
    assert [spec.name for spec in b_metric.output_spec()] == ["score"]
    assert metric_type_name(by_task["A"].metrics[1]) == "agent_phase_success"
    assert by_task["A"].views == {"agent_ok": view}

    format_score = result.summary.score("harbor_reward.format_ok")
    shape_score = result.summary.score("harbor_reward.shape.ok")
    assert (format_score.count, format_score.nan_count, format_score.mean) == (1, 1, 1.0)
    assert (shape_score.count, shape_score.nan_count, shape_score.mean) == (1, 1, 0.5)
    assert result.summary.metric_coverage["harbor_reward"]["format_ok"].missing == 1
    assert result.summary.metric_coverage["harbor_reward"]["shape.ok"].missing == 1

    a_scores = [score for score in result.scores if score.task_id == "A" and score.metric_type == "harbor_reward"]
    assert [[output.name for output in score.outputs] for score in a_scores] == [
        ["score", "format_ok", "shape.ok"],
        ["score"],
    ]


@pytest.mark.asyncio
async def test_harbor_runner_retains_predeclared_secondary_when_every_trial_omits_it(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_rewards_trial(job_dir, "a__1", "A", {"score": 1})
    _write_rewards_trial(job_dir, "a__2", "A", {"score": 0})

    task = AgentEvalTask(
        id="A",
        intent="A",
        inputs={"instruction": "a"},
        metrics=[HarborRewardMetric(output_name="score", reward_keys=("score", "format_ok"))],
        views={
            "format_quality": SemanticView(
                reducer=SemanticReducer.MEAN,
                signals=[ViewSignal(metric="harbor_reward", output="format_ok")],
            )
        },
    )

    result = await AgentEvaluator().run(
        tasks=[task],
        target=HarborAgentTaskRunner(job_dir=job_dir, reward_key="score"),
    )

    output_specs = result.tasks[0].metrics[0].output_spec()
    assert [(spec.name, spec.required) for spec in output_specs] == [("score", True), ("format_ok", False)]

    format_score = result.summary.score("harbor_reward.format_ok")
    assert (format_score.count, format_score.nan_count, format_score.mean) == (0, 2, None)
    assert result.summary.metric_coverage["harbor_reward"]["format_ok"].model_dump() == {
        "total": 2,
        "scored": 0,
        "failed": 0,
        "missing": 2,
    }

    format_view = result.summary.score("view.format_quality")
    assert (format_view.count, format_view.nan_count, format_view.mean) == (0, 2, None)
    for k in (1, 2):
        pass_score = result.summary.score(f"harbor_reward.format_ok.pass@{k}")
        assert (pass_score.count, pass_score.nan_count, pass_score.mean) == (0, 1, None)


def test_harbor_scoring_task_output_order_is_attempt_order_independent(tmp_path: Path) -> None:
    runner = HarborAgentTaskRunner(job_dir=tmp_path, reward_key="score")
    task = AgentEvalTask(id="A", intent="A", inputs={"instruction": "a"}, metrics=[HarborRewardMetric()])
    trials = [
        AgentEvalTrial(
            id="a2",
            task_id="A",
            status=AgentEvalTrialStatus.PARTIAL,
            output=None,
            metadata={"reward_details": {"z": 1.0}, "reward_rejections": {"a": "boolean"}},
        ),
        AgentEvalTrial(
            id="a1",
            task_id="A",
            status=AgentEvalTrialStatus.PARTIAL,
            output=None,
            metadata={"reward_details": {"middle": 1.0}},
        ),
    ]

    forward = runner.scoring_metrics(task, trials)[0].output_spec()
    reverse = runner.scoring_metrics(task, list(reversed(trials)))[0].output_spec()

    assert [spec.name for spec in forward] == ["score", "a", "middle", "z"]
    assert [spec.name for spec in reverse] == ["score", "a", "middle", "z"]


def test_task_discovery_and_taskset_loader_over_bundled_dataset() -> None:
    # Discovery reads the bundled hello-world dataset directory the same way Harbor
    # does: id comes from [task] name, and each task is scored by a reward metric.
    tasks = discover_harbor_tasks(_HELLO_WORLD_DATASET)
    assert {task.id for task in tasks} == {"harbor/hello-world"}
    by_id = {task.id: task for task in tasks}
    task = by_id["harbor/hello-world"]
    # `intent` is the human-facing task name (metadata), NOT the instruction; the instruction the
    # agent acts on comes from instruction.md and lives in inputs["instruction"].
    assert task.intent == "harbor/hello-world"
    assert task.inputs["instruction"] == 'Create a file called hello.txt with "Hello, world!" as the content.'
    assert [metric_type_name(metric) for metric in task.metrics] == ["harbor_reward"]
    # The dataset dir and task dir are stamped on the task so a native runner can
    # recover them without a separate dataset_path argument.
    assert task.metadata["harbor_dataset_path"] == str(_HELLO_WORLD_DATASET)
    assert task.metadata["harbor_task_dir"] == str(_HELLO_WORLD_DATASET / "hello-world")

    # The loader wraps discovery as an AgentEvalTaskset and honors `limit`.
    loader = HarborTasksetLoader(_HELLO_WORLD_DATASET)
    assert loader.name == "harbor"
    taskset = loader.load()
    assert {t.id for t in taskset.tasks} == {"harbor/hello-world"}
    assert taskset.metadata["harbor_dataset_path"] == str(_HELLO_WORLD_DATASET)
    # A limit at/above the task count is a no-op (an empty taskset is invalid).
    assert {t.id for t in loader.load(limit=5).tasks} == {"harbor/hello-world"}


def test_harbor_folder_names_prefer_task_directories() -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _harbor_folder_names

    tasks = discover_harbor_tasks(_HELLO_WORLD_DATASET)
    assert set(_harbor_folder_names(tasks) or []) == {"hello-world"}
    assert _harbor_folder_names([AgentEvalTask(id="x", intent="x", inputs={}, metrics=[])]) is None


def test_discovery_fails_loudly_on_malformed_task(tmp_path: Path) -> None:
    # A malformed task.toml raises a clear, path-named error rather than crashing
    # cryptically or silently dropping the task (which would shrink eval coverage).
    task_dir = tmp_path / "bad-task"
    task_dir.mkdir()
    (task_dir / "task.toml").write_text('[task]\nname = "oops')  # unterminated string
    with pytest.raises(ValueError, match=r"malformed Harbor task config at .*bad-task"):
        discover_harbor_tasks(tmp_path)


def test_runtime_config_defaults_and_runner_requires_a_source() -> None:
    # Config holds only plain fields (importing the module never needs harbor).
    config = HarborRuntimeConfig(jobs_dir=Path("/tmp/jobs"))
    assert config.agent_name == "oracle"
    assert config.reward_key == "reward"

    # A fully under-specified construction is rejected up front.
    with pytest.raises(ValueError):
        HarborAgentTaskRunner()

    # Native mode no longer needs dataset_path at construction; it is recovered from
    # the tasks at run time. Tasks without that metadata (and no override) fail loudly
    # when run (before Harbor is imported, so this needs no harbor install).
    runner = HarborAgentTaskRunner(config=config)
    with pytest.raises(ValueError):
        asyncio.run(runner.run_tasks([AgentEvalTask(id="t", intent="x", inputs={})]))


@pytest.mark.parametrize(
    ("key", "import_path", "hint"),
    [
        ("extra_env", None, "env_vars.*env_secrets"),
        ("model_name", "pkg:Agent", "agent_model_name"),
        ("logs_dir", None, "log directory"),
        ("cls", None, "factory class"),
        ("name", None, "agent_name"),
        ("import_path", "pkg:Agent", "agent_import_path"),
    ],
)
def test_agent_kwargs_cannot_repeat_factory_arguments(key: str, import_path: str | None, hint: str) -> None:
    with pytest.raises(ValidationError, match=rf"agent_kwargs\.{key}.*{hint}") as exc:
        HarborRuntimeConfig(agent_import_path=import_path, agent_kwargs={key: "private-value"})
    assert "private-value" not in str(exc.value)


@pytest.mark.parametrize("field", ["agent_import_path", "agent_name"])
def test_imported_agent_can_still_accept_a_name(field: str) -> None:
    config = HarborRuntimeConfig.model_validate({field: "pkg:Agent", "agent_kwargs": {"name": "reviewer"}})
    assert config.agent_kwargs["name"] == "reviewer"
    with pytest.raises(ValidationError, match=r"agent_kwargs\.import_path"):
        HarborRuntimeConfig.model_validate({field: "pkg:Agent", "agent_kwargs": {"import_path": "pkg:Other"}})


def test_acp_registry_shorthand_uses_the_named_agent_factory() -> None:
    with pytest.raises(ValidationError, match=r"agent_kwargs\.name"):
        HarborRuntimeConfig(agent_name="acp:example", agent_kwargs={"name": "override"})


def test_only_acp_shorthand_reserves_registry_spec() -> None:
    kwargs = {"registry_spec": "other"}
    with pytest.raises(ValidationError, match=r"agent_kwargs\.registry_spec.*acp:"):
        HarborRuntimeConfig(agent_name="acp:example", agent_kwargs=kwargs)

    assert HarborRuntimeConfig(agent_name="acp", agent_kwargs=kwargs).agent_kwargs == kwargs
    imported = HarborRuntimeConfig(agent_name="acp:example", agent_import_path="pkg:Agent", agent_kwargs=kwargs)
    assert imported.agent_kwargs == kwargs


def test_runtime_config_refuses_plaintext_credentials_in_agent_kwargs() -> None:
    """A credential in ``agent_kwargs`` is refused, because Harbor would persist it beyond reach.

    Harbor copies its ``JobConfig`` into the job dir's ``config.json`` and ``lock.json`` and into every
    trial's ``config.json``, ``lock.json``, ``result.json`` and agent run spec — six durable files from
    one run, one of which is the result file a user attaches to a bug report. Nothing downstream can
    redact them: Harbor needs the real value to construct the agent and compares the persisted config
    when resuming. So the value must not reach the config at all.
    """
    with pytest.raises(ValidationError, match=r"fabric_environment_env\.OPENAI_API_KEY"):
        HarborRuntimeConfig(
            jobs_dir=Path("/jobs"),
            agent_kwargs={"fabric_environment_env": {"OPENAI_API_KEY": "nvapi-not-a-real-key"}},
        )

    with pytest.raises(ValidationError, match="env_secrets"):
        HarborRuntimeConfig(jobs_dir=Path("/jobs"), agent_kwargs={"auth": {"token": "tok"}})


def test_runtime_config_refuses_an_issued_token_under_an_innocuous_key() -> None:
    """A key whose name says nothing still leaks, so the value is judged too.

    ``fabric_environment_env`` forwards a whole environment mapping, and the caller names those
    variables. Keying refusal solely off the variable name would let the identical leak through under
    ``MY_THING``, in the same six files.
    """
    with pytest.raises(ValidationError, match=r"fabric_environment_env\.MY_THING"):
        HarborRuntimeConfig(
            jobs_dir=Path("/jobs"),
            agent_kwargs={"fabric_environment_env": {"MY_THING": "nvapi-not-a-real-key"}},
        )

    with pytest.raises(ValidationError, match=r"headers\.Authorization"):
        HarborRuntimeConfig(
            jobs_dir=Path("/jobs"),
            agent_kwargs={"headers": {"Authorization": "Bearer sk-not-a-real-token"}},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "value"), [("api_key", "nvapi-not-a-real-key"), ("model_name", "other-model")])
async def test_run_refuses_invalid_agent_kwargs_injected_after_validation(tmp_path: Path, key: str, value: str) -> None:
    """Recheck credentials and factory collisions at launch because ``model_copy`` skips validators."""
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", job_name="j").model_copy(
        update={"agent_kwargs": {key: value}}
    )

    completed = tmp_path / "jobs" / "j" / "trial"
    completed.mkdir(parents=True)
    (completed / "result.json").write_text("{}", encoding="utf-8")
    _, run_job = _build_native_job(
        config.model_copy(update={"force_rerun": True}), tmp_path / "dataset", None, job_name="j", env_templates={}
    )

    with pytest.raises(ValueError, match=key):
        await run_job()

    # The guard runs before `force_rerun` clears the job dir: refusing must not cost completed trials.
    assert (completed / "result.json").exists()


async def test_run_refuses_environment_credentials_injected_after_validation(tmp_path: Path) -> None:
    """``environment.kwargs`` gets the same run-time guard: Harbor persists them just like ``agent_kwargs``."""
    environment = HarborEnvironmentConfig(import_path="custom:Environment")
    environment.kwargs["api_key"] = "nvapi-not-a-real-key"  # mutated after its validator ran
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", job_name="j").model_copy(
        update={"environment": environment, "force_rerun": True}
    )

    completed = tmp_path / "jobs" / "j" / "trial"
    completed.mkdir(parents=True)
    (completed / "result.json").write_text("{}", encoding="utf-8")
    _, run_job = _build_native_job(config, tmp_path / "dataset", None, job_name="j", env_templates={})

    with pytest.raises(ValueError, match="environment.kwargs"):
        await run_job()
    assert (completed / "result.json").exists()


def test_runtime_config_accepts_kwargs_that_only_look_credential_shaped() -> None:
    """Refusal is narrower than redaction: only a plaintext string can leak, so only one is refused.

    ``max_tokens`` matches the ``token`` marker and a ``${NAME}`` template sits under a credential key
    by design. Redacting either costs nothing; refusing either would reject a legitimate run — the
    template case doubly so, since templates are what a refused caller is told to use.
    """
    config = HarborRuntimeConfig(
        jobs_dir=Path("/jobs"),
        agent_kwargs={
            "max_tokens": 4096,
            "env": {"OPENAI_API_KEY": "${OPENAI_API_KEY}"},
            "api_key": None,
            # An issued-token prefix counts only on a value long enough to be one.
            "fabric_package": "nemo-fabric[codex]",
            "model": "sk-tiny",
            # A marker must stand as a word in the path, so a tokenizer is not a token.
            "tokenizer": "o200k_base",
        },
    )

    assert config.agent_kwargs["max_tokens"] == 4096


def _cached_task(dataset_path: Path, task_dir: Path, task_id: str = "t") -> AgentEvalTask:
    """A task whose dataset and on-disk directory the cache stamp can resolve."""
    return AgentEvalTask(
        id=task_id,
        intent="x",
        inputs={"instruction": "x"},
        metrics=[HarborRewardMetric()],
        metadata={"harbor_dataset_path": str(dataset_path), "harbor_task_dir": str(task_dir)},
    )


def _seed_cached_job(tmp_path: Path, *, task_id: str = "t") -> tuple[HarborRuntimeConfig, Path, AgentEvalTask]:
    """A complete job dir plus the config/task that produced it, stamped as a real run would."""
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _cache_stamp, _write_cache_stamp

    dataset_path = tmp_path / "dataset"
    task_dir = dataset_path / task_id
    task_dir.mkdir(parents=True)
    (task_dir / "task.toml").write_text(f'[task]\nname = "{task_id}"\n')

    # jobs_dir deliberately nested under the dataset dir: the digest must exclude it,
    # or it would hash its own growing results tree and never stabilize.
    jobs_dir = dataset_path / "jobs"
    job_dir = jobs_dir / "cached-job"
    job_dir.mkdir(parents=True)
    _write_trial(job_dir, f"{task_id}__aaa", task_id, reward=1.0)

    config = HarborRuntimeConfig(jobs_dir=jobs_dir, job_name="cached-job")
    task = _cached_task(dataset_path, task_dir, task_id)
    _write_cache_stamp(job_dir, _cache_stamp(config, dataset_path, [task]))
    return config, job_dir, task


@pytest.mark.asyncio
async def test_metric_selection_changes_cached_scoring_but_not_execution_cache_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _cache_stamp

    config, _job_dir, task = _seed_cached_job(tmp_path)
    dataset_path = Path(str(task.metadata["harbor_dataset_path"]))
    with_quality = task.model_copy(update={"metrics": [HarborRewardMetric(), ErrorAwareQualityMetric()]})
    run_calls: list[bool] = []
    _spy_on_run_job(monkeypatch, run_calls)

    without_result = await AgentEvaluator().run(tasks=[task], target=HarborAgentTaskRunner(config=config))
    with_result = await AgentEvaluator().run(tasks=[with_quality], target=HarborAgentTaskRunner(config=config))

    assert _cache_stamp(config, dataset_path, [task]) == _cache_stamp(config, dataset_path, [with_quality])
    assert run_calls == []
    assert [trial.id for trial in without_result.trials] == [trial.id for trial in with_result.trials]
    without_descriptors = without_result.tasks[0].model_dump(mode="json")["metrics"]
    with_descriptors = with_result.tasks[0].model_dump(mode="json")["metrics"]
    assert [descriptor["type"] for descriptor in without_descriptors] == ["harbor_reward"]
    assert [descriptor["type"] for descriptor in with_descriptors] == ["harbor_reward", "error_aware_quality"]
    assert with_descriptors[0] == without_descriptors[0]
    assert with_descriptors[1]["outputs"] == [
        {"name": "quality", "description": None, "value_schema": "ContinuousScore", "required": False}
    ]
    assert [score.metric_type for score in without_result.scores] == ["harbor_reward"]
    assert [score.metric_type for score in with_result.scores] == ["harbor_reward", "error_aware_quality"]
    assert [(output.name, output.value) for output in with_result.scores[1].outputs] == [("quality", 1.0)]


@pytest.mark.asyncio
async def test_native_runner_uses_job_dir_as_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A native run whose job_dir covers every requested task AND carries a matching
    # cache stamp is re-adapted, not re-run. Adaptation still imports Harbor lazily
    # to validate the persisted result against Harbor's own schema.
    config, _job_dir, task = _seed_cached_job(tmp_path)
    run_calls: list[bool] = []
    _spy_on_run_job(monkeypatch, run_calls)
    trials = await HarborAgentTaskRunner(config=config).run_tasks([task])

    assert [trial.task_id for trial in trials] == ["t"]
    assert trials[0].metadata["reward"] == 1.0
    assert run_calls == []


@pytest.mark.asyncio
async def test_cached_trials_finalize_sparse_reward_outputs(tmp_path: Path) -> None:
    config, job_dir, task = _seed_cached_job(tmp_path)
    _write_rewards_trial(job_dir, "t__aaa", "t", {"reward": 1.0, "format_ok": 1.0})

    result = await AgentEvaluator().run(tasks=[task], target=HarborAgentTaskRunner(config=config))

    metric = result.tasks[0].metrics[0]
    assert [spec.name for spec in metric.output_spec()] == ["reward", "format_ok"]
    assert [(output.name, output.value) for output in result.scores[0].outputs] == [
        ("reward", 1.0),
        ("format_ok", 1.0),
    ]


def _stamp_for(config: HarborRuntimeConfig, task: AgentEvalTask, job_dir: Path) -> None:
    """Stamp ``job_dir`` as though ``config`` had just produced it."""
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _cache_stamp, _write_cache_stamp

    dataset_path = Path(str(task.metadata["harbor_dataset_path"]))
    _write_cache_stamp(job_dir, _cache_stamp(config, dataset_path, [task]))


def _spy_on_run_job(monkeypatch: pytest.MonkeyPatch, calls: list[bool]) -> None:
    """Replace the native job build so run_tasks is observable without Harbor.

    Records whether the run was attempted and what force_rerun it was built with.
    """
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    def fake(config, _dataset_path, _task_names, *, job_name=None, force_rerun=None, env_templates, job_scopes=()):
        async def run_job() -> None:
            calls.append(bool(force_rerun))

        return config.jobs_dir / (job_name or "job"), run_job

    monkeypatch.setattr(harbor_runtime, "_build_native_job", fake)


@pytest.mark.asyncio
async def test_unstamped_job_dir_is_not_trusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A complete job dir with no stamp predates this check, or was written by plain
    # Harbor. Re-running is the safe reading.
    config, job_dir, task = _seed_cached_job(tmp_path)
    (job_dir / ".nemo-eval-harbor-cache.json").unlink()
    calls: list[bool] = []
    _spy_on_run_job(monkeypatch, calls)

    await HarborAgentTaskRunner(config=config).run_tasks([task])

    assert calls == [True], "an unstamped dir must be re-run, and discarded rather than resumed"


@pytest.mark.asyncio
async def test_changed_inputs_discard_the_job_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A stamp mismatch means the surviving results were produced by different
    # inputs, so they must be deleted rather than resumed onto.
    config, _job_dir, task = _seed_cached_job(tmp_path)
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "wrapper.py").write_text("x = 1\n")
    config = config.model_copy(update={"agent_import_path": "wrapper:Agent", "agent_dir": agent_dir})
    calls: list[bool] = []
    _spy_on_run_job(monkeypatch, calls)

    await HarborAgentTaskRunner(config=config).run_tasks([task])

    assert calls == [True], "changed inputs must discard, not resume"


@pytest.mark.asyncio
async def test_under_covered_job_resumes_with_agent_dir_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression test. This used to discard unconditionally: the scoped
    # import path carried a fresh uuid per run, so Harbor's JobConfig never matched
    # and it raised FileExistsError instead of resuming. Now the path is
    # content-addressed, so an unchanged agent resumes and keeps completed Docker
    # work — the same as the agent_dir-unset case below.
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "wrapper.py").write_text("x = 1\n")
    config, job_dir, task = _seed_cached_job(tmp_path)
    config = config.model_copy(update={"agent_import_path": "wrapper:Agent", "agent_dir": agent_dir, "n_attempts": 2})
    _stamp_for(config, task, job_dir)  # stamp matches; only coverage is short
    calls: list[bool] = []
    _spy_on_run_job(monkeypatch, calls)

    await HarborAgentTaskRunner(config=config).run_tasks([task])

    assert calls == [False], "an unchanged agent must resume, not discard completed trials"


@pytest.mark.asyncio
async def test_under_covered_job_resumes_when_harbor_can(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Inputs unchanged, some attempts missing, agent_dir unset — Harbor's
    # AgentConfig is deterministic, so it resumes per trial. Discarding would throw
    # away completed Docker work for nothing. The agent_dir-set case above now
    # behaves identically.
    config, job_dir, task = _seed_cached_job(tmp_path)
    config = config.model_copy(update={"n_attempts": 2})
    _stamp_for(config, task, job_dir)  # stamp matches the new config
    calls: list[bool] = []
    _spy_on_run_job(monkeypatch, calls)

    await HarborAgentTaskRunner(config=config).run_tasks([task])

    assert calls == [False], "a resumable miss must not delete completed trials"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation",
    [
        "agent",
        "agent_kwargs",
        "env_secrets",
        "env_vars",
        "mcp_servers",
        "skills",
        "skill_contents",
        "skill_name",
        "task",
        "option",
    ],
)
async def test_changed_inputs_invalidate_the_cache(tmp_path: Path, mutation: str) -> None:
    # Each of these changes what a run would produce, so the stamped dir must not be
    # served. Reaching run_job (and failing there) is the observable signal.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _cache_is_stale, _cache_stamp

    config, job_dir, task = _seed_cached_job(tmp_path)
    dataset_path = Path(str(task.metadata["harbor_dataset_path"]))

    if mutation == "agent":
        agent_dir = tmp_path / "agent"
        agent_dir.mkdir()
        (agent_dir / "wrapper.py").write_text("x = 1\n")
        config = config.model_copy(
            update={"agent_import_path": "wrapper:Agent", "agent_dir": agent_dir},
        )
    elif mutation == "agent_kwargs":
        config = config.model_copy(update={"agent_kwargs": {"fabric_telemetry": "relay"}})
    elif mutation == "env_secrets":
        config = config.model_copy(update={"env_secrets": {"OPENAI_API_KEY": SecretRef("openai-api-key")}})
    elif mutation == "env_vars":
        config = config.model_copy(update={"env_vars": {"AGENT_MODE": "fast"}})
    elif mutation == "mcp_servers":
        server = HarborMcpServer(name="docs", transport="streamable-http", url="https://mcp.example.com/mcp")
        config = config.model_copy(update={"mcp_servers": [server]})
    elif mutation in ("skills", "skill_contents"):
        skill = tmp_path / "skills" / "review"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("Review the diff.\n")
        config = config.model_copy(update={"skills": [tmp_path / "skills"]})
        if mutation == "skill_contents":
            # The same directory with other contents is another run.
            _stamp_for(config, task, job_dir)
            (skill / "SKILL.md").write_text("Review the diff twice.\n")
    elif mutation == "skill_name":
        # Harbor names a skill after its directory, so the same files under another name are another run.
        skill = tmp_path / "review"
        skill.mkdir()
        (skill / "SKILL.md").write_text("Review the diff.\n")
        _stamp_for(config.model_copy(update={"skills": [skill]}), task, job_dir)
        config = config.model_copy(update={"skills": [skill.rename(tmp_path / "audit")]})
    elif mutation == "task":
        (dataset_path / "t" / "task.toml").write_text('[task]\nname = "t"\nchanged = true\n')
    else:
        config = config.model_copy(update={"n_attempts": 2})

    assert _cache_is_stale(job_dir, _cache_stamp(config, dataset_path, [task])) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_shape", ["builtin", "installed_import_path", "agent_dir"])
async def test_agent_kwargs_and_env_reach_harbor_agent_config_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_shape: str
) -> None:
    """``agent_kwargs``, ``env_secrets`` and ``env_vars`` must land on Harbor's ``AgentConfig`` for every agent shape.

    Harbor merges ``AgentConfig.kwargs`` into the agent constructor and resolves ``AgentConfig.env``
    templates from the host environment for built-in and import-path agents alike, so a shape that
    dropped either would silently run the agent with its defaults or without its credential.
    """
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    agent_kwargs = {"fabric_adapter_id": "nvidia.fabric.codex", "fabric_harness_settings": {"turns": [1, 2]}}
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    agent_options: dict[str, object] = {
        "agent_kwargs": agent_kwargs,
        "env_secrets": {"OPENAI_API_KEY": SecretRef("my-workspace/openai-api-key")},
        "env_vars": {"FABRIC_LOG": "debug"},
    }
    if agent_shape == "installed_import_path":
        agent_options["agent_import_path"] = "mypkg.agent:WrappedAgent"
    elif agent_shape == "agent_dir":
        agent_dir = tmp_path / "agent"
        agent_dir.mkdir()
        (agent_dir / "harbor_wrapper.py").write_text("x = 1\n", encoding="utf-8")
        agent_options.update(agent_import_path="harbor_wrapper:WrappedAgent", agent_dir=agent_dir)
    config = HarborRuntimeConfig.model_validate({"jobs_dir": jobs_dir, "job_name": "kwargs-job", **agent_options})

    created: list[Any] = []

    class FakeJob(_HookableJob):
        @classmethod
        async def create(cls, job_config: Any) -> "FakeJob":
            created.append(job_config)
            return cls()

        async def run(self) -> None:
            return None

    monkeypatch.setattr(harbor_runtime, "_create_harbor_job", FakeJob.create)
    _, run_job = _build_native_job(
        config,
        tmp_path / "dataset",
        None,
        job_name="kwargs-job",
        env_templates={"OPENAI_API_KEY": "${MY_WORKSPACE_OPENAI_API_KEY}"},
    )
    await run_job()

    assert len(created) == 1
    (agent_config,) = created[0].agents
    assert agent_config.kwargs == agent_kwargs
    assert agent_config.env == {"OPENAI_API_KEY": "${MY_WORKSPACE_OPENAI_API_KEY}", "FABRIC_LOG": "debug"}
    if agent_shape == "builtin":
        assert agent_config.name == "oracle"
    else:
        assert agent_config.import_path is not None and agent_config.import_path.endswith(":WrappedAgent")


def test_run_mcp_servers_cannot_overwrite_agent_kwargs() -> None:
    server = HarborMcpServer(name="docs", url="https://mcp.example.com/sse")
    with pytest.raises(ValidationError, match=r"agent_kwargs\.mcp_servers"):
        HarborRuntimeConfig(agent_name="codex", mcp_servers=[server], agent_kwargs={"mcp_servers": []})


@pytest.mark.asyncio
async def test_only_selected_tasks_with_mcp_servers_conflict_with_agent_kwargs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    dataset = tmp_path / "dataset"
    _harbor_task(dataset, "plain")
    _harbor_task(dataset, "tools", '[[environment.mcp_servers]]\nname = "docs"\nurl = "https://mcp.example.com/sse"\n')
    config = HarborRuntimeConfig(
        jobs_dir=tmp_path / "jobs",
        job_name="kept",
        agent_import_path="custom:Agent",
        agent_kwargs={"mcp_servers": ["custom"]},
        force_rerun=True,
    )
    created: list[Any] = []

    async def create(job_config: Any) -> _FakeJob:
        created.append(job_config)
        return _FakeJob()

    monkeypatch.setattr(harbor_runtime, "_create_harbor_job", create)
    job_dir, run_job = _build_native_job(config, dataset, ["plain"], env_templates={})
    await run_job()
    assert created[0].agents[0].kwargs == {"mcp_servers": ["custom"]}

    job_dir.mkdir(parents=True, exist_ok=True)
    _, run_job = _build_native_job(config, dataset, None, env_templates={})
    with pytest.raises(ValueError, match=r"agent_kwargs\.mcp_servers.*tools"):
        await run_job()
    assert job_dir.is_dir()
    assert len(created) == 1


@pytest.mark.asyncio
async def test_mcp_servers_and_skills_reach_harbor_agent_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor is handed the run's MCP servers as given and its skill directories as absolute paths."""
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    (tmp_path / "skills" / "review").mkdir(parents=True)
    (tmp_path / "skills" / "review" / "SKILL.md").write_text("Review the diff.\n")
    monkeypatch.chdir(tmp_path)
    config = HarborRuntimeConfig.model_validate(
        {
            "jobs_dir": tmp_path / "jobs",
            "job_name": "skilled",
            "agent_name": "codex",
            "mcp_servers": [
                {"name": "docs", "transport": "http", "url": "https://mcp.example.com/mcp"},
                {"name": "files", "transport": "stdio", "command": "npx", "args": ["-y", "server-filesystem"]},
            ],
            # Relative: Harbor would read a relative path that doesn't exist as a GitHub repository.
            "skills": ["skills"],
        }
    )
    created: list[Any] = []

    class FakeJob(_HookableJob):
        @classmethod
        async def create(cls, job_config: Any) -> "FakeJob":
            created.append(job_config)
            return cls()

        async def run(self) -> None:
            return None

    monkeypatch.setattr(harbor_runtime, "_create_harbor_job", FakeJob.create)
    _, run_job = _build_native_job(config, tmp_path / "dataset", None, job_name="skilled", env_templates={})
    await run_job()

    (agent_config,) = created[0].agents
    assert [server.model_dump() for server in agent_config.mcp_servers] == [
        {
            "name": "docs",
            "transport": "streamable-http",
            "url": "https://mcp.example.com/mcp",
            "command": None,
            "args": [],
        },
        {"name": "files", "transport": "stdio", "url": None, "command": "npx", "args": ["-y", "server-filesystem"]},
    ]
    assert agent_config.skills == [str((tmp_path / "skills").resolve())]


@pytest.mark.asyncio
async def test_a_missing_skills_directory_refuses_the_run_before_it_deletes_anything(tmp_path: Path) -> None:
    job_dir = tmp_path / "jobs" / "kept"
    job_dir.mkdir(parents=True)
    config = HarborRuntimeConfig(
        jobs_dir=tmp_path / "jobs", job_name="kept", agent_name="codex", skills=[tmp_path / "absent"], force_rerun=True
    )
    _, run_job = _build_native_job(config, tmp_path / "dataset", None, job_name="kept", env_templates={})

    with pytest.raises(FileNotFoundError, match="skills directory"):
        await run_job()

    assert job_dir.is_dir()


def test_a_cache_stamp_from_before_mcp_servers_and_skills_still_matches_a_run_without_them(tmp_path: Path) -> None:
    """Adding the two fields must not cost every cached job dir a Docker re-run."""
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import CACHE_STAMP_FILENAME, _cache_is_stale, _cache_stamp

    config, job_dir, task = _seed_cached_job(tmp_path)
    dataset_path = Path(str(task.metadata["harbor_dataset_path"]))
    stamp_file = job_dir / CACHE_STAMP_FILENAME
    older = {
        key: value for key, value in json.loads(stamp_file.read_text()).items() if key not in ("mcp_servers", "skills")
    }
    stamp_file.write_text(json.dumps(older))

    assert _cache_is_stale(job_dir, _cache_stamp(config, dataset_path, [task])) is False


@pytest.mark.asyncio
async def test_the_job_scopes_hold_each_planned_job_while_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller can change a planned job's trials before any runs, and clean up after the last."""
    import contextlib

    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    events: list[str] = []

    class FakeJob(_HookableJob):
        @classmethod
        async def create(cls, job_config: Any) -> "FakeJob":
            events.append("create")
            return cls()

        async def run(self) -> None:
            events.append("run")

    def scope(name: str) -> Any:
        @contextlib.asynccontextmanager
        async def entering(job: Any) -> Any:
            assert isinstance(job, FakeJob)
            events.append(f"enter {name}")
            yield
            events.append(f"exit {name}")

        return entering

    monkeypatch.setattr(harbor_runtime, "_create_harbor_job", FakeJob.create)
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", job_name="scoped")
    _, run_job = _build_native_job(
        config, tmp_path / "dataset", None, job_name="scoped", env_templates={}, job_scopes=[scope("a"), scope("b")]
    )
    await run_job()

    assert events == ["create", "enter a", "enter b", "run", "exit b", "exit a"]


@pytest.mark.asyncio
async def test_cosmetic_options_do_not_evict_the_cache(tmp_path: Path) -> None:
    # Presentation and placement knobs change nothing about the results; evicting on
    # them would cost a full Docker re-run for nothing.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _cache_is_stale, _cache_stamp

    config, job_dir, task = _seed_cached_job(tmp_path)
    dataset_path = Path(str(task.metadata["harbor_dataset_path"]))
    relaxed = config.model_copy(update={"quiet": False, "n_concurrent_trials": 1, "reward_key": "other"})

    assert _cache_is_stale(job_dir, _cache_stamp(relaxed, dataset_path, [task])) is False


@pytest.mark.asyncio
async def test_task_subset_of_a_cached_run_still_hits(tmp_path: Path) -> None:
    # Stamping per task (not one job-wide hash) means evaluating a subset of a
    # previously cached job is still a hit.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import (
        _cache_is_stale,
        _cache_stamp,
        _write_cache_stamp,
    )

    config, job_dir, task_a = _seed_cached_job(tmp_path, task_id="t")
    dataset_path = Path(str(task_a.metadata["harbor_dataset_path"]))
    task_b_dir = dataset_path / "u"
    task_b_dir.mkdir()
    (task_b_dir / "task.toml").write_text('[task]\nname = "u"\n')
    task_b = _cached_task(dataset_path, task_b_dir, "u")

    _write_cache_stamp(job_dir, _cache_stamp(config, dataset_path, [task_a, task_b]))

    assert _cache_is_stale(job_dir, _cache_stamp(config, dataset_path, [task_a])) is False


def test_unfiltered_stamp_covers_whole_dataset_for_untyped_subset(tmp_path: Path) -> None:
    # A hand-built base task (no harbor_task_dir, so no task_names filter) makes
    # Harbor run the whole dataset. The discovered siblings are typed Harbor tasks;
    # merging them unchanged with the base request made _cache_stamp raise
    # "Cannot mix discovered Harbor tasks with plain AgentEvalTask objects" before Harbor started.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _cache_stamp, _stamp_coverage

    dataset_path = tmp_path / "dataset"
    for name in ("t", "u"):
        task_dir = dataset_path / name
        shutil.copytree(_HELLO_WORLD_DATASET / "hello-world", task_dir)
        config_path = task_dir / "task.toml"
        config_path.write_text(config_path.read_text().replace("harbor/hello-world", f"harbor/{name}"))
    requested = AgentEvalTask(id="harbor/t", intent="x", inputs={"instruction": "x"}, metrics=[HarborRewardMetric()])
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", job_name="cached-job")

    coverage = _stamp_coverage(dataset_path, [requested], None)
    stamp = _cache_stamp(config, dataset_path, coverage)

    assert [type(task) for task in coverage] == [AgentEvalTask, AgentEvalTask]
    assert set(stamp["tasks"]) == {"harbor/t", "harbor/u"}
    assert "<unresolved>" not in stamp["tasks"].values()


def test_unpinned_job_name_writes_no_stamp_and_reads_no_files(tmp_path: Path) -> None:
    # The default timestamped job name can never hit the cache, so the fingerprint
    # must not be computed at all — this is the path plugins/nemo-evals takes.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _resolve_job_dir

    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs")
    first = _resolve_job_dir(config)[1]

    assert config.job_name is None
    assert first.parent == tmp_path / "jobs"
    assert not list((tmp_path / "jobs").glob("**/.nemo-eval-harbor-cache.json"))


@pytest.mark.parametrize("job_name", ["..", "../outside", "/tmp/harbor-escape", "."])
def test_resolve_job_dir_rejects_paths_outside_jobs_dir(tmp_path: Path, job_name: str) -> None:
    # force_rerun shutil.rmtree's this path. A job_name that escapes jobs_dir would
    # delete arbitrary directories; Harbor's native evaluator already refuses that.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _resolve_job_dir

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    config = HarborRuntimeConfig(jobs_dir=jobs_dir, job_name=job_name)

    with pytest.raises(ValueError, match="strict descendant"):
        _resolve_job_dir(config)


def test_resolve_job_dir_accepts_a_nested_descendant(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _resolve_job_dir

    jobs_dir = tmp_path / "jobs"
    config = HarborRuntimeConfig(jobs_dir=jobs_dir, job_name="debug-rerun")

    name, job_dir = _resolve_job_dir(config)

    assert name == "debug-rerun"
    assert job_dir == (jobs_dir / "debug-rerun").resolve()
    assert job_dir.is_relative_to(jobs_dir.resolve())
    assert job_dir != jobs_dir.resolve()


def test_build_native_job_rejects_escaping_job_name_before_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # _build_native_job concatenates jobs_dir/job_name independently of _resolve_job_dir.
    # The containment check must live here too, or force_rerun still rmtree's the escape.
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "keep.txt"
    marker.write_text("do not delete", encoding="utf-8")

    rmtree_calls: list[Path] = []
    monkeypatch.setattr(
        "nhx_evals_sdk.agent_eval.runtimes.harbor.runtime.rmtree",
        lambda path, **kwargs: rmtree_calls.append(Path(path)),
    )

    config = HarborRuntimeConfig(jobs_dir=jobs_dir, job_name="../outside", force_rerun=True)
    with pytest.raises(ValueError, match="strict descendant"):
        _build_native_job(config, tmp_path / "dataset", None, job_name="../outside", force_rerun=True, env_templates={})

    assert rmtree_calls == []
    assert marker.read_text(encoding="utf-8") == "do not delete"


def test_cache_stamp_survives_harbors_stray_directory_sweep(tmp_path: Path) -> None:
    # Harbor rmtree's any *directory* in a job dir lacking result.json. The stamp must
    # therefore be a file, or it would be silently deleted on the next Harbor run.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import CACHE_STAMP_FILENAME

    _config, job_dir, _task = _seed_cached_job(tmp_path)
    stamp = job_dir / CACHE_STAMP_FILENAME

    assert stamp.is_file()
    assert not stamp.is_dir()


def test_cache_stamp_handles_a_missing_agent_dir(tmp_path: Path) -> None:
    # agent_dir is None for every built-in-agent caller (including nemo-evals).
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _cache_stamp

    config, _job_dir, task = _seed_cached_job(tmp_path)
    stamp = _cache_stamp(config, Path(str(task.metadata["harbor_dataset_path"])), [task])

    assert config.agent_dir is None
    assert stamp["agent"] == "<none>"


def test_unresolvable_task_dir_is_always_stale(tmp_path: Path) -> None:
    # A task we cannot locate on disk must never be silently omitted from the
    # fingerprint — that would be a stale-cache hole.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _cache_is_stale, _cache_stamp

    config, job_dir, _task = _seed_cached_job(tmp_path)
    orphan = AgentEvalTask(id="ghost", intent="x", inputs={"instruction": "x"}, metrics=[HarborRewardMetric()])
    stamp = _cache_stamp(config, tmp_path / "nonexistent-dataset", [orphan])

    assert stamp["tasks"]["ghost"] == "<unresolved>"
    assert _cache_is_stale(job_dir, stamp) is True


def test_multiple_attempts_map_to_one_trial_each(tmp_path: Path) -> None:
    # n_attempts > 1: Harbor writes one result.json per attempt, and each becomes a
    # distinct trial for the same task id (so the summary can aggregate over attempts).
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_trial(job_dir, "t__a1B2", "t", reward=1.0)
    _write_trial(job_dir, "t__Z9y8", "t", reward=0.0)
    tasks = [AgentEvalTask(id="t", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])]

    trials = build_trials_from_job_dir(job_dir, tasks)
    assert [trial.task_id for trial in trials] == ["t", "t"]
    assert [trial.id for trial in trials] == ["t__Z9y8", "t__a1B2"]
    assert all("harbor_attempt" not in trial.metadata for trial in trials)
    assert sorted(trial.metadata["reward"] for trial in trials) == [0.0, 1.0]


def test_cache_counts_harbor_valid_physical_attempts(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _all_tasks_cached

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    tasks = [AgentEvalTask(id="t", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])]

    # One completed attempt: enough for n_attempts=1, not for n_attempts=2.
    _write_trial(job_dir, "t__aaa", "t", reward=1.0)
    assert _all_tasks_cached(job_dir, tasks, n_attempts=1) is True
    assert _all_tasks_cached(job_dir, tasks, n_attempts=2) is False

    # Harbor considers a valid errored result complete, so it is the second attempt.
    _write_trial(job_dir, "t__bbb", "t", reward=0.0, exception="NonZeroAgentExitCodeError")
    assert _all_tasks_cached(job_dir, tasks, n_attempts=2) is True

    # Extra valid attempts do not invalidate already-satisfied coverage.
    _write_trial(job_dir, "t__ccc", "t", reward=1.0)
    assert _all_tasks_cached(job_dir, tasks, n_attempts=2) is True


def test_scoped_agent_import_makes_wrapper_importable_then_cleans_up(tmp_path: Path) -> None:
    # import_path without agent_dir is allowed (Harbor imports an installed module directly);
    # only a dangling agent_dir (no import_path) is rejected.
    HarborRuntimeConfig(jobs_dir=tmp_path, agent_import_path="mypkg.agent:WrappedAgent")
    with pytest.raises(ValidationError):
        HarborRuntimeConfig(jobs_dir=tmp_path, agent_dir=tmp_path)

    # Inside the scope the user's harbor_wrapper.py resolves under a synthetic package,
    # and the yielded path preserves the :attribute suffix Harbor imports.
    (tmp_path / "harbor_wrapper.py").write_text("class WrappedAgent:\n    value = 42\n")
    with scoped_harbor_agent_import(tmp_path, "harbor_wrapper:WrappedAgent") as scoped_import:
        module_name, _, attribute = scoped_import.partition(":")
        assert attribute == "WrappedAgent"
        module = importlib.import_module(module_name)
        assert module.WrappedAgent.value == 42
        package = module_name.rsplit(".", 1)[0]
        assert package in sys.modules

    # On exit the injected module and its synthetic package are gone from sys.modules.
    assert module_name not in sys.modules
    assert package not in sys.modules


def test_digest_ignores_an_exclusion_that_contains_the_whole_tree(tmp_path: Path) -> None:
    # jobs_dir sitting *above* the agent/task dir is a legitimate layout. Applying the
    # exclusion there would match every entry and yield an empty digest, silently
    # disabling invalidation for the entire directory.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _digest_directory

    work = tmp_path / "work"
    (work / "agent").mkdir(parents=True)
    (work / "agent" / "a.py").write_text("v1")

    before = _digest_directory(work / "agent", exclude=frozenset({work}))
    assert before != hashlib.sha256().hexdigest(), "an ancestor exclusion must not empty the digest"

    (work / "agent" / "a.py").write_text("v2-DIFFERENT")
    assert _digest_directory(work / "agent", exclude=frozenset({work})) != before


def test_digest_still_ignores_a_jobs_dir_nested_inside_the_tree(tmp_path: Path) -> None:
    # The case the exclusion actually exists for: results written under the hashed
    # tree must not make the fingerprint move on every run.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _digest_directory

    agent = tmp_path / "agent"
    (agent / "jobs").mkdir(parents=True)
    (agent / "a.py").write_text("src")
    (agent / "jobs" / "result.json").write_text("{}")

    before = _digest_directory(agent, exclude=frozenset({agent / "jobs"}))
    (agent / "jobs" / "result.json").write_text('{"more": "output"}')
    assert _digest_directory(agent, exclude=frozenset({agent / "jobs"})) == before


def test_task_dir_outside_the_active_dataset_is_rediscovered(tmp_path: Path) -> None:
    # `dataset_path` can be overridden on the runner, so a task stamped during
    # discovery under dataset A must not be fingerprinted when Harbor runs dataset B.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _task_dirs_for

    dataset_a, dataset_b = tmp_path / "dsA", tmp_path / "dsB"
    for dataset in (dataset_a, dataset_b):
        (dataset / "t").mkdir(parents=True)
        (dataset / "t" / "task.toml").write_text('[task]\nname = "t"\n')

    task = AgentEvalTask(
        id="t",
        intent="x",
        inputs={"instruction": "x"},
        metadata={"harbor_dataset_path": str(dataset_a), "harbor_task_dir": str(dataset_a / "t")},
    )

    resolved = _task_dirs_for(dataset_b, [task])["t"]
    assert resolved is not None
    assert resolved.resolve().is_relative_to(dataset_b.resolve()), "must fingerprint the dataset Harbor runs"


def test_vanished_task_dir_is_rediscovered(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _task_dirs_for

    dataset = tmp_path / "ds"
    (dataset / "t").mkdir(parents=True)
    (dataset / "t" / "task.toml").write_text('[task]\nname = "t"\n')
    task = AgentEvalTask(
        id="t",
        intent="x",
        inputs={"instruction": "x"},
        metadata={"harbor_task_dir": str(tmp_path / "gone" / "t")},
    )

    assert _task_dirs_for(dataset, [task])["t"] == dataset / "t"


def test_symlink_loop_degrades_the_stamp_instead_of_killing_the_run(tmp_path: Path) -> None:
    """A loop under a task dir must not take down a run over a best-effort fingerprint.

    Deliberately a *loop*, not a dangling or vanished link. On CPython 3.12 — the
    floor this package targets — `Path.resolve()` translates `ELOOP` into
    ``RuntimeError``, which is **not** an ``OSError``, so catching only ``OSError``
    leaves this crashing. It also raises deterministically rather than as a race, so
    the failure is reproducible rather than occasional.

    What this pins is :func:`_safe_resolve`'s exception set. The loop is reached
    through :func:`_digest_directory`'s walk, which already routes every path through
    ``_safe_resolve``. It does **not** exercise ``_cache_stamp``'s own resolve calls:
    ``_task_dirs_for`` filters candidates with ``is_dir()``, which returns ``False``
    for a loop, so a looping path never reaches them. Those calls use
    ``_safe_resolve`` for consistency, not because a live crash was demonstrated.
    """
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import HarborRuntimeConfig, _cache_stamp, _safe_resolve

    dataset = tmp_path / "ds"
    task_dir = dataset / "t"
    task_dir.mkdir(parents=True)
    (task_dir / "task.toml").write_text('[task]\nname = "t"\n')
    loop = task_dir / "loop"
    loop.symlink_to(loop)

    # Pin the premise: if this stops raising, the guard below is no longer load-bearing.
    # From 3.13 `resolve()` returns the path for a loop instead of raising.
    if sys.version_info < (3, 13):
        with pytest.raises(RuntimeError):
            loop.resolve()
    assert _safe_resolve(loop) == loop.absolute(), "_safe_resolve must swallow the loop, not just OSError"

    task = AgentEvalTask(
        id="t",
        intent="x",
        inputs={"instruction": "x"},
        metadata={"harbor_task_dir": str(task_dir)},
    )
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", job_name="pinned")

    stamp = _cache_stamp(config, dataset, [task])

    assert set(stamp["tasks"]) == {"t"}, "the task must still be fingerprinted, not dropped"


@pytest.mark.asyncio
async def test_inputs_changing_mid_run_leaves_the_job_unstamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # If the candidate is edited while Harbor is running, the results came from the
    # OLD sources. Stamping the new fingerprint onto them would let a later run serve
    # them as if they matched — so the job dir is deliberately left unstamped.
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    config, job_dir, task = _seed_cached_job(tmp_path)
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "wrapper.py").write_text("v1\n")
    config = config.model_copy(update={"agent_import_path": "wrapper:Agent", "agent_dir": agent_dir})
    (job_dir / harbor_runtime.CACHE_STAMP_FILENAME).unlink()

    def fake(cfg, _dataset_path, _task_names, *, job_name=None, force_rerun=None, env_templates, job_scopes=()):
        async def run_job() -> None:
            (agent_dir / "wrapper.py").write_text("v2-EDITED-MID-RUN\n")

        return cfg.jobs_dir / (job_name or "job"), run_job

    monkeypatch.setattr(harbor_runtime, "_build_native_job", fake)

    await HarborAgentTaskRunner(config=config).run_tasks([task])

    assert not (job_dir / harbor_runtime.CACHE_STAMP_FILENAME).exists(), (
        "results produced from pre-edit sources must not be stamped with the post-edit fingerprint"
    )


def test_digest_is_injective_over_separator_bearing_contents(tmp_path: Path) -> None:
    """Distinct trees must never share a digest, even when contents embed the framing.

    A collision here fails CLOSED - the digest matches, so stale results are served.
    The historical bug was concatenating ``name \\0 content \\0`` with no length
    framing: because file *contents* may contain NUL, ``{a: b"", b: b"Z"}`` and
    ``{a: b"\\0b\\0Z"}`` produced an identical byte stream.

    Rather than pin one hand-built pair to one encoding, this asserts the property:
    every tree below is structurally different, so every digest must differ. The
    contents are chosen to embed the separators an unframed encoding would rely on.
    """
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _digest_directory

    trees: dict[str, dict[str, bytes]] = {
        "two_files_empty_then_z": {"a": b"", "b": b"Z"},
        "one_file_absorbing_nul": {"a": b"\0b\0Z"},
        "one_file_absorbing_nul_and_mode": {"a": b"\0b\0-\0Z"},
        "three_files": {"a": b"", "b": b"", "c": b"Z"},
        "two_files_swapped": {"a": b"Z", "b": b""},
        "one_file_named_b": {"b": b"Z"},
    }

    digests: dict[str, str] = {}
    for name, files in trees.items():
        root = tmp_path / name
        root.mkdir()
        for filename, content in files.items():
            (root / filename).write_bytes(content)
        digests[name] = _digest_directory(root)

    collisions = {
        (left, right) for left in digests for right in digests if left < right and digests[left] == digests[right]
    }
    assert not collisions, f"distinct trees produced identical digests: {sorted(collisions)}"


def test_digest_tracks_the_execute_bit(tmp_path: Path) -> None:
    # Harbor discovers and runs tests/test.sh; flipping +x changes what happens
    # without changing a single byte of content.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _digest_directory

    task = tmp_path / "task"
    task.mkdir()
    script = task / "test.sh"
    script.write_text("#!/bin/sh\necho hi\n")

    script.chmod(0o644)
    non_executable = _digest_directory(task)
    script.chmod(0o755)
    assert _digest_directory(task) != non_executable, "+x must invalidate"


def test_digest_ignores_read_write_permission_noise(tmp_path: Path) -> None:
    # Only the execute bit is tracked, mirroring git: umask differences between two
    # checkouts of the same sources must not evict a usable cache.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _digest_directory

    task = tmp_path / "task"
    task.mkdir()
    source = task / "a.py"
    source.write_text("x = 1\n")

    source.chmod(0o644)
    before = _digest_directory(task)
    source.chmod(0o600)
    assert _digest_directory(task) == before


def test_digest_covers_vendored_dependencies_but_not_the_environment(tmp_path: Path) -> None:
    # node_modules ships with the agent and changes what it does, so it counts.
    # .venv is environment the Harbor wrapper never uploads, so it does not.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _digest_directory

    agent = tmp_path / "agent"
    (agent / "node_modules" / "lib").mkdir(parents=True)
    (agent / ".venv").mkdir()
    (agent / "main.js").write_text("x")
    (agent / "node_modules" / "lib" / "index.js").write_text("v1")
    (agent / ".venv" / "marker").write_text("1")

    before = _digest_directory(agent)
    (agent / "node_modules" / "lib" / "index.js").write_text("v2-DIFFERENT")
    assert _digest_directory(agent) != before, "a vendored dependency change must invalidate"

    after_dep = _digest_directory(agent)
    (agent / ".venv" / "marker").write_text("2")
    assert _digest_directory(agent) == after_dep, ".venv churn must not evict the cache"


def test_digest_survives_a_dangling_symlink(tmp_path: Path) -> None:
    # A link whose *target* is missing: is_dir()/is_file() are both False, so it is
    # recorded as a marker. (readlink still succeeds here - see the test below for
    # the case where readlink itself fails.)
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _digest_directory

    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "real.py").write_text("x")
    (agent / "dangling").symlink_to(tmp_path / "does-not-exist")

    assert _digest_directory(agent)  # no raise


def test_digest_distinguishes_a_file_from_a_directory_of_the_same_name(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _digest_directory

    as_file = tmp_path / "as_file"
    as_file.mkdir()
    (as_file / "thing").write_text("")

    as_dir = tmp_path / "as_dir"
    as_dir.mkdir()
    (as_dir / "thing").mkdir()

    assert _digest_directory(as_file) != _digest_directory(as_dir)


def test_digest_survives_readlink_failing_mid_walk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The link itself disappearing between is_symlink() and readlink is a real race
    # against any process cleaning up the tree. It must degrade to a marker rather
    # than raise out of run_tasks and kill an otherwise-good evaluation.
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _digest_directory

    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "real.py").write_text("x")
    (agent / "link").symlink_to(agent / "real.py")

    def exploding_readlink(*_args: object, **_kwargs: object) -> str:
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(harbor_runtime, "readlink", exploding_readlink)

    assert _digest_directory(agent)  # must not raise


def _scoped_path(agent_dir: Path) -> str:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import scoped_harbor_agent_import

    with scoped_harbor_agent_import(agent_dir, "wrapper:Agent") as scoped:
        return scoped


def test_scoped_import_path_is_stable_for_unchanged_contents(tmp_path: Path) -> None:
    # The import path lands in Harbor's JobConfig, which Harbor compares field-by-field
    # when deciding whether a job dir may be resumed. A per-run random suffix made that
    # comparison fail every time, so Harbor could never resume.
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "wrapper.py").write_text("x = 1\n")

    assert _scoped_path(agent_dir) == _scoped_path(agent_dir)


def test_scoped_import_path_changes_when_the_agent_changes(tmp_path: Path) -> None:
    # The flip side: an edited agent must NOT resume a job dir built from the old one.
    # Harbor's own config check now catches that without help from the cache stamp.
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "wrapper.py").write_text("x = 1\n")
    before = _scoped_path(agent_dir)

    (agent_dir / "wrapper.py").write_text("x = 2\n")

    assert _scoped_path(agent_dir) != before


def test_distinct_agents_do_not_share_a_scoped_package(tmp_path: Path) -> None:
    # Content-addressing must not collapse different agents onto one sys.modules entry.
    first = tmp_path / "a"
    second = tmp_path / "b"
    for path, body in ((first, "x = 1\n"), (second, "x = 2\n")):
        path.mkdir()
        (path / "wrapper.py").write_text(body)

    assert _scoped_path(first) != _scoped_path(second)


def test_overlapping_scopes_on_one_agent_survive_the_inner_exit(tmp_path: Path) -> None:
    # Identical contents now share a package name, so teardown is refcounted: the inner
    # scope exiting must not strip sys.modules out from under the outer one.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import scoped_harbor_agent_import

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "wrapper.py").write_text("VALUE = 7\n")

    with scoped_harbor_agent_import(agent_dir, "wrapper:Agent") as outer:
        package = outer.split(":")[0].rsplit(".", 1)[0]
        with scoped_harbor_agent_import(agent_dir, "wrapper:Agent"):
            pass
        # Inner scope closed; the outer one is still open and must still resolve.
        assert package in sys.modules
        assert importlib.import_module(f"{package}.wrapper").VALUE == 7

    assert package not in sys.modules, "the last scope to exit must clean up"


def test_same_named_identical_agents_do_not_repoint_an_open_scope(tmp_path: Path) -> None:
    # Content-addressing means two directories with the same basename and identical
    # contents share a package name. The second install must not swap `__path__` out
    # from under the first, still-open scope.
    #
    # Deliberately NOT fixed by hashing the resolved path into the package name: that
    # would make the name location-dependent, so the same agent evaluated from a
    # different path would produce a different JobConfig and Harbor would refuse to
    # resume — reintroducing the resume bug. The trees are byte-identical here, so keeping
    # the first path is correct.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _AGENT_PACKAGE_REFCOUNTS

    first = tmp_path / "one" / "agent"
    second = tmp_path / "two" / "agent"
    for agent_dir in (first, second):
        agent_dir.mkdir(parents=True)
        (agent_dir / "wrapper.py").write_text("VALUE = 1\n")

    with scoped_harbor_agent_import(first, "wrapper:Agent") as outer:
        package = outer.rsplit(".", 1)[0]
        assert sys.modules[package].__path__ == [str(first)]
        with scoped_harbor_agent_import(second, "wrapper:Agent") as inner:
            assert inner == outer, "identical contents and basename must share one package"
            assert sys.modules[package].__path__ == [str(first)], (
                "the second install must not repoint a scope that is still open"
            )
        assert sys.modules[package].__path__ == [str(first)], "the inner exit must not tear down the outer scope"

    assert package not in sys.modules
    assert _AGENT_PACKAGE_REFCOUNTS == {}


def test_scoped_import_teardown_is_complete_after_overlap(tmp_path: Path) -> None:
    # Refcounting must not leak: no stray refcount entries or sys.modules residue.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import (
        _AGENT_IMPORT_ROOT,
        _AGENT_PACKAGE_REFCOUNTS,
        scoped_harbor_agent_import,
    )

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "wrapper.py").write_text("x = 1\n")

    with scoped_harbor_agent_import(agent_dir, "wrapper:Agent"):
        with scoped_harbor_agent_import(agent_dir, "wrapper:Agent"):
            pass

    assert _AGENT_PACKAGE_REFCOUNTS == {}
    assert not [name for name in sys.modules if name.startswith(f"{_AGENT_IMPORT_ROOT}.")]


def test_scoped_import_path_ignores_a_jobs_dir_nested_under_the_agent(tmp_path: Path) -> None:
    # jobs_dir is caller-chosen and may sit *under* agent_dir. Without the same
    # exclusion the cache stamp applies, Harbor's own results would feed the package
    # name, so the import path would move every run and the resume this whole change
    # exists to enable could never happen.
    agent_dir = tmp_path / "agent"
    jobs_dir = agent_dir / "results"
    jobs_dir.mkdir(parents=True)
    (agent_dir / "wrapper.py").write_text("x = 1\n")
    excluded = frozenset({jobs_dir.resolve()})

    with scoped_harbor_agent_import(agent_dir, "wrapper:Agent", exclude=excluded) as before:
        pass
    (jobs_dir / "trial-a").mkdir()
    (jobs_dir / "trial-a" / "result.json").write_text("{}")
    with scoped_harbor_agent_import(agent_dir, "wrapper:Agent", exclude=excluded) as after:
        pass

    assert before == after, "accumulating results must not move the agent's import path"


def test_failed_scoped_import_install_does_not_wedge_the_refcount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The refcount is taken only once the sys.modules injection has succeeded. Taking
    # it first would strand the count at 1 when the injection raises — no scope ever
    # opened, so nothing decrements it, and the package could never be torn down again.
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _AGENT_IMPORT_ROOT, _AGENT_PACKAGE_REFCOUNTS

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "wrapper.py").write_text("x = 1\n")

    def explode(_name: str) -> ModuleType:
        raise RuntimeError("synthetic package could not be built")

    with monkeypatch.context() as patched:
        patched.setattr(harbor_runtime, "ModuleType", explode)
        with pytest.raises(RuntimeError, match="synthetic package"):
            with scoped_harbor_agent_import(agent_dir, "wrapper:Agent"):
                pass

    assert _AGENT_PACKAGE_REFCOUNTS == {}, "a failed install must not leave a refcount behind"
    # And a later scope must still install and then fully tear down.
    with scoped_harbor_agent_import(agent_dir, "wrapper:Agent"):
        pass
    assert _AGENT_PACKAGE_REFCOUNTS == {}
    assert not [name for name in sys.modules if name.startswith(f"{_AGENT_IMPORT_ROOT}.")]


class _DriftConfig(BaseModel):
    """Stands in for Harbor's JobConfig: a field it ignores, one it compares, one defaulted."""

    job_name: str = "job"
    n_concurrent_trials: int = 4
    quiet: bool = True


class _HookableJob:
    """Harbor ``Job``'s hook registration, which the runtime calls for the setup slots; records nothing."""

    def on_environment_started(self, callback: object) -> None: ...

    def on_agent_started(self, callback: object) -> None: ...

    def on_trial_ended(self, callback: object) -> None: ...

    def on_trial_cancelled(self, callback: object) -> None: ...


def _stub_harbor(
    monkeypatch: pytest.MonkeyPatch,
    job_create: Callable[[object], Awaitable[object]],
    verifier_calls: list[dict[str, object]] | None = None,
    *,
    job_config: type[_DriftConfig] | None = None,
) -> None:
    """Install a minimal fake ``harbor`` package so ``run_job`` can execute.

    Only the names ``_build_native_job``'s ``run_job`` imports are provided.
    ``job_create`` becomes ``Job.create``; every config class is a permissive stub,
    since what is under test is the control flow around Harbor, not the payload.
    ``verifier_calls`` records ``VerifierConfig`` kwargs, which no caller can read back
    off the permissive ``JobConfig`` stub. ``job_config`` replaces that stub, for a test that
    reads a field back off the config ``Job.create`` receives.
    """

    def _module(name: str, **attrs: object) -> None:
        module = ModuleType(name)
        for key, value in attrs.items():
            setattr(module, key, value)
        monkeypatch.setitem(sys.modules, name, module)

    def _anything(*_args: object, **_kwargs: object) -> object:
        return object()

    def _verifier_config(**kwargs: object) -> object:
        if verifier_calls is not None:
            verifier_calls.append(kwargs)
        return object()

    class _Job(_HookableJob):
        create = staticmethod(job_create)

    _module("harbor")
    # JobConfig is a real model, not `_anything`: the resume-refusal path reads and
    # re-validates the persisted one to report what differed. Pydantic ignores the
    # kwargs _build_native_job passes that this stand-in doesn't declare.
    _module("harbor.job", DatasetConfig=_anything, Job=_Job, JobConfig=job_config or _DriftConfig)
    _module("harbor.models")
    _module("harbor.models.job")
    _module("harbor.models.job.config", RetryConfig=_anything)
    _module("harbor.models.trial")
    _module(
        "harbor.models.trial.config",
        AgentConfig=_anything,
        ArtifactConfig=_anything,
        EnvironmentConfig=_anything,
        VerifierConfig=_verifier_config,
    )


class _FakeJob(_HookableJob):
    async def run(self) -> None:
        return None


@pytest.mark.skipif(sys.platform == "win32", reason="no flock on Windows, so no setup slots")
@pytest.mark.asyncio
async def test_each_harbor_job_takes_setup_slots_for_its_trials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local Docker setups that overlap time out, so every job the runtime creates registers the slot hooks."""
    monkeypatch.setenv(MAX_CONCURRENT_SETUPS_ENV, "4")
    registered: list[str] = []

    class _RecordingJob(_FakeJob):
        def on_environment_started(self, callback: object) -> None:
            registered.append("environment-start")

        def on_agent_started(self, callback: object) -> None:
            registered.append("agent-start")

    async def create(_config: object) -> _RecordingJob:
        return _RecordingJob()

    _stub_harbor(monkeypatch, create)
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", job_name="slots")
    _built, run_job = _build_native_job(
        config, tmp_path / "dataset", None, job_name="slots", force_rerun=True, env_templates={}
    )
    await run_job()
    assert registered == ["environment-start", "agent-start"]


@pytest.mark.asyncio
async def test_a_bad_slot_count_refuses_the_run_before_force_rerun_deletes_its_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MAX_CONCURRENT_SETUPS_ENV, "four")
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", job_name="kept")
    result = tmp_path / "jobs" / "kept" / "result.json"
    result.parent.mkdir(parents=True)
    result.write_text("{}")
    _built, run_job = _build_native_job(
        config, tmp_path / "dataset", None, job_name="kept", force_rerun=True, env_templates={}
    )
    with pytest.raises(ValueError, match=MAX_CONCURRENT_SETUPS_ENV):
        await run_job()
    assert result.exists()


@pytest.mark.asyncio
async def test_harbor_refusing_to_resume_discards_and_reruns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Harbor compares its whole persisted JobConfig (and lock.json) before resuming and
    # raises FileExistsError on any mismatch. The SDK cache stamp is looser on purpose:
    # `quiet`, `n_concurrent_trials` and the `task_names` filter change the JobConfig
    # without changing the results, so a job dir that passes the stamp — and is
    # therefore handed over with force_rerun=False — can still be rejected by Harbor.
    # That must degrade to a clean re-run rather than crash the evaluation.
    jobs_dir = tmp_path / "jobs"
    job_dir = jobs_dir / "pinned"
    (job_dir / "old-trial").mkdir(parents=True)
    # The dir was produced on a 10-core box; this run defaults to 4. Nothing about the
    # results changed, so the SDK stamp would still call it fresh — Harbor won't.
    (job_dir / "config.json").write_text(
        _DriftConfig(job_name="pinned", n_concurrent_trials=10).model_dump_json(exclude_defaults=True),
        encoding="utf-8",
    )
    dir_existed_at_attempt: list[bool] = []

    async def create(_config: object) -> _FakeJob:
        dir_existed_at_attempt.append(job_dir.exists())
        if len(dir_existed_at_attempt) == 1:
            raise FileExistsError(
                f"Job directory {job_dir} already exists and cannot be resumed with a different config."
            )
        return _FakeJob()

    _stub_harbor(monkeypatch, create)
    config = HarborRuntimeConfig(jobs_dir=jobs_dir, job_name="pinned")
    _built, run_job = _build_native_job(
        config, tmp_path / "dataset", None, job_name="pinned", force_rerun=False, env_templates={}
    )

    with caplog.at_level(logging.WARNING):
        await run_job()

    assert dir_existed_at_attempt == [True, False], "the refused dir must be discarded before the retry"
    assert not (job_dir / "old-trial").exists(), "the stale trial must be gone, not resumed onto"
    assert "refused to resume" in caplog.text, "silently deleting completed trials must be visible"
    assert "n_concurrent_trials: 10 -> 4" in caplog.text, "the warning must name what forced the discard"


@pytest.mark.asyncio
async def test_trace_dir_is_published_to_the_verifier_as_trace_dir_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Drop this and every trace-reading metric reads an empty directory instead of raising.
    verifier_calls: list[dict[str, object]] = []

    async def create(_config: object) -> _FakeJob:
        return _FakeJob()

    _stub_harbor(monkeypatch, create, verifier_calls)
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", job_name="pinned", trace_dir="/app/traces")
    _built, run_job = _build_native_job(
        config, tmp_path / "dataset", None, job_name="pinned", force_rerun=False, env_templates={}
    )

    await run_job()

    assert verifier_calls == [{"env": {"TRACE_DIR": "/app/traces"}}]


@pytest.mark.asyncio
async def test_file_exists_error_without_a_job_dir_propagates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The retry is scoped to Harbor's resume refusal. A FileExistsError raised with no
    # job dir to discard is something else entirely and must not be swallowed, nor
    # turned into a second Docker run.
    attempts: list[int] = []

    async def create(_config: object) -> _FakeJob:
        attempts.append(1)
        raise FileExistsError("something unrelated")

    _stub_harbor(monkeypatch, create)
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", job_name="pinned")
    _built, run_job = _build_native_job(
        config, tmp_path / "dataset", None, job_name="pinned", force_rerun=False, env_templates={}
    )

    with pytest.raises(FileExistsError, match="something unrelated"):
        await run_job()

    assert attempts == [1], "an unrelated FileExistsError must not be retried"


@pytest.mark.asyncio
async def test_unrelated_file_exists_error_mid_run_leaves_the_job_dir_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The dangerous shape: a job dir that *does* exist, and a FileExistsError raised
    # from inside the run rather than by Harbor's resume check — a trial, a hook, an
    # environment build. Treating that as drift would delete completed work and re-run
    # for an error that has nothing to do with the config.
    jobs_dir = tmp_path / "jobs"
    job_dir = jobs_dir / "pinned"
    (job_dir / "finished-trial").mkdir(parents=True)
    attempts: list[int] = []

    class _ExplodingJob(_HookableJob):
        async def run(self) -> None:
            attempts.append(1)
            raise FileExistsError(17, "File exists", str(tmp_path / "scratch" / "artifact.tar"))

    async def create(_config: object) -> _ExplodingJob:
        return _ExplodingJob()

    _stub_harbor(monkeypatch, create)
    config = HarborRuntimeConfig(jobs_dir=jobs_dir, job_name="pinned")
    _built, run_job = _build_native_job(
        config, tmp_path / "dataset", None, job_name="pinned", force_rerun=False, env_templates={}
    )

    with pytest.raises(FileExistsError):
        await run_job()

    assert attempts == [1], "an unrelated failure must not be retried"
    assert (job_dir / "finished-trial").exists(), "completed work must survive an error that is not resume drift"


@pytest.mark.parametrize(
    ("message", "errno", "expected"),
    [
        ("Job directory {job_dir} already exists and cannot be resumed with a different config.", None, True),
        ("Job directory {job_dir} already has a lock.json that does not match the resolved job lock.", None, True),
        # Same words, but an OS-level EEXIST: errno is set, so it is not Harbor's refusal.
        ("Job directory {job_dir} already exists and cannot be resumed with a different config.", 17, False),
        # A refusal naming a *different* job dir is not ours to act on.
        ("Job directory /somewhere/else already exists and cannot be resumed with a different config.", None, False),
        ("[Errno 17] File exists: '{job_dir}/trial/artifact.tar'", None, False),
    ],
)
def test_only_harbors_resume_refusal_authorises_deleting_the_job_dir(
    tmp_path: Path, message: str, errno: int | None, expected: bool
) -> None:
    # Deleting a job dir is the one irreversible thing this runtime does, so the
    # predicate that authorises it is pinned directly. Anything unrecognised must
    # answer False and let the error propagate — the safe direction if Harbor rewords.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _is_harbor_resume_refusal

    job_dir = tmp_path / "jobs" / "pinned"
    rendered = message.format(job_dir=job_dir)
    exc = FileExistsError(rendered) if errno is None else FileExistsError(errno, "File exists", rendered)

    assert _is_harbor_resume_refusal(exc, job_dir) is expected


def test_job_config_drift_names_the_field_that_forced_the_discard(tmp_path: Path) -> None:
    # Harbor says only *that* a config differs, so the discard looks arbitrary in the
    # log. This pins three things at once: the differing field is named, a field Harbor
    # ignores is not, and a field left at its default is not — the last only holds
    # because the persisted JSON (written with exclude_defaults=True) is re-validated
    # rather than compared raw, which would see a missing key as a difference.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _describe_job_config_drift

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    stored = _DriftConfig(job_name="pinned", n_concurrent_trials=10)
    (job_dir / "config.json").write_text(stored.model_dump_json(exclude_defaults=True), encoding="utf-8")

    drift = _describe_job_config_drift(job_dir, _DriftConfig(job_name="renamed", n_concurrent_trials=4))

    assert drift == "n_concurrent_trials: 10 -> 4"


def test_job_config_drift_is_silent_when_it_cannot_tell(tmp_path: Path) -> None:
    # No config.json is the lock.json-refusal case: there is no JobConfig difference to
    # report. Diagnostics must degrade to silence, never to a raised exception that
    # would mask the FileExistsError being explained.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _describe_job_config_drift

    job_dir = tmp_path / "job"
    job_dir.mkdir()

    assert _describe_job_config_drift(job_dir, _DriftConfig()) == ""
    (job_dir / "config.json").write_text("{not json", encoding="utf-8")
    assert _describe_job_config_drift(job_dir, _DriftConfig()) == ""


# Harbor JobConfig field -> the HarborRuntimeConfig fields that feed it. Each of these
# must sit inside the cache fingerprint: if one drops out, the stamp could call a job
# dir reusable that Harbor will then reject. `agents` also carries the agent contents,
# which the stamp digests separately (that is why `agent_dir` itself is irrelevant).
_STAMP_COVERED_HARBOR_FIELDS = {
    "n_attempts": {"n_attempts"},
    "artifacts": {"artifacts", "trace_dir"},
    # Carries TRACE_DIR, the container trace path verifiers read.
    "verifier": {"trace_dir"},
    "retry": {"max_retries"},
    "agents": {"agent_name", "agent_import_path", "agent_model_name", "mcp_servers", "skills"},
    "timeout_multiplier": {"timeout_multiplier"},
    "agent_timeout_multiplier": {"agent_timeout_multiplier"},
    "verifier_timeout_multiplier": {"verifier_timeout_multiplier"},
    "agent_setup_timeout_multiplier": {"agent_setup_timeout_multiplier"},
    "environment_build_timeout_multiplier": {"environment_build_timeout_multiplier"},
}
# Left at Harbor's defaults by _build_native_job, so two SDK-built configs can never
# disagree on them. (A dir written by the Harbor CLI could, but it carries no SDK cache
# stamp, so it is stale and gets discarded before Harbor ever sees it.)
_SDK_NEVER_SETS = {
    "install_only",
    "metrics",
    "tasks",
    "extra_instruction_paths",
    "extra_instructions",
    "source_jobs",
    "user_agent",
}
# A fixed bundled Compose override, independent of SDK runtime configuration.
_SDK_CONSTANT_FIELDS = {"environment"}
# Compared by Harbor, deliberately *not* keyed by the SDK stamp. Harbor asks "can I
# resume this directory?"; the stamp asks "did these inputs produce these results?".
# Where the answers diverge, _build_native_job absorbs Harbor's refusal.
_KNOWINGLY_LOOSER = {
    "jobs_dir": "implied by having found the job dir at all",
    "n_concurrent_trials": "scheduling only; keying it would discard a cached run on a box with a different core count",
    "quiet": "display only; changes nothing about the results",
    "datasets": "`path` is covered by the per-task digests; the `task_names` filter is left unkeyed so a subset of a "
    "cached job still hits (see _stamp_coverage)",
}


def test_harbor_still_words_its_resume_refusals_the_way_we_match_them() -> None:
    # The predicate that authorises deleting a job dir keys off Harbor's message text.
    # If Harbor rewords, the predicate stops matching and the refusal propagates as a
    # crash — the safe direction, but a silent loss of the graceful re-run. Catch that
    # at upgrade time here instead of in someone's failed experiment.
    pytest.importorskip("harbor.job", reason="needs the harbor extra")
    import inspect

    from harbor.job import Job
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _HARBOR_RESUME_REFUSALS

    source = inspect.getsource(Job)
    for phrase in _HARBOR_RESUME_REFUSALS:
        assert phrase in source, (
            f"Harbor no longer raises its resume refusal with {phrase!r}. Re-read Job._maybe_init_existing_job "
            "and Job._write_job_lock, then update _HARBOR_RESUME_REFUSALS. Keep each phrase inside a single "
            "source string literal — one spanning an implicit concatenation will not be found here."
        )


def test_harbor_job_config_equality_still_behaves_as_the_retry_assumes() -> None:
    # The FileExistsError retry exists because Harbor compares its whole JobConfig and
    # ignores only identity/logging fields. Pin that behaviourally, so a Harbor upgrade
    # that changes the rule surfaces here rather than as a mystery re-run in production.
    job_config = pytest.importorskip("harbor.models.job.config", reason="needs the harbor extra")

    baseline = job_config.JobConfig(job_name="a")
    assert baseline == job_config.JobConfig(job_name="b"), "job_name must stay outside Harbor's comparison"
    assert baseline != job_config.JobConfig(job_name="a", n_concurrent_trials=99), (
        "n_concurrent_trials must stay inside it — that is the case the retry absorbs"
    )


def test_every_harbor_job_config_field_is_classified_against_the_sdk_stamp() -> None:
    # Drift guard. The SDK's fingerprint is deliberately looser than Harbor's
    # comparison, but only in ways we have reasoned about. A Harbor upgrade that adds a
    # compared field would silently widen that gap into unexplained full re-runs, so
    # every field must land in exactly one bucket before it can ship.
    job_config = pytest.importorskip("harbor.models.job.config", reason="needs the harbor extra")
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import (
        _CACHE_IRRELEVANT_OPTIONS,
        _HARBOR_EQ_IGNORED_FIELDS,
    )

    # Derived, not hardcoded: dropping a field into _CACHE_IRRELEVANT_OPTIONS re-checks
    # here instead of quietly diverging from a copied list.
    fingerprinted = set(HarborRuntimeConfig.model_fields) - set(_CACHE_IRRELEVANT_OPTIONS)
    for harbor_field, sdk_fields in _STAMP_COVERED_HARBOR_FIELDS.items():
        missing = sdk_fields - fingerprinted
        assert not missing, (
            f"Harbor compares {harbor_field!r}, but {sorted(missing)} left the cache fingerprint. "
            "Either restore it, or move the field to _KNOWINGLY_LOOSER with a reason."
        )

    classified = (
        set(_HARBOR_EQ_IGNORED_FIELDS)
        | _SDK_NEVER_SETS
        | _SDK_CONSTANT_FIELDS
        | set(_STAMP_COVERED_HARBOR_FIELDS)
        | set(_KNOWINGLY_LOOSER)
    )
    actual = set(job_config.JobConfig.model_fields)
    assert not actual - classified, (
        f"Harbor's JobConfig grew {sorted(actual - classified)}. Classify each one: covered by the cache stamp "
        "(_STAMP_COVERED_HARBOR_FIELDS), never set by the SDK (_SDK_NEVER_SETS), or knowingly unkeyed "
        "(_KNOWINGLY_LOOSER, with a reason)."
    )
    assert not classified - actual, (
        f"{sorted(classified - actual)} no longer exist on Harbor's JobConfig; drop them from the classification."
    )


def test_trial_dir_without_result_json_is_skipped_and_its_task_reported_missing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A trial that died before the verifier leaves a dir but no result.json.

    Harbor still creates the trial dir (and often an exception.txt), so the adapter
    has to tolerate the absence rather than raise, while the task it belonged to
    must not silently vanish from the run — it is reported as having no result.
    """
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_trial(job_dir, "ok-task__aaa", "ok-task", reward=1.0)
    crashed = job_dir / "crashed-task__bbb"
    (crashed / "agent").mkdir(parents=True)
    (crashed / "exception.txt").write_text("Traceback (most recent call last): ...")

    tasks = [
        AgentEvalTask(id="ok-task", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()]),
        AgentEvalTask(id="crashed-task", intent="y", inputs={"instruction": "q"}, metrics=[HarborRewardMetric()]),
    ]
    with caplog.at_level(logging.WARNING):
        trials = build_trials_from_job_dir(job_dir, tasks)

    assert [trial.task_id for trial in trials] == ["ok-task"]
    assert "crashed-task" in caplog.text


def test_unreadable_result_json_is_skipped_without_raising(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A truncated result.json must not take the whole job's adaptation down."""
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_trial(job_dir, "ok-task__aaa", "ok-task", reward=1.0)
    broken = job_dir / "broken-task__bbb"
    broken.mkdir()
    (broken / "result.json").write_text("{not json")

    tasks = [
        AgentEvalTask(id="ok-task", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()]),
        AgentEvalTask(id="broken-task", intent="y", inputs={"instruction": "q"}, metrics=[HarborRewardMetric()]),
    ]
    with caplog.at_level(logging.WARNING):
        trials = build_trials_from_job_dir(job_dir, tasks)

    assert [trial.task_id for trial in trials] == ["ok-task"]
    assert "broken-task" in caplog.text


@pytest.mark.parametrize(
    ("exception_info", "expected_type"),
    [
        ({"exception_type": "TimeoutError"}, "TimeoutError"),
        ({"type": "TimeoutError"}, "TimeoutError"),
        ({"name": "TimeoutError"}, "TimeoutError"),
        ({"class": "TimeoutError"}, "TimeoutError"),
        # A mapping Harbor filled with something unexpected still counts as failed.
        ({"message": "boom"}, "UnknownException"),
        ({}, "UnknownException"),
        # Older/other writers put a bare value there.
        ("NonZeroAgentExitCodeError", "NonZeroAgentExitCodeError"),
        (17, "17"),
        # Degenerate values must normalise, never raise: _trial_from_harbor_result runs outside the
        # only try/except in build_trials_from_job_dir, so a ValidationError here would abandon every
        # remaining trial in the job dir.
        ("", "UnknownException"),
        ("   ", "UnknownException"),
        ({"exception_type": ""}, "UnknownException"),
        ({"exception_type": "   "}, "UnknownException"),
        ({"exception_type": 123}, "UnknownException"),
        ({"exception_type": None}, "UnknownException"),
    ],
)
def test_exception_info_shapes_all_resolve_to_a_type(
    tmp_path: Path, exception_info: object, expected_type: str
) -> None:
    """Any non-null exception_info must mark the trial failed, whatever its shape.

    Only a bare string was covered before, so a mapping — which is what Harbor
    actually writes — went untested. Resolving to None here would silently promote
    a crashed trial to COMPLETED and let it score.
    """
    trial = _adapt_raw_trial(tmp_path, rewards={"reward": 1.0}, exception_info=exception_info)

    assert trial.error is not None
    assert trial.error.type == expected_type
    assert trial.status is AgentEvalTrialStatus.PARTIAL


def test_non_string_message_and_traceback_are_dropped_rather_than_carried(tmp_path: Path) -> None:
    # Same totality requirement as the parametrization above: a producer that put a number (or a
    # nested object) where a string belongs must not take down the whole job dir.
    trial = _adapt_raw_trial(
        tmp_path,
        rewards={"reward": 1.0},
        exception_info={"exception_type": "RuntimeError", "exception_message": 42, "exception_traceback": {"a": 1}},
    )

    assert trial.error is not None
    assert trial.error.type == "RuntimeError"
    assert trial.error.message is None
    assert trial.error.traceback is None


def test_a_real_harbor_exception_payload_round_trips_every_field(tmp_path: Path) -> None:
    """Shaped after a real Harbor result.json: an agent that died with exit 127.

    ``occurred_at`` is naive local wall time while Harbor stamps trial start/finish in UTC, so it is
    kept exactly as written rather than normalised — inventing an offset would fabricate precision.
    """
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_trial(
        job_dir,
        "debug-agent-runtime-error__KFtcHEw",
        "t",
        reward=None,
        exception={
            "exception_type": "RuntimeError",
            "exception_message": "Agent process failed with exit code 127: python: command not found\n",
            "exception_traceback": 'Traceback (most recent call last):\n  File "/Users/x/harbor/trial.py", line 354\n',
            "occurred_at": "2026-08-13T17:22:32.230852",
        },
    )

    [trial] = build_trials_from_job_dir(
        job_dir, [AgentEvalTask(id="t", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])]
    )

    assert trial.error is not None
    assert trial.error.type == "RuntimeError"
    assert trial.error.message is not None and "exit code 127" in trial.error.message
    assert trial.error.traceback is not None and trial.error.traceback.startswith("Traceback")
    occurred_at = trial.error.occurred_at
    assert occurred_at is not None
    assert occurred_at == datetime(2026, 8, 13, 17, 22, 32, 230852)
    assert occurred_at.tzinfo is None  # naive, as Harbor wrote it


def test_an_oversized_traceback_is_truncated(tmp_path: Path) -> None:
    # Bundles are portable and a traceback is diagnostic text, not something anyone joins on, so it
    # is bounded rather than faithful.
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_trial(
        job_dir,
        "t__aaa",
        "t",
        reward=1.0,
        exception={
            "exception_type": "RuntimeError",
            "exception_traceback": "x" * (_EXPECTED_MAX_TRACEBACK_CHARS * 3),
        },
    )

    [trial] = build_trials_from_job_dir(
        job_dir, [AgentEvalTask(id="t", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])]
    )

    assert trial.error is not None
    assert trial.error.traceback is not None
    assert len(trial.error.traceback) == _EXPECTED_MAX_TRACEBACK_CHARS


def test_absent_exception_info_leaves_the_trial_completed(tmp_path: Path) -> None:
    """The negative case that gives the parametrization above its meaning."""
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_trial(job_dir, "t__aaa", "t", reward=1.0, exception=None)

    trials = build_trials_from_job_dir(
        job_dir, [AgentEvalTask(id="t", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])]
    )

    assert trials[0].error is None
    assert trials[0].status is AgentEvalTrialStatus.COMPLETED


def test_the_typed_error_is_the_only_carrier(tmp_path: Path) -> None:
    """The adapter records the failure once, on ``error`` -- nothing is mirrored into metadata.

    A pre-``TrialError`` bundle put the type in free-form metadata. That is not interpreted on load,
    so the two paths do not converge: only a trial adapted by this code carries an error.
    """
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    _write_trial(job_dir, "t__aaa", "t", reward=0.0, exception={"exception_type": "RuntimeError"})

    [fresh] = build_trials_from_job_dir(
        job_dir, [AgentEvalTask(id="t", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])]
    )
    legacy = AgentEvalTrial.model_validate(
        {"id": "t__aaa", "task_id": "t", "status": "partial", "metadata": {"exception_type": "RuntimeError"}}
    )

    assert fresh.error is not None and fresh.error.type == "RuntimeError"
    assert "exception_type" not in fresh.metadata
    assert legacy.error is None  # free-form metadata is never promoted to a typed error


def test_occurred_at_is_not_advertised_as_rfc_3339() -> None:
    # RFC 3339 date-time requires an offset, and Harbor writes a naive local clock. Advertising
    # `format: date-time` would make a strict client parse a zoneless string into its own zone,
    # silently shifting the instant.
    schema = TrialError.model_json_schema()["properties"]["occurred_at"]
    assert "format" not in schema
    assert schema["type"] == "string"


def test_both_naive_and_aware_timestamps_survive_a_round_trip() -> None:
    naive = TrialError(type="E", occurred_at=datetime(2026, 8, 13, 17, 22, 32, 230852))
    aware = TrialError(type="E", occurred_at=datetime(2026, 8, 14, 0, 22, 25, tzinfo=timezone.utc))

    assert TrialError.model_validate(naive.model_dump(mode="json")).occurred_at == naive.occurred_at
    assert TrialError.model_validate(aware.model_dump(mode="json")).occurred_at == aware.occurred_at
    # The naive one serialises without an offset, which is exactly why the schema cannot claim one.
    assert naive.model_dump(mode="json")["occurred_at"] == "2026-08-13T17:22:32.230852"


def test_a_real_harbor_error_payload_reaches_the_summary_rollup(tmp_path: Path) -> None:
    """The exception path against real Harbor bytes, not a hand-written dict.

    Every other test here builds ``exception_info`` with :func:`_write_trial`, which means the whole
    chain is only ever verified against payloads we wrote ourselves. This one replays a captured
    ``result.json`` from an actual Harbor run whose agent blew a 1s timeout, so a change to Harbor's
    on-disk shape shows up as a failure rather than as silently-empty rollups.

    It also pins the case the synthetic tests can only assert by construction: Harbor ran the verifier
    *after* recording the timeout, so this trial carries an error **and** a real reward. It therefore
    appears in ``error_trial_ids`` and in ``task_metric_values`` at once.
    """
    payload = json.loads(_HARBOR_ERROR_RESULT.read_text(encoding="utf-8"))
    trial_name, task_name = payload["trial_name"], payload["task_name"]

    job_dir = tmp_path / "job"
    (job_dir / trial_name).mkdir(parents=True)
    (job_dir / trial_name / "result.json").write_text(json.dumps(payload), encoding="utf-8")

    task = AgentEvalTask(id=task_name, intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])
    [trial] = build_trials_from_job_dir(job_dir, [task])

    assert trial.error is not None
    assert trial.error.type == "AgentTimeoutError"
    assert trial.error.message == "Agent execution timed out after 1.0 seconds"
    assert trial.error.traceback is not None and "AgentTimeoutError" in trial.error.traceback
    # Harbor stamps a naive local clock here while writing trial start/finish in UTC; the SDK keeps it
    # exactly as written rather than inventing an offset.
    occurred_at = trial.error.occurred_at
    assert occurred_at is not None and occurred_at.tzinfo is None
    assert trial.status is AgentEvalTrialStatus.COMPLETED
    assert trial.metadata["reward"] == 0.0
    assert "exception_info" not in trial.metadata

    result_evidence = trial.get_evidence("result")
    assert result_evidence is not None
    assert result_evidence.ref is not None
    raw_result = json.loads(Path(result_evidence.ref).read_text(encoding="utf-8"))
    assert raw_result["exception_info"] == payload["exception_info"]

    summary = AgentEvalSummary.from_scores([], trials=[trial])
    assert summary.error_trial_ids == {"AgentTimeoutError": [trial_name]}
    assert summary.error_count == 1


def _atif_trajectory_payload() -> dict[str, object]:
    """A minimal ATIF trajectory shaped like the one Harbor's ATIF-capable agents write."""
    return {
        "schema_version": "ATIF-v1.7",
        "session_id": "s1",
        "agent": {"name": "codex", "version": "1.0"},
        "steps": [
            {"step_id": 1, "source": "user", "message": "solve it", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"step_id": 2, "source": "agent", "message": "thinking", "timestamp": "2026-01-01T00:00:01+00:00"},
            {"step_id": 3, "source": "agent", "message": "204", "timestamp": "2026-01-01T00:00:02+00:00"},
        ],
    }


def _trial_with_trajectory(tmp_path: Path, payload: object) -> AgentEvalTrial:
    job_dir = tmp_path / "job"
    _write_trial(job_dir, "t__1", "t", reward=1.0)
    trial_dir = job_dir / "t__1"
    if payload is None:
        (trial_dir / "agent" / "trajectory.json").unlink()
    else:
        (trial_dir / "agent" / "trajectory.json").write_text(json.dumps(payload))
    data = json.loads((trial_dir / "result.json").read_text())
    return _trial_from_harbor_result(trial_dir, data, reward_key="reward")


def test_atif_trajectory_is_labelled_atif(tmp_path: Path) -> None:
    trial = _trial_with_trajectory(tmp_path, _atif_trajectory_payload())

    # Harbor names the file trajectory.json, so only its contents identify it as ATIF.
    trace = trial.get_evidence("trace")
    assert trace is not None
    assert trace.format == "atif"
    assert trace.description == "Collected Harbor artifact agent/trajectory.json."
    assert trace.metadata == {}


def test_absent_trajectory_leaves_no_trace_evidence(tmp_path: Path) -> None:
    trial = _trial_with_trajectory(tmp_path, None)

    assert trial.get_evidence("trace") is None


def test_non_atif_trajectory_is_an_artifact_not_standard_trace(tmp_path: Path) -> None:
    trial = _trial_with_trajectory(tmp_path, {"not": "atif"})

    assert trial.get_evidence("trace") is None
    artifact = trial.get_evidence("artifact:agent/trajectory.json")
    assert artifact is not None
    assert artifact.kind == "artifact"


def _adapted_measurements(tmp_path: Path, result_data: dict[str, object]) -> dict[str, int | float]:
    trial_dir = tmp_path / "measurement-trial"
    trial_dir.mkdir(exist_ok=True)
    payload: dict[str, object] = {
        "task_name": "task",
        "trial_name": "task__1",
        "verifier_result": {"rewards": {"reward": 1.0}},
        "exception_info": None,
    }
    payload.update(result_data)
    trial = _trial_from_harbor_result(trial_dir, payload, reward_key="reward")
    assert (
        not {
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "cache_creation_tokens",
            "cache_read_tokens",
            "runtime_sec",
            "cost_usd",
        }
        & trial.metadata.keys()
    )
    return trial.measurements.model_dump(exclude_none=True)


def test_trial_measurements_use_one_source_and_are_total(tmp_path: Path) -> None:
    assert _adapted_measurements(
        tmp_path,
        {
            "agent_result": {"n_input_tokens": 2, "cost_usd": 0.25},
            "step_results": [{"agent_result": {"n_input_tokens": 100, "n_output_tokens": 3}}],
        },
    ) == {"prompt_tokens": 2, "cost_usd": 0.25}
    assert _adapted_measurements(
        tmp_path,
        {
            "step_results": [
                {"agent_result": {"n_input_tokens": 2, "n_output_tokens": 1, "cost_usd": 0.1}},
                {"agent_result": {"n_input_tokens": 3, "n_cache_tokens": 4, "cost_usd": 0.2}},
            ]
        },
    ) == {
        "prompt_tokens": 5,
        "completion_tokens": 1,
        "total_tokens": 6,
        "cache_read_tokens": 4,
        "cost_usd": pytest.approx(0.3),
    }
    assert _adapted_measurements(
        tmp_path, {"agent_result": {"n_input_tokens": 0, "n_output_tokens": 0, "n_cache_tokens": 0, "cost_usd": 0}}
    ) == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cache_read_tokens": 0, "cost_usd": 0.0}
    assert (
        _adapted_measurements(tmp_path, {"agent_result": {}, "step_results": [{"agent_result": {"n_input_tokens": 9}}]})
        == {}
    )
    assert _adapted_measurements(tmp_path, {"step_results": 7}) == {}
    assert (
        _adapted_measurements(
            tmp_path, {"step_results": [None, "bad", {"agent_result": 7}, {"agent_result": {"n_input_tokens": -2}}]}
        )
        == {}
    )


def test_null_top_level_agent_result_uses_step_measurements(tmp_path: Path) -> None:
    assert _adapted_measurements(
        tmp_path,
        {
            "agent_result": None,
            "step_results": [
                {"agent_result": {"n_input_tokens": 2, "n_output_tokens": 1}},
                {"agent_result": {"n_input_tokens": 3, "n_output_tokens": 2}},
            ],
        },
    ) == {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}


@pytest.mark.parametrize("bad", [True, "12", float("nan"), float("inf"), float("-inf")])
def test_trial_measurements_reject_malformed_values(tmp_path: Path, bad: object) -> None:
    assert _adapted_measurements(
        tmp_path,
        {"agent_result": {"n_input_tokens": bad, "n_output_tokens": 2, "cost_usd": bad}},
    ) == {"completion_tokens": 2}


def test_invalid_step_field_poisons_only_that_aggregate(tmp_path: Path) -> None:
    assert _adapted_measurements(
        tmp_path,
        {
            "step_results": [
                {"agent_result": {"n_input_tokens": 5, "n_output_tokens": 1}},
                {"agent_result": {"n_input_tokens": "bad", "n_output_tokens": 2}},
            ]
        },
    ) == {"completion_tokens": 3}


def test_trial_measurements_omit_numeric_and_aggregate_cost_overflow(tmp_path: Path) -> None:
    assert _adapted_measurements(tmp_path, {"agent_result": {"n_input_tokens": 1, "cost_usd": 10**1000}}) == {
        "prompt_tokens": 1
    }
    assert _adapted_measurements(
        tmp_path,
        {
            "step_results": [
                {"agent_result": {"n_input_tokens": 1, "cost_usd": 1e308}},
                {"agent_result": {"n_input_tokens": 2, "cost_usd": 1e308}},
            ]
        },
    ) == {"prompt_tokens": 3}


def test_trial_measurements_use_top_level_runtime_without_combining_steps(tmp_path: Path) -> None:
    assert _adapted_measurements(
        tmp_path,
        {
            "agent_execution": {
                "started_at": "2026-01-01T00:00:00+00:00",
                "finished_at": "2026-01-01T00:00:02.500000+00:00",
            },
            "step_results": [
                {
                    "agent_execution": {
                        "started_at": "2026-01-01T00:00:00+00:00",
                        "finished_at": "2026-01-01T00:00:10+00:00",
                    }
                }
            ],
        },
    ) == {"runtime_sec": 2.5}


def test_trial_measurements_sum_step_runtime_when_top_level_is_absent(tmp_path: Path) -> None:
    assert _adapted_measurements(
        tmp_path,
        {
            "agent_execution": None,
            "step_results": [
                {
                    "agent_execution": {
                        "started_at": "2026-01-01T00:00:00+00:00",
                        "finished_at": "2026-01-01T00:00:01+00:00",
                    }
                },
                {},
                {
                    "agent_execution": {
                        "started_at": "2026-01-01T00:00:03+00:00",
                        "finished_at": "2026-01-01T00:00:05+00:00",
                    }
                },
            ],
        },
    ) == {"runtime_sec": 3.0}


@pytest.mark.parametrize(
    "window",
    [
        {"started_at": "2026-01-01T00:00:00+00:00"},
        {
            "started_at": "2026-01-01T00:00:02+00:00",
            "finished_at": "2026-01-01T00:00:01+00:00",
        },
    ],
)
def test_invalid_step_runtime_poisons_the_runtime_aggregate(tmp_path: Path, window: object) -> None:
    assert (
        _adapted_measurements(
            tmp_path,
            {
                "step_results": [
                    {
                        "agent_execution": {
                            "started_at": "2026-01-01T00:00:00+00:00",
                            "finished_at": "2026-01-01T00:00:01+00:00",
                        }
                    },
                    {"agent_execution": window},
                ]
            },
        )
        == {}
    )


def _harbor_usage(job_dir: Path, agent_results: Sequence[Mapping[str, Any]], *, attempts: int) -> RunUsage:
    """Token usage of a one-task run whose agent reported these results, one for each trial."""
    for index, agent_result in enumerate(agent_results):
        write_harbor_trial_result(
            job_dir / f"task__{index}", task_name="task", rewards={"reward": 1.0}, agent_result=agent_result
        )
    task = AgentEvalTask(id="task", intent="x", inputs={"instruction": "p"})
    return _usage_of_trials(build_trials_from_job_dir(job_dir, [task]), attempts=attempts)


def _usage_of_trials(trials: list[AgentEvalTrial], *, attempts: int = 1) -> RunUsage:
    tasks = [AgentEvalTask(id="task", intent="x", inputs={"instruction": "p"})]
    usage = run_usage(
        AgentEvalResult(
            run_id="run",
            tasks=tasks,
            trials=trials,
            scores=[],
            summary=AgentEvalSummary.from_scores([], tasks=tasks, trials=trials),
            metadata=RunMetadata(target=RunnerInfo(name="harbor", config={"n_attempts": attempts})),
        )
    )
    assert usage is not None
    return usage


def test_a_harbor_run_counts_the_tokens_its_agents_reported(tmp_path: Path) -> None:
    by_model = {
        "model-a": {"n_input_tokens": 90, "n_cache_tokens": 60, "n_output_tokens": 9},
        "model-b": {"n_input_tokens": 10, "n_output_tokens": 1},
    }
    split = {"n_input_tokens": 100, "n_cache_tokens": 60, "n_output_tokens": 10, "model_usage": by_model}

    usage = _harbor_usage(tmp_path, [split, {"n_input_tokens": 50, "n_output_tokens": 5}], attempts=3)

    # Harbor doesn't say how many calls there were.
    assert {name: model.model_dump(exclude_none=True) for name, model in usage.models.items()} == {
        "model-a": {"input_tokens": 90, "cached_input_tokens": 60, "output_tokens": 9, "total_tokens": 99},
        "model-b": {"input_tokens": 10, "output_tokens": 1, "total_tokens": 11},
    }
    # The second trial has no split, so its tokens have no model.
    assert usage.unattributed is not None
    assert (usage.tokens.total_tokens, usage.unattributed.total_tokens) == (165, 55)
    assert {(trial.source, trial.complete) for trial in usage.trials} == {("agent", True)}
    # A third attempt was planned and left no trial.
    assert (usage.missing_trials, usage.complete) == (1, False)


@pytest.mark.parametrize(
    ("totals", "total", "complete"),
    [
        pytest.param({}, 155, False, id="unknown"),
        pytest.param({"n_input_tokens": 150, "n_output_tokens": 0}, 155, False, id="zero-in-the-total-too"),
        pytest.param({"n_input_tokens": 150, "n_output_tokens": 5}, 155, False, id="missing-from-the-total-too"),
        pytest.param({"n_input_tokens": 150, "n_output_tokens": 15}, 165, True, id="known-from-the-total"),
    ],
)
def test_a_zero_in_the_tokens_by_model_is_a_count_harbor_does_not_know(
    tmp_path: Path, totals: dict[str, int], total: int, complete: bool
) -> None:
    by_model = {
        "model-a": {"n_input_tokens": 100},
        "model-b": {"n_input_tokens": 50, "n_output_tokens": 5},
        "never-counted": {},
    }

    (trial,) = _harbor_usage(tmp_path, [{**totals, "model_usage": by_model}], attempts=1).trials

    assert {name: model.model_dump(exclude_none=True) for name, model in trial.models.items()} == {
        "model-a": {"input_tokens": 100, "total_tokens": 100},
        "model-b": {"input_tokens": 50, "output_tokens": 5, "total_tokens": 55},
    }
    assert (trial.tokens.total_tokens, trial.complete) == (total, complete)


def _step_report(input_tokens: int, output_tokens: int) -> dict[str, Any]:
    counts = {"n_input_tokens": input_tokens, "n_output_tokens": output_tokens}
    return {**counts, "model_usage": {"model-a": counts}}


def _usage_of_steps(tmp_path: Path, reports: Sequence[Mapping[str, Any] | None], *, one_session: bool) -> TrialUsage:
    """Token usage of a trial whose agent reported these results, one for each step. None means that it didn't run."""
    data = {
        "task_name": "task",
        "trial_name": "task__1",
        "config": {"agent": {"resume_trajectory": one_session}},
        "agent_result": None,
        "step_results": [{"agent_result": report} for report in reports],
    }
    (usage,) = _usage_of_trials([_trial_from_harbor_result(tmp_path, data, reward_key="reward")]).trials
    return usage


@pytest.mark.parametrize(
    ("one_session", "total", "complete"),
    [pytest.param(False, 39, True, id="separate"), pytest.param(True, 28, False, id="one-session")],
)
def test_the_steps_of_a_trial_are_added_up_unless_they_share_a_session(
    tmp_path: Path, one_session: bool, total: int, complete: bool
) -> None:
    # An agent that continues its session can report the calls of the first step again after the second.
    reports = [_step_report(10, 1), _step_report(25, 3), None]

    usage = _usage_of_steps(tmp_path, reports, one_session=one_session)

    assert {name: model.total_tokens for name, model in usage.models.items()} == {"model-a": total}
    assert (usage.tokens.total_tokens, usage.unattributed, usage.complete) == (total, None, complete)


@pytest.mark.parametrize(
    ("first", "second", "total", "complete"),
    [
        pytest.param(_step_report(10, 1), {}, 11, False, id="no-counts"),
        pytest.param({"n_input_tokens": 10, "n_output_tokens": 1}, {}, 11, False, id="no-counts-and-no-models"),
        pytest.param(_step_report(10, 1), {"n_input_tokens": 25}, 36, False, id="no-output-count"),
        pytest.param(
            _step_report(10, 1), {"model_usage": _step_report(25, 3)["model_usage"]}, 39, True, id="only-by-model"
        ),
    ],
)
def test_a_step_without_a_count_leaves_the_trial_incomplete(
    tmp_path: Path, first: dict[str, Any], second: dict[str, Any], total: int, complete: bool
) -> None:
    usage = _usage_of_steps(tmp_path, [first, second], one_session=False)

    assert (usage.tokens.total_tokens, usage.complete) == (total, complete)


def _write_evidence_trial(job_dir: Path, trial_name: str = "task__A1b2") -> Path:
    _write_trial(job_dir, trial_name, "task", reward=1.0)
    trial_dir = job_dir / trial_name
    (trial_dir / "config.json").write_text("{}", encoding="utf-8")
    (trial_dir / "trial.log").write_text("run", encoding="utf-8")
    (trial_dir / "verifier" / "reward.json").write_text('{"reward": 1}', encoding="utf-8")
    return trial_dir


def _adapt_evidence_trial(job_dir: Path) -> AgentEvalTrial:
    task = AgentEvalTask(id="task", intent="x", inputs={"instruction": "p"}, metrics=[HarborRewardMetric()])
    return build_trials_from_job_dir(job_dir, [task])[0]


def test_harbor_evidence_descriptors_are_typed_absolute_and_described(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    (trial_dir / "artifacts" / "output.txt").parent.mkdir(parents=True)
    (trial_dir / "artifacts" / "output.txt").write_text("done", encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    expected = {
        "trial_dir": ("filesystem", "dir", trial_dir.resolve()),
        "config": ("json", "json", (trial_dir / "config.json").resolve()),
        "json:config.json": ("json", "json", (trial_dir / "config.json").resolve()),
        "result": ("json", "json", (trial_dir / "result.json").resolve()),
        "json:result.json": ("json", "json", (trial_dir / "result.json").resolve()),
        "log:trial.log": ("log", "text", (trial_dir / "trial.log").resolve()),
        "log:verifier/reward.json": ("log", "json", (trial_dir / "verifier" / "reward.json").resolve()),
        "artifact:artifacts/output.txt": ("artifact", None, (trial_dir / "artifacts" / "output.txt").resolve()),
        "artifact:output.txt": ("artifact", None, (trial_dir / "artifacts" / "output.txt").resolve()),
    }
    for name, (kind, evidence_format, path) in expected.items():
        descriptor = trial.get_evidence(name)
        assert descriptor is not None
        assert (descriptor.kind, descriptor.format, descriptor.ref) == (kind, evidence_format, str(path))
        assert isinstance(descriptor.description, str)

    logs = trial.get_evidence("logs")
    final_state = trial.get_evidence("final_state")
    verifier_logs = trial.get_evidence("verifier_logs")
    assert logs is not None
    assert final_state is not None
    assert verifier_logs is not None
    assert (logs.kind, logs.format, logs.ref) == ("logs", "dir", str((trial_dir / "agent").resolve()))
    assert (final_state.kind, final_state.format, final_state.ref) == (
        "filesystem",
        "dir",
        str((trial_dir / "artifacts").resolve()),
    )
    assert (verifier_logs.kind, verifier_logs.format, verifier_logs.ref) == (
        "logs",
        "dir",
        str((trial_dir / "verifier").resolve()),
    )
    assert set(trial.evidence.descriptors if trial.evidence is not None else ()) == {
        "logs",
        "final_state",
        "verifier_logs",
        "trial_dir",
        "config",
        "json:config.json",
        "result",
        "json:result.json",
        "log:trial.log",
        "log:verifier/reward.json",
        "artifact:agent/trajectory.json",
        "artifact:artifacts/output.txt",
        "artifact:output.txt",
    }


def test_harbor_manifest_descriptions_preserve_their_original_paths(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    artifacts_manifest = trial_dir / "artifacts" / "manifest.json"
    artifacts_manifest.parent.mkdir(parents=True)
    artifacts_manifest.write_text("{}", encoding="utf-8")
    root_manifest = trial_dir / "manifest.json"
    root_manifest.write_text("{}", encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    artifact_descriptor = trial.get_evidence("artifact:artifacts/manifest.json")
    root_descriptor = trial.get_evidence("artifact:manifest.json")
    assert artifact_descriptor is not None
    assert root_descriptor is not None
    assert artifact_descriptor.description == (
        "Harbor artifact manifest. Lists collected artifact files and the environment paths they were copied from."
    )
    assert root_descriptor.description == "Collected Harbor artifact manifest.json."


def test_harbor_evidence_keys_preserve_colliding_files_and_noncolliding_aliases(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    paths = [
        "artifacts/traces/x.jsonl",
        "traces/x.jsonl",
        "artifacts/traces/y.jsonl",
        "artifacts/foo.txt",
        "foo.txt",
        "artifacts/only.txt",
    ]
    for relative in paths:
        path = trial_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"resourceSpans": []}\n' if path.suffix == ".jsonl" else relative, encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    expected_refs = {
        "trace:artifacts/traces/x.jsonl": trial_dir / "artifacts/traces/x.jsonl",
        "trace:traces/x.jsonl": trial_dir / "traces/x.jsonl",
        "trace:artifacts/traces/y.jsonl": trial_dir / "artifacts/traces/y.jsonl",
        "trace:traces/y.jsonl": trial_dir / "artifacts/traces/y.jsonl",
        "artifact:artifacts/foo.txt": trial_dir / "artifacts/foo.txt",
        "artifact:foo.txt": trial_dir / "foo.txt",
        "artifact:artifacts/only.txt": trial_dir / "artifacts/only.txt",
        "artifact:only.txt": trial_dir / "artifacts/only.txt",
    }
    for name, path in expected_refs.items():
        descriptor = trial.get_evidence(name)
        assert descriptor is not None
        assert descriptor.ref == str(path.resolve())


def test_otlp_becomes_the_standard_trace_when_both_formats_are_present(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "nested" / "traces"
    traces.mkdir(parents=True)
    otlp = traces / "trace.jsonl"
    atif = traces / "trajectory.atif.json"
    otlp.write_text('{"resourceSpans": []}\n', encoding="utf-8")
    atif.write_text(json.dumps(_atif_trajectory_payload()), encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    standard = trial.get_evidence("trace")
    assert standard is not None
    assert standard.ref == str(otlp.resolve())
    assert standard.format == "otlp"
    assert standard.description == "Agent execution trace JSONL for nested/traces/trace.jsonl."
    assert standard.metadata == {}
    # The ATIF view stays reachable, both by format and through its path key.
    by_format = trial.get_evidence("trace:atif")
    assert by_format is not None
    assert by_format.ref == str(atif.resolve())
    assert trial.get_evidence("trace:nested/traces/trajectory.atif.json") is not None


def test_atif_becomes_the_standard_trace_when_no_otlp_trace_exists(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "traces"
    traces.mkdir()
    atif = traces / "trajectory.atif.json"
    atif.write_text(json.dumps(_atif_trajectory_payload()), encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    standard = trial.get_evidence("trace")
    assert standard is not None
    assert standard.format == "atif"
    assert standard.ref == str(atif.resolve())


@pytest.mark.asyncio
async def test_named_atif_trace_keeps_its_identity_and_validates_lazily(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "traces"
    traces.mkdir()
    atif = traces / "broken.atif.json"
    atif.write_text(json.dumps({"schema_version": "ATIF-v1.7", "steps": []}), encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    extension = trial.get_evidence("trace:traces/broken.atif.json")
    selected = trial.get_evidence("trace")
    assert extension is not None
    assert selected is not None
    assert (extension.kind, extension.format, extension.ref) == ("trace", "atif", str(atif.resolve()))
    assert extension.description == "Agent execution ATIF trajectory for traces/broken.atif.json."
    assert extension.metadata == {}
    assert selected.ref == extension.ref
    assert trial.evidence is not None
    handle = await trial.evidence.trace()
    assert isinstance(handle, ATIFTraceHandle)
    with pytest.raises(ValidationError):
        await handle.trace()


def test_a_trial_with_no_trace_artifact_has_no_standard_trace(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    (trial_dir / "agent" / "trajectory.json").unlink()

    trial = _adapt_evidence_trial(job_dir)

    assert trial.get_evidence("trace") is None
    assert trial.get_evidence("trace:atif") is None
    assert trial.get_evidence("trace:otlp") is None


def test_atif_trajectory_supplies_the_final_answer(tmp_path: Path) -> None:
    trial = _trial_with_trajectory(tmp_path, _atif_trajectory_payload())

    assert trial.output is not None
    assert trial.output.output_text == "204"


def test_non_atif_trajectory_yields_no_final_answer(tmp_path: Path) -> None:
    trial = _trial_with_trajectory(tmp_path, {"not": "atif"})

    assert trial.output is not None
    assert trial.output.output_text is None


def test_final_answer_ignores_trailing_non_agent_steps(tmp_path: Path) -> None:
    payload = _atif_trajectory_payload()
    steps = cast(list[dict[str, object]], payload["steps"])
    assert isinstance(steps, list)
    steps.append({"step_id": 4, "source": "system", "message": "cleanup", "timestamp": "2026-01-01T00:00:03+00:00"})

    trial = _trial_with_trajectory(tmp_path, payload)

    assert trial.output is not None
    assert trial.output.output_text == "204"


def test_empty_final_agent_message_is_not_backfilled_from_earlier_reasoning(tmp_path: Path) -> None:
    # Only the last agent step can be the answer; an earlier one is intermediate reasoning.
    payload = _atif_trajectory_payload()
    steps = cast(list[dict[str, object]], payload["steps"])
    assert isinstance(steps, list)
    steps.append({"step_id": 4, "source": "agent", "message": "", "timestamp": "2026-01-01T00:00:03+00:00"})

    trial = _trial_with_trajectory(tmp_path, payload)

    assert trial.output is not None
    assert trial.output.output_text is None


@pytest.mark.asyncio
async def test_both_trace_formats_are_readable_when_a_trial_emits_both(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "traces"
    traces.mkdir()
    (traces / "trace.jsonl").write_text('{"resourceSpans": []}\n', encoding="utf-8")
    (traces / "trajectory.atif.json").write_text(json.dumps(_atif_trajectory_payload()), encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    assert trial.evidence is not None
    assert isinstance(await trial.evidence.trace(format="atif"), ATIFTraceHandle)
    assert isinstance(await trial.evidence.trace(format="otlp"), OTLPTraceHandle)
    # OTLP is primary, and naming that format reuses its handle rather than reparsing.
    primary = trial.get_evidence("trace")
    assert primary is not None
    assert primary.format == "otlp"
    assert await trial.evidence.trace() is await trial.evidence.trace(format="otlp")


@pytest.mark.asyncio
async def test_atif_stays_readable_by_format_when_it_is_also_the_primary(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "traces"
    traces.mkdir()
    (traces / "trajectory.atif.json").write_text(json.dumps(_atif_trajectory_payload()), encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    assert trial.evidence is not None
    assert isinstance(await trial.evidence.trace(format="atif"), ATIFTraceHandle)


def test_harbors_builtin_atif_dump_is_reachable_by_format(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "traces"
    traces.mkdir()
    (traces / "trace.jsonl").write_text('{"resourceSpans": []}\n', encoding="utf-8")
    dump = trial_dir / "agent" / "trajectory.json"
    dump.write_text(json.dumps(_atif_trajectory_payload()), encoding="utf-8")

    # agent/trajectory.json declares no format in its path, so it reaches trace:atif
    # only through the legacy fallback, and only when it parses as ATIF.
    trial = _adapt_evidence_trial(job_dir)

    atif = trial.get_evidence("trace:atif")
    assert atif is not None
    assert atif.ref == str(dump.resolve())


def _otlp_answer_trace(text: str) -> str:
    span = {
        "traceId": "0" * 32,
        "spanId": "a" * 16,
        "name": "run",
        "startTimeUnixNano": "1",
        "endTimeUnixNano": "9",
        "attributes": [
            {"key": "openinference.span.kind", "value": {"stringValue": "AGENT"}},
            {"key": "output.value", "value": {"stringValue": text}},
        ],
    }
    return json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}) + "\n"


def test_output_text_comes_from_the_otlp_trace_when_the_trial_has_one(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "traces"
    traces.mkdir()
    (traces / "trace.jsonl").write_text(_otlp_answer_trace("otlp answer"), encoding="utf-8")
    (trial_dir / "agent" / "trajectory.json").write_text(json.dumps(_atif_trajectory_payload()), encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    assert trial.output is not None
    assert trial.output.output_text == "otlp answer"


def test_output_text_falls_back_to_atif_when_the_otlp_trace_carries_no_answer(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "traces"
    traces.mkdir()
    # A span tree with no output attribute yields nothing to read, so ATIF still answers.
    (traces / "trace.jsonl").write_text('{"resourceSpans": []}\n', encoding="utf-8")
    (trial_dir / "agent" / "trajectory.json").write_text(json.dumps(_atif_trajectory_payload()), encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    atif_answer = final_agent_message(read_atif(trial_dir / "agent" / "trajectory.json"))
    assert atif_answer
    assert trial.output is not None
    assert trial.output.output_text == atif_answer


def test_output_text_is_absent_when_the_trial_has_no_readable_trace(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    (trial_dir / "agent" / "trajectory.json").unlink()

    trial = _adapt_evidence_trial(job_dir)

    assert trial.output is not None
    assert trial.output.output_text is None


def test_an_unreadable_otlp_trace_does_not_lose_the_atif_answer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "traces"
    traces.mkdir()
    (traces / "trace.jsonl").write_text("{not json\n", encoding="utf-8")
    (trial_dir / "agent" / "trajectory.json").write_text(json.dumps(_atif_trajectory_payload()), encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        trial = _adapt_evidence_trial(job_dir)

    assert "Ignoring unreadable OTLP trace" in caplog.text
    assert trial.output is not None
    assert trial.output.output_text == final_agent_message(read_atif(trial_dir / "agent" / "trajectory.json"))


def test_an_empty_message_envelope_falls_back_to_the_atif_answer(tmp_path: Path) -> None:
    # An OTLP trace whose only output is an envelope with no assistant text is not an answer,
    # so the trial's ATIF trajectory still supplies one.
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "traces"
    traces.mkdir()
    span = {
        "traceId": "0" * 32,
        "spanId": "a" * 16,
        "name": "run",
        "startTimeUnixNano": "1",
        "endTimeUnixNano": "9",
        "attributes": [
            {"key": "openinference.span.kind", "value": {"stringValue": "AGENT"}},
            {"key": "gen_ai.output.messages", "value": {"stringValue": "[]"}},
        ],
    }
    (traces / "trace.jsonl").write_text(
        json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}) + "\n", encoding="utf-8"
    )
    (trial_dir / "agent" / "trajectory.json").write_text(json.dumps(_atif_trajectory_payload()), encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    assert trial.output is not None
    assert trial.output.output_text == final_agent_message(read_atif(trial_dir / "agent" / "trajectory.json"))


@pytest.mark.asyncio
async def test_an_unreadable_otlp_trace_is_not_promoted_over_a_valid_atif_one(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    trial_dir = _write_evidence_trial(job_dir)
    traces = trial_dir / "traces"
    traces.mkdir()
    (traces / "trace.jsonl").write_text("{not json at all\n", encoding="utf-8")
    (trial_dir / "agent" / "trajectory.json").write_text(json.dumps(_atif_trajectory_payload()), encoding="utf-8")

    trial = _adapt_evidence_trial(job_dir)

    primary = trial.get_evidence("trace")
    assert primary is not None
    assert primary.format == "atif"
    assert trial.evidence is not None
    assert isinstance(await trial.evidence.trace(), ATIFTraceHandle)
    # The malformed file is demoted, not hidden.
    assert trial.get_evidence("trace:otlp") is not None


def test_typed_sources_reject_mixed_tasks(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _typed_task_dirs
    from nhx_evals_sdk.agent_eval.runtimes.harbor.tasks import HarborAgentEvalTask

    typed = HarborAgentEvalTask(id="typed", intent="typed", inputs={}, source_dir=tmp_path)
    base = AgentEvalTask(id="base", intent="base", inputs={})
    with pytest.raises(ValueError, match="Cannot mix discovered Harbor tasks") as excinfo:
        _typed_task_dirs([typed, base])
    # The message names the offending plain tasks and both ways out.
    assert "['base']" in str(excinfo.value)
    assert "discover_harbor_tasks()" in str(excinfo.value)
    assert "as_base_task()" in str(excinfo.value)


def test_as_base_task_downcasts_a_discovered_task_for_a_plain_run() -> None:
    # A discovered task cannot be rebuilt through the base model: source_dir is an extra field.
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _task_dirs_for

    task = discover_harbor_tasks(_HELLO_WORLD_DATASET)[0]
    with pytest.raises(ValidationError, match="source_dir"):
        AgentEvalTask.model_validate(dict(task))

    plain = as_base_task(task)

    assert type(plain) is AgentEvalTask
    assert plain.metrics == task.metrics
    assert plain.metadata == task.metadata
    assert as_base_task(plain) is plain
    # A plain run resolves the package through dataset_path, as the error message suggests.
    assert _task_dirs_for(_HELLO_WORLD_DATASET, [plain]) == {plain.id: _HELLO_WORLD_DATASET / "hello-world"}


@pytest.mark.parametrize("constructed", [False, True])
@pytest.mark.parametrize("invalid", ["missing_config", "symlink"])
def test_typed_sources_reject_invalid_directories(tmp_path: Path, constructed: bool, invalid: str) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _typed_task_dirs
    from nhx_evals_sdk.agent_eval.runtimes.harbor.tasks import HarborAgentEvalTask

    source = tmp_path / "task"
    source.mkdir()
    if invalid == "symlink":
        (source / "task.toml").write_text("")
        link = tmp_path / "link"
        link.symlink_to(source, target_is_directory=True)
        source = link
    fields = dict(id="task", intent="task", inputs={}, source_dir=source)
    task = (
        HarborAgentEvalTask.model_construct(id="task", intent="task", inputs={}, source_dir=source)
        if constructed
        else HarborAgentEvalTask.model_validate(fields)
    )
    with pytest.raises(ValueError, match="Invalid Harbor source directory"):
        _typed_task_dirs([task])


# --- env_secrets / env_vars -------------------------------------------------------------------------

_WS_REF = SecretRef("my-workspace/probe-api-key")
_PREFIXED = "MY_WORKSPACE_PROBE_API_KEY"
_BARE = "PROBE_API_KEY"


@pytest.fixture
def clean_probe_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in (_PREFIXED, _BARE, "LLM_API_KEY", "CUSTOM_SRC"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _capture_env_templates(monkeypatch: pytest.MonkeyPatch, captured: list[Mapping[str, str]]) -> None:
    """Replace the native job build, recording the templates ``run_tasks`` computed for it."""
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    def fake(config, _dataset_path, _task_names, *, job_name=None, force_rerun=None, env_templates, job_scopes=()):
        captured.append(dict(env_templates))

        async def run_job() -> None:
            return None

        return config.jobs_dir / (job_name or "job"), run_job

    monkeypatch.setattr(harbor_runtime, "_build_native_job", fake)


def _forced_run_config(tmp_path: Path, **update: object) -> tuple[HarborRuntimeConfig, Path, AgentEvalTask]:
    config, job_dir, task = _seed_cached_job(tmp_path)
    config = HarborRuntimeConfig.model_validate({**config.model_dump(), "force_rerun": True, **update})
    return config, job_dir, task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env", "env_secrets", "expected"),
    [
        ({_PREFIXED: "a"}, {"OPENAI_API_KEY": _WS_REF}, {"OPENAI_API_KEY": f"${{{_PREFIXED}}}"}),
        ({_BARE: "b"}, {"OPENAI_API_KEY": _WS_REF}, {"OPENAI_API_KEY": f"${{{_BARE}}}"}),
        ({_PREFIXED: "a", _BARE: "b"}, {"OPENAI_API_KEY": _WS_REF}, {"OPENAI_API_KEY": f"${{{_PREFIXED}}}"}),
        ({_BARE: "b"}, {"OPENAI_API_KEY": SecretRef("probe-api-key")}, {"OPENAI_API_KEY": f"${{{_BARE}}}"}),
        # A stray export under the agent's key is never read: the template names the secret's source.
        ({_PREFIXED: "a", "LLM_API_KEY": "z"}, {"LLM_API_KEY": _WS_REF}, {"LLM_API_KEY": f"${{{_PREFIXED}}}"}),
    ],
)
async def test_env_secrets_are_templated_from_their_source_without_touching_os_environ(
    tmp_path: Path,
    clean_probe_env: pytest.MonkeyPatch,
    env: dict[str, str],
    env_secrets: dict[str, SecretRef],
    expected: dict[str, str],
) -> None:
    for name, value in env.items():
        clean_probe_env.setenv(name, value)
    config, _job_dir, task = _forced_run_config(tmp_path, env_secrets=env_secrets)
    captured: list[Mapping[str, str]] = []
    _capture_env_templates(clean_probe_env, captured)
    environ_before = dict(os.environ)

    await HarborAgentTaskRunner(config=config).run_tasks([task])

    assert captured == [expected]
    assert dict(os.environ) == environ_before


@pytest.mark.asyncio
async def test_missing_secret_fails_before_the_job_dir_is_touched(
    tmp_path: Path, clean_probe_env: pytest.MonkeyPatch
) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    config, job_dir, task = _forced_run_config(tmp_path, env_secrets={"OPENAI_API_KEY": _WS_REF})
    build = Mock(side_effect=AssertionError("the job was built despite a missing secret"))
    clean_probe_env.setattr(harbor_runtime, "_build_native_job", build)

    with pytest.raises(ValueError, match=r"set the MY_WORKSPACE_PROBE_API_KEY \(or PROBE_API_KEY\) env var"):
        await HarborAgentTaskRunner(config=config).run_tasks([task])

    build.assert_not_called()
    assert any(job_dir.rglob("result.json")), "force_rerun must not have cleared completed trials"


class _FixedSource:
    def env_var_for(self, secret_ref: SecretRef, env_name: str) -> str:
        return "CUSTOM_SRC"


class _ValueOnlyResolver:
    async def resolve_secret(self, secret_ref: SecretRef) -> str | None:
        return "value"


@pytest.mark.asyncio
async def test_constructor_secret_resolver_is_used(tmp_path: Path, clean_probe_env: pytest.MonkeyPatch) -> None:
    config, _job_dir, task = _forced_run_config(tmp_path, env_secrets={"OPENAI_API_KEY": _WS_REF})
    captured: list[Mapping[str, str]] = []
    _capture_env_templates(clean_probe_env, captured)

    await HarborAgentTaskRunner(config=config, secret_resolver=_FixedSource()).run_tasks([task])

    assert captured == [{"OPENAI_API_KEY": "${CUSTOM_SRC}"}]


def test_a_resolver_that_cannot_name_an_env_var_is_refused_at_construction(tmp_path: Path) -> None:
    config = HarborRuntimeConfig(jobs_dir=tmp_path, env_secrets={"OPENAI_API_KEY": _WS_REF})
    value_only = cast(Any, _ValueOnlyResolver())

    with pytest.raises(TypeError, match="_ValueOnlyResolver can't name an env var"):
        HarborAgentTaskRunner(config=config, secret_resolver=value_only)
    # Without env_secrets the resolver is never consulted.
    HarborAgentTaskRunner(config=HarborRuntimeConfig(jobs_dir=tmp_path), secret_resolver=value_only)


@pytest.mark.asyncio
async def test_a_reused_runner_looks_secrets_up_on_every_execution(
    tmp_path: Path, clean_probe_env: pytest.MonkeyPatch
) -> None:
    config, _job_dir, task = _forced_run_config(tmp_path, env_secrets={"OPENAI_API_KEY": _WS_REF})
    captured: list[Mapping[str, str]] = []
    _capture_env_templates(clean_probe_env, captured)
    runner = HarborAgentTaskRunner(config=config)

    clean_probe_env.setenv(_PREFIXED, "a")
    await runner.run_tasks([task])
    clean_probe_env.delenv(_PREFIXED)
    clean_probe_env.setenv(_BARE, "b")
    await runner.run_tasks([task])
    clean_probe_env.delenv(_BARE)
    with pytest.raises(ValueError, match="is not found"):
        await runner.run_tasks([task])

    assert captured == [{"OPENAI_API_KEY": f"${{{_PREFIXED}}}"}, {"OPENAI_API_KEY": f"${{{_BARE}}}"}]


@pytest.mark.asyncio
async def test_a_cache_hit_needs_no_credentials(tmp_path: Path, clean_probe_env: pytest.MonkeyPatch) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import _cache_stamp, _write_cache_stamp

    config, job_dir, task = _seed_cached_job(tmp_path)
    config = config.model_copy(update={"env_secrets": {"OPENAI_API_KEY": _WS_REF}})
    _write_cache_stamp(job_dir, _cache_stamp(config, Path(str(task.metadata["harbor_dataset_path"])), [task]))
    calls: list[bool] = []
    _spy_on_run_job(clean_probe_env, calls)

    trials = await HarborAgentTaskRunner(config=config).run_tasks([task])

    assert calls == [] and len(trials) == 1


@pytest.mark.asyncio
async def test_concurrent_runs_template_their_own_sources(tmp_path: Path, clean_probe_env: pytest.MonkeyPatch) -> None:
    clean_probe_env.setenv("TEAM_A_PROBE_API_KEY", "a")
    clean_probe_env.setenv("TEAM_B_PROBE_API_KEY", "b")
    config_a, _, task_a = _forced_run_config(tmp_path / "a", env_secrets={"K": SecretRef("team-a/probe-api-key")})
    config_b, _, task_b = _forced_run_config(tmp_path / "b", env_secrets={"K": SecretRef("team-b/probe-api-key")})
    captured: list[Mapping[str, str]] = []
    _capture_env_templates(clean_probe_env, captured)
    environ_before = dict(os.environ)

    await asyncio.gather(
        HarborAgentTaskRunner(config=config_a).run_tasks([task_a]),
        HarborAgentTaskRunner(config=config_b).run_tasks([task_b]),
    )

    assert sorted(t["K"] for t in captured) == ["${TEAM_A_PROBE_API_KEY}", "${TEAM_B_PROBE_API_KEY}"]
    assert dict(os.environ) == environ_before


def test_build_native_job_requires_templates_for_exactly_the_env_secrets(tmp_path: Path) -> None:
    config = HarborRuntimeConfig(jobs_dir=tmp_path, env_secrets={"OPENAI_API_KEY": _WS_REF})
    with pytest.raises(ValueError, match="don't match env_secrets keys"):
        _build_native_job(config, tmp_path / "dataset", None, job_name="j", env_templates={})


@pytest.mark.asyncio
async def test_harbor_task_containers_have_a_docker_host_gateway_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    created: list[Any] = []

    class FakeJob(_HookableJob):
        @classmethod
        async def create(cls, job_config: Any) -> "FakeJob":
            created.append(job_config)
            return cls()

        async def run(self) -> None:
            return None

    monkeypatch.setattr(harbor_runtime, "_create_harbor_job", FakeJob.create)
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs")
    _, run_job = _build_native_job(config, tmp_path / "dataset", None, job_name="j", env_templates={})
    await run_job()

    overrides = created[0].environment.extra_docker_compose
    assert len(overrides) == 1
    compose = yaml.safe_load(overrides[0].read_text())
    assert compose == {"services": {"main": {"extra_hosts": {"host.docker.internal": "host-gateway"}}}}


def _harbor_task(root: Path, name: str, toml: str = "") -> None:
    task = root / name
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "environment" / "Dockerfile").write_text("FROM python:3.13-slim\n")
    (task / "tests" / "test.sh").write_text("#!/usr/bin/env bash\n")
    (task / "instruction.md").write_text("Do it.\n")
    (task / "task.toml").write_text(f'schema_version = "1.1"\n\n[task]\nname = "probe/{name}"\n{toml}')


async def _created_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dataset: Path
) -> list[tuple[str, Path, Any, list[str]]]:
    """Run a native job over ``dataset`` with Harbor's Job faked: ``(name, parent, task filter, overlays)`` per job."""
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    created: list[Any] = []

    class FakeJob(_HookableJob):
        @classmethod
        async def create(cls, job_config: Any) -> "FakeJob":
            created.append(job_config)
            return cls()

        async def run(self) -> None:
            return None

    monkeypatch.setattr(harbor_runtime, "_create_harbor_job", FakeJob.create)
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", agent_name="oracle")
    _, run_job = _build_native_job(config, dataset, None, job_name="j", env_templates={})
    await run_job()
    return [
        (
            job.job_name,
            Path(job.jobs_dir),
            job.datasets[0].task_names,
            [Path(overlay).name for overlay in job.environment.extra_docker_compose],
        )
        for job in created
    ]


CONTAINER_ALIAS = "host-gateway.yaml"
SIDECAR_ALIAS = "host-gateway-sidecar.yaml"

RESTRICTED_TASKS = [
    # Harbor attaches the task container to its egress sidecar's network, and Docker refuses extra_hosts there.
    '\n[environment]\nnetwork_mode = "allowlist"\nallowed_hosts = ["example.com"]\n',
    '\n[environment]\nnetwork_mode = "no-network"\n',
    '\n[agent]\nnetwork_mode = "no-network"\n',
    # A verifier sharing the agent's container restricts that container too.
    '\n[verifier]\nnetwork_mode = "no-network"\n',
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "toml",
    [
        "",
        # In its own container, a restricted verifier leaves the agent's container public.
        '\n[verifier]\nenvironment_mode = "separate"\nnetwork_mode = "no-network"\n',
    ],
)
async def test_an_all_public_selection_runs_as_one_job_with_the_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml: str
) -> None:
    dataset = tmp_path / "dataset"
    _harbor_task(dataset, "open")
    _harbor_task(dataset, "probe", toml)

    jobs = await _created_jobs(tmp_path, monkeypatch, dataset)

    assert jobs == [("j", tmp_path / "jobs", None, [CONTAINER_ALIAS])]


@pytest.mark.asyncio
@pytest.mark.parametrize("toml", RESTRICTED_TASKS)
async def test_a_mixed_selection_runs_its_restricted_tasks_as_a_job_with_the_alias_on_the_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml: str
) -> None:
    dataset = tmp_path / "dataset"
    _harbor_task(dataset, "open")
    _harbor_task(dataset, "probe", toml)

    jobs = await _created_jobs(tmp_path, monkeypatch, dataset)

    job_dir = tmp_path / "jobs" / "j"
    assert jobs == [
        (HOST_ALIAS_JOB, job_dir, ["open"], [CONTAINER_ALIAS]),
        (NETWORK_RESTRICTED_JOB, job_dir, ["probe"], [SIDECAR_ALIAS]),
    ]
    marker = json.loads((job_dir / HARBOR_SPLIT_MARKER).read_text())
    assert marker == {"jobs": [HOST_ALIAS_JOB, NETWORK_RESTRICTED_JOB]}


@pytest.mark.asyncio
async def test_an_all_restricted_selection_runs_as_one_job_with_the_alias_on_the_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = tmp_path / "dataset"
    _harbor_task(dataset, "probe", RESTRICTED_TASKS[0])

    jobs = await _created_jobs(tmp_path, monkeypatch, dataset)

    assert jobs == [("j", tmp_path / "jobs", None, [SIDECAR_ALIAS])]


def test_the_sidecar_overlay_aliases_the_host_on_harbors_egress_sidecar() -> None:
    import yaml
    from harbor.environments.docker.docker import (  # ty: ignore[unresolved-import,unused-ignore-comment]
        DockerEnvironment,
    )
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime

    compose = yaml.safe_load(Path(runtime.__file__).with_name(SIDECAR_ALIAS).read_text())

    assert compose == {
        "services": {
            DockerEnvironment._EGRESS_CONTROL_SERVICE_NAME: {"extra_hosts": {"host.docker.internal": "host-gateway"}}
        }
    }


@pytest.mark.asyncio
async def test_a_task_harbor_cant_load_runs_the_selection_as_one_job_without_an_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    # A sidecar overlay on a task Harbor ends up running without a sidecar would break its compose project.
    dataset = tmp_path / "dataset"
    _harbor_task(dataset, "open")
    _harbor_task(dataset, "probe", RESTRICTED_TASKS[0])
    _harbor_task(dataset, "unknown")
    plan = harbor_runtime._trial_network_plan

    def fail_for_unknown(task_config: Any, *args: Any, **kwargs: Any) -> Any:
        if task_config.task.name == "probe/unknown":
            raise ValueError("unclassifiable")
        return plan(task_config, *args, **kwargs)

    monkeypatch.setattr(harbor_runtime, "_trial_network_plan", fail_for_unknown)

    jobs = await _created_jobs(tmp_path, monkeypatch, dataset)

    assert jobs == [("j", tmp_path / "jobs", None, [])]


@pytest.mark.asyncio
async def test_split_job_task_filters_select_folder_names_literally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harbor.job import DatasetConfig  # ty: ignore[unresolved-import,unused-ignore-comment]

    # Harbor reads task names as fnmatch patterns, so an unescaped "probe[1]" would also select "probe1".
    dataset = tmp_path / "dataset"
    _harbor_task(dataset, "probe1")
    _harbor_task(dataset, "probe[1]", RESTRICTED_TASKS[0])
    toml = dataset / "probe[1]" / "task.toml"
    toml.write_text(toml.read_text().replace('"probe/probe[1]"', '"probe/bracketed"'))  # brackets aren't valid here

    jobs = await _created_jobs(tmp_path, monkeypatch, dataset)

    selected = {
        name: {entry.path for entry in await DatasetConfig(path=dataset, task_names=task_names).get_task_configs()}
        for name, _, task_names, _ in jobs
    }
    assert selected == {HOST_ALIAS_JOB: {dataset / "probe1"}, NETWORK_RESTRICTED_JOB: {dataset / "probe[1]"}}


def test_a_split_job_dir_yields_the_trials_of_both_harbor_jobs(tmp_path: Path) -> None:
    job_dir = tmp_path / "j"
    write_harbor_trial_result(job_dir / HOST_ALIAS_JOB / "open__a", task_name="probe/open", rewards={"reward": 1})
    write_harbor_trial_result(
        job_dir / NETWORK_RESTRICTED_JOB / "probe__b", task_name="probe/probe", rewards={"reward": 0}
    )
    # Each Harbor job also writes its own aggregate result.json, which is not a trial.
    (job_dir / HOST_ALIAS_JOB / "result.json").write_text("{}")
    (job_dir / HARBOR_SPLIT_MARKER).write_text(json.dumps({"jobs": [HOST_ALIAS_JOB, NETWORK_RESTRICTED_JOB]}))
    tasks = [
        AgentEvalTask(id=task_id, intent="x", inputs={"instruction": "x"}, metrics=[HarborRewardMetric()])
        for task_id in ("probe/open", "probe/probe")
    ]

    trials = build_trials_from_job_dir(job_dir, tasks)

    assert sorted(trial.task_id for trial in trials) == ["probe/open", "probe/probe"]


@pytest.mark.parametrize("marker", [{"jobs": None}, {"jobs": "host-alias"}, {"jobs": [""]}, {"jobs": [1]}])
def test_a_malformed_split_marker_reads_the_job_dir_as_one_harbor_job(tmp_path: Path, marker: object) -> None:
    job_dir = tmp_path / "j"
    write_harbor_trial_result(job_dir / "open__a", task_name="probe/open", rewards={"reward": 1})
    (job_dir / HARBOR_SPLIT_MARKER).write_text(json.dumps(marker))
    task = AgentEvalTask(id="probe/open", intent="x", inputs={"instruction": "x"}, metrics=[HarborRewardMetric()])

    trials = build_trials_from_job_dir(job_dir, [task])

    assert [trial.task_id for trial in trials] == ["probe/open"]


@pytest.mark.asyncio
async def test_a_split_job_dir_rerun_as_one_job_is_discarded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dataset = tmp_path / "dataset"
    _harbor_task(dataset, "open")
    job_dir = tmp_path / "jobs" / "j"
    (job_dir / HOST_ALIAS_JOB).mkdir(parents=True)
    (job_dir / HARBOR_SPLIT_MARKER).write_text(json.dumps({"jobs": [HOST_ALIAS_JOB, NETWORK_RESTRICTED_JOB]}))

    await _created_jobs(tmp_path, monkeypatch, dataset)

    assert not (job_dir / HARBOR_SPLIT_MARKER).exists()
    assert not (job_dir / HOST_ALIAS_JOB).exists()


@pytest.mark.asyncio
async def test_a_single_harbor_job_dir_rerun_as_a_split_is_discarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Harbor keeps a single job's config.json and trials at the top of the job dir; the split must not run on top.
    dataset = tmp_path / "dataset"
    _harbor_task(dataset, "open")
    _harbor_task(dataset, "probe", RESTRICTED_TASKS[0])
    job_dir = tmp_path / "jobs" / "j"
    (job_dir / "open__old").mkdir(parents=True)
    (job_dir / "config.json").write_text("{}")

    jobs = await _created_jobs(tmp_path, monkeypatch, dataset)

    assert [name for name, *_ in jobs] == [HOST_ALIAS_JOB, NETWORK_RESTRICTED_JOB]
    assert not (job_dir / "config.json").exists()
    assert not (job_dir / "open__old").exists()
    assert (job_dir / HARBOR_SPLIT_MARKER).exists()


@pytest.mark.asyncio
async def test_env_vars_are_literals_for_the_agent_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.harbor import runtime as harbor_runtime

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", env_vars={"DOCKER_HOST": "tcp://agent-only:2375"})
    created: list[Any] = []

    class FakeJob(_HookableJob):
        @classmethod
        async def create(cls, job_config: Any) -> "FakeJob":
            created.append(job_config)
            assert "DOCKER_HOST" not in os.environ
            return cls()

        async def run(self) -> None:
            return None

    monkeypatch.setattr(harbor_runtime, "_create_harbor_job", FakeJob.create)
    _, run_job = _build_native_job(config, tmp_path / "dataset", None, job_name="j", env_templates={})
    await run_job()

    assert created[0].agents[0].env == {"DOCKER_HOST": "tcp://agent-only:2375"}
    assert "DOCKER_HOST" not in os.environ


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env_vars", [{"X": "${WORKER_VAR}"}, {"TOKENIZERS_PARALLELISM": "false"}, {"MODEL_CREDS": "sk-not-a-real-key-01"}]
)
async def test_run_refuses_env_vars_injected_after_validation(tmp_path: Path, env_vars: dict[str, str]) -> None:
    config = HarborRuntimeConfig(jobs_dir=tmp_path / "jobs", job_name="j").model_copy(
        update={"env_vars": env_vars, "force_rerun": True}
    )
    completed = tmp_path / "jobs" / "j" / "trial"
    completed.mkdir(parents=True)
    (completed / "result.json").write_text("{}", encoding="utf-8")
    _, run_job = _build_native_job(config, tmp_path / "dataset", None, job_name="j", env_templates={})

    with pytest.raises(ValueError, match="env_vars"):
        await run_job()

    assert (completed / "result.json").exists()


def test_agent_env_from_host_is_gone() -> None:
    with pytest.raises(ValidationError, match="extra_forbidden|Extra inputs are not permitted"):
        HarborRuntimeConfig.model_validate({"agent_env_from_host": ["OPENAI_API_KEY"]})


@pytest.mark.parametrize(
    "fields",
    [{"env_vars": {"MODEL_CREDS": "sk-not-a-real-key-0123"}}, {"agent_kwargs": {"api_key": "sk-not-a-real-key-0123"}}],
)
def test_config_errors_do_not_echo_the_credential(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError) as excinfo:
        HarborRuntimeConfig.model_validate(fields)
    assert "sk-not-a-real-key-0123" not in str(excinfo.value)


def test_a_cache_stamp_from_an_older_version_is_stale(tmp_path: Path) -> None:
    """Existing job dirs re-run once after a stamp version bump, rather than serving results from other inputs."""
    from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import (
        CACHE_STAMP_FILENAME,
        CACHE_STAMP_VERSION,
        _cache_is_stale,
        _cache_stamp,
    )

    config, job_dir, task = _seed_cached_job(tmp_path)
    dataset_path = Path(str(task.metadata["harbor_dataset_path"]))
    stamp_file = job_dir / CACHE_STAMP_FILENAME
    assert _cache_is_stale(job_dir, _cache_stamp(config, dataset_path, [task])) is False

    stamp_file.write_text(json.dumps({**json.loads(stamp_file.read_text()), "version": CACHE_STAMP_VERSION - 1}))

    assert _cache_is_stale(job_dir, _cache_stamp(config, dataset_path, [task])) is True
