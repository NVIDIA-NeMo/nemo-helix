# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for jobs.result_persistence: target-trait mapping + best-effort record writes.

These cover the pure mapping helpers and the persist_* entry points. The record goes to the Evals job-runtime
result route over the real typed client and an ``httpx.MockTransport``; the module's isolated-client runner is
replaced at its usage site so the mock transport survives.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx
import pytest
from nemo_evals.api.schemas import AgentEvalResultSummary, AgentRef
from nemo_evals.entities import AgentEvalResultEntity, EvaluateResultEntity
from nemo_evals.jobs import result_persistence
from nemo_evals.jobs.agent_spec import (
    AgentTarget,
    FabricConfigSource,
    FabricRunnerTarget,
    GymAgentSource,
    GymRunnerTarget,
    HarborImportedAgentSource,
    HarborRunnerTarget,
    ModelTarget,
    RegisteredAgentSource,
)
from nemo_evals.jobs.result_persistence import (
    _agent_target_fields,
    _row_target_fields,
    _safe_target_url,
    persist_agent_eval_result,
    persist_evaluate_result,
)
from nemo_evals.result_reports import AgentEvalResultReport, EvaluateResultReport
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.job_context import JobContext, StoragePaths
from nemo_helix_plugin.job_results import LocalJobResults
from nhx_evals_sdk.agent_eval.results import AgentEvalMetricOutputCoverage, AgentEvalResult, AgentEvalSummary
from nhx_evals_sdk.enums import AgentFormat
from nhx_evals_sdk.values import Agent, GenericAgent, Model
from nhx_evals_sdk.values.results import AggregatedMetricResult, EvaluationResult


def _model() -> Model:
    return Model(url="https://model.test/v1/chat/completions", name="my-model")


def _agent() -> Agent:
    return GenericAgent(
        url="http://agent.test",
        name="my-agent",
        format=AgentFormat.GENERIC,
        body={"question": "{{item.prompt}}"},
        response_path="$.answer",
    )


# ---- target-trait mapping --------------------------------------------------


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (ModelTarget(model=_model()), ("model", "my-model", "https://model.test/v1/chat/completions")),
        (AgentTarget(agent=_agent()), ("agent", "my-agent", "http://agent.test")),
        (
            FabricRunnerTarget(
                source=FabricConfigSource(
                    config={"metadata": {"name": "a"}, "harness": {"adapter_id": "nvidia.fabric.codex"}},
                    model="openai/gpt-5.4",
                )
            ),
            ("fabric", "openai/gpt-5.4", None),
        ),
        (
            FabricRunnerTarget(
                source=RegisteredAgentSource(agent=AgentRef(root="dev/calculator-agent")),
                resolved_config={"harness": {"adapter_id": "x"}},
            ),
            ("fabric", "calculator-agent", None),
        ),
        (
            GymRunnerTarget(
                source=GymAgentSource(component="simple_agent", config="conf/agent.yaml"), resources_server="mcqa"
            ),
            ("gym", "simple_agent", None),
        ),
        (
            GymRunnerTarget(
                source=RegisteredAgentSource(agent=AgentRef(root="dev/calculator-agent")),
                resources_server="mcqa",
                resolved_config={"harness": {"adapter_id": "x"}},
            ),
            ("gym", "calculator-agent", None),  # not the shared platform component name
        ),
        (HarborRunnerTarget(), ("harbor", "oracle", None)),
        (
            HarborRunnerTarget(source=HarborImportedAgentSource(import_path="wrapper:Agent")),
            ("harbor", "wrapper:Agent", None),
        ),
        (
            HarborRunnerTarget(
                source=RegisteredAgentSource(agent=AgentRef(root="dev/calculator-agent")),
                agent_kwargs={"fabric_config": {"harness": {"adapter_id": "x"}}},
            ),
            ("harbor", "calculator-agent", None),  # not the shared FabricInstalledAgent import path
        ),
        (None, (None, None, None)),
    ],
)
def test_agent_target_fields(target, expected) -> None:
    assert _agent_target_fields(target) == expected


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (_model(), ("model", "my-model", "https://model.test/v1/chat/completions")),
        (_agent(), ("agent", "my-agent", "http://agent.test")),
        (None, (None, None, None)),
    ],
)
def test_row_target_fields(target, expected) -> None:
    assert _row_target_fields(target) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # Plain endpoints round-trip unchanged.
        ("https://model.test/v1/chat/completions", "https://model.test/v1/chat/completions"),
        ("http://agent.test:8080/infer", "http://agent.test:8080/infer"),
        # Userinfo (credentials) is stripped from the netloc. Assembled from parts so no literal
        # basic-auth userinfo appears contiguously in source (the secret scanner flags that pattern).
        ("https://" + "u:p" + "@model.test/v1", "https://model.test/v1"),
        # Sensitive query values are redacted; benign ones survive.
        ("https://model.test/v1?api_key=sekret&region=us", "https://model.test/v1?api_key=REDACTED&region=us"),
        ("https://model.test/v1?access_token=abc&x=1", "https://model.test/v1?access_token=REDACTED&x=1"),
        # Unparseable / host-less inputs are omitted rather than stored raw.
        ("not a url", None),
        (None, None),
    ],
)
def test_safe_target_url_strips_credentials(url, expected) -> None:
    assert _safe_target_url(url) == expected


# ---- persist_* record construction + best-effort write ---------------------

_RUNTIME = "/apis/evals/v2/workspaces/dev/job-runtime/jobs"
_ATTEMPT = "att-2"
_AGENT_REF = f"dev/job-fileset-job-1#results/{_ATTEMPT}/agent-eval-results"
_EVAL_REF = f"dev/job-fileset-job-2#results/{_ATTEMPT}/evaluation-results"

Handler = Callable[[httpx.Request], Awaitable[httpx.Response]]


class _Evals:
    """The Evals result routes as a Job sees them: every request, each answered by the next scripted outcome."""

    def __init__(self, *outcomes: int | Exception | Handler) -> None:
        self.requests: list[httpx.Request] = []
        self._outcomes = list(outcomes)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        outcome = self._outcomes.pop(0) if self._outcomes else 200
        if isinstance(outcome, Exception):
            raise outcome
        if not isinstance(outcome, int):
            return await outcome(request)
        body = json.loads(request.content) | {"name": "job", "workspace": "dev", "job_id": "job"}
        return httpx.Response(outcome, json=body if outcome == 200 else {"detail": "refused"})

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


@pytest.fixture
def evals(monkeypatch: pytest.MonkeyPatch) -> Callable[..., tuple[_Evals, AsyncNemoClient]]:
    """A Job's async client whose requests reach ``_Evals``; the isolated-client runner runs ``fn`` on it as is."""

    def runner(client: AsyncNemoClient, fn: Callable[[AsyncNemoClient], Coroutine[Any, Any, Any]]) -> Any:
        return asyncio.run(fn(client))

    monkeypatch.setattr(result_persistence, "run_with_isolated_async_client", runner)

    def make(*outcomes: int | Exception | Handler) -> tuple[_Evals, AsyncNemoClient]:
        routes = _Evals(*outcomes)
        transport = httpx.MockTransport(routes)
        client = AsyncNemoClient(base_url="http://platform.test", http_client=httpx.AsyncClient(transport=transport))
        return routes, client

    return make


def _ctx(tmp_path: Path, job_id: str | None, attempt_id: str | None = _ATTEMPT) -> JobContext:
    storage = StoragePaths(ephemeral=tmp_path / "e", persistent=tmp_path / "p")
    storage.ephemeral.mkdir()
    storage.persistent.mkdir()
    return JobContext(
        workspace="dev",
        storage=storage,
        results=LocalJobResults(root=storage.persistent / "results"),
        job_id=job_id,
        attempt_id=attempt_id,
    )


_SUMMARY = AgentEvalSummary(
    task_count=2,
    trial_count=4,
    score_count=4,
    error_count=1,
    error_trial_ids={"ConnectError": ["t3"]},
    metric_coverage={"accuracy": {"score": AgentEvalMetricOutputCoverage(total=4, scored=3, failed=1)}},
)


def _agent_result() -> AgentEvalResult:
    return AgentEvalResult(run_id="run-1", tasks=[], trials=[], scores=[], summary=_SUMMARY)


def _eval_result() -> EvaluationResult:
    return EvaluationResult(row_scores=[], aggregate_scores=AggregatedMetricResult(scores=[]))


def _persist_agent(tmp_path: Path, client: AsyncNemoClient | None, **ctx: Any) -> None:
    persist_agent_eval_result(
        _agent_result(),
        target=FabricRunnerTarget(
            source=FabricConfigSource(
                config={"metadata": {"name": "a"}, "harness": {"adapter_id": "nvidia.fabric.codex"}},
                model="openai/gpt-5.4",
            )
        ),
        ctx=_ctx(tmp_path, ctx.pop("job_id", "job-1"), **ctx),
        bundle_ref=_AGENT_REF,
        async_client=client,
    )


def test_persist_agent_eval_result_sends_the_record_to_the_result_route(tmp_path: Path, evals) -> None:
    routes, client = evals()
    _persist_agent(tmp_path, client)

    (request,) = routes.requests
    assert (request.method, request.url.path) == ("PUT", f"{_RUNTIME}/job-1/agent-eval-result")
    (body,) = routes.bodies
    # The record's name, workspace and job_id come from the path; the body is its content.
    assert not {"name", "workspace", "job_id"} & body.keys()
    report = AgentEvalResultReport.model_validate(body)
    assert (report.target_kind, report.target_name, report.target_url) == ("fabric", "openai/gpt-5.4", None)
    assert report.bundle_ref == _AGENT_REF
    # The summary rollup is copied under its own names; the per-trial tables stay in the bundle.
    assert report.summary == AgentEvalResultSummary(
        task_count=2, trial_count=4, score_count=4, error_count=1, metric_coverage=_SUMMARY.metric_coverage
    )
    entity = report.entity(name="job-1", workspace="dev")
    assert isinstance(entity, AgentEvalResultEntity) and entity.job_id == "job-1"


@pytest.mark.parametrize("gym_version", [None, "0.7.1"])
def test_a_gym_runs_record_carries_the_version_it_chose(tmp_path: Path, evals, gym_version: str | None) -> None:
    routes, client = evals()
    persist_agent_eval_result(
        _agent_result(),
        target=GymRunnerTarget(
            source=GymAgentSource(component="simple_agent", config="conf/agent.yaml"),
            resources_server="mcqa",
            gym_version=gym_version,
        ),
        ctx=_ctx(tmp_path, "job-1"),
        bundle_ref=_AGENT_REF,
        async_client=client,
    )

    (body,) = routes.bodies
    # An Evals service from before the field refuses unknown ones, so a run that chose no version must not send it.
    assert body.get("gym_version") == gym_version
    assert ("gym_version" in body) is (gym_version is not None)
    assert AgentEvalResultReport.model_validate(body).entity(name="job-1", workspace="dev").gym_version == gym_version


def test_persist_evaluate_result_sends_dataset_and_metric_types(tmp_path: Path, evals) -> None:
    routes, client = evals()
    persist_evaluate_result(
        _eval_result(),
        target=_model(),
        dataset_ref="dev/my-dataset",
        metric_types=["exact_match"],
        ctx=_ctx(tmp_path, "job-2"),
        bundle_ref=_EVAL_REF,
        async_client=client,
    )

    (request,) = routes.requests
    assert request.url.path == f"{_RUNTIME}/job-2/evaluate-result"
    report = EvaluateResultReport.model_validate(routes.bodies[0])
    assert (report.target_kind, report.dataset_ref, report.metric_types) == ("model", "dev/my-dataset", ["exact_match"])
    assert (report.row_count, report.error_row_count) == (0, 0)
    assert isinstance(report.entity(name="job-2", workspace="dev"), EvaluateResultEntity)


_RECORD: dict[str, Any] = {"name": "job-3", "workspace": "dev", "job_id": "job-3", "target_kind": "model"}
_RECORD |= {
    "target_name": "m",
    "target_url": "http://m",
    "scores": AggregatedMetricResult(scores=[]),
    "bundle_ref": _EVAL_REF,
}


@pytest.mark.parametrize(
    "entity",
    [
        AgentEvalResultEntity(
            **_RECORD,
            summary=AgentEvalResultSummary(
                task_count=1, trial_count=2, score_count=2, error_count=0, metric_coverage={}
            ),
            gym_version="0.7.1",
        ),
        EvaluateResultEntity(**_RECORD, dataset_ref="dev/ds", metric_types=["f1"], row_count=3, error_row_count=1),
    ],
    ids=["agent-eval", "evaluate"],
)
def test_a_report_carries_every_field_of_its_record(entity: AgentEvalResultEntity | EvaluateResultEntity) -> None:
    report = (
        AgentEvalResultReport.of(entity)
        if isinstance(entity, AgentEvalResultEntity)
        else EvaluateResultReport.of(entity)
    )
    assert report.entity(name="job-3", workspace="dev") == entity


def test_persist_skips_when_no_job_id(tmp_path: Path, evals) -> None:
    routes, client = evals()
    # Without a job id, there is no run to key the result on, so skip.
    _persist_agent(tmp_path, client, job_id=None)
    assert routes.requests == []


def test_persist_skips_when_no_async_client(tmp_path: Path) -> None:
    # No async SDK injected (offline run): persistence is skipped; must not raise.
    persist_evaluate_result(
        _eval_result(),
        target=None,
        dataset_ref=None,
        metric_types=[],
        ctx=_ctx(tmp_path, "job-3"),
        bundle_ref="x",
        async_client=None,
    )


def test_an_earlier_attempts_result_is_not_sent(tmp_path: Path, evals, caplog: pytest.LogCaptureFixture) -> None:
    """A rerun's save() returns the earlier attempt's result (one per Job-wide name): the route would refuse it."""
    routes, client = evals()
    _persist_agent(tmp_path, client, attempt_id="att-3")
    assert routes.requests == []
    assert "earlier attempt" in caplog.text


@pytest.mark.parametrize(
    "first",
    [503, 502, 504, httpx.ConnectError("refused")],
    ids=["503", "502", "504", "transport error"],
)
def test_an_unavailable_evals_is_retried_once(tmp_path: Path, evals, first) -> None:
    routes, client = evals(first, 200)
    _persist_agent(tmp_path, client)
    assert len(routes.requests) == 2


@pytest.mark.parametrize("status", [500, 403, 404, 409, 422])
def test_a_refusal_or_server_error_is_logged_never_retried(
    tmp_path: Path, evals, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    routes, client = evals(status, 200)
    # The eval already succeeded and the bundle is saved; a refused record must not fail the job.
    _persist_agent(tmp_path, client)
    assert len(routes.requests) == 1
    assert "Failed to persist result entity 'job-1'" in caplog.text


def test_an_unavailable_evals_after_its_retry_is_logged(tmp_path: Path, evals, caplog) -> None:
    routes, client = evals(503, 503, 200)
    _persist_agent(tmp_path, client)
    assert len(routes.requests) == 2
    assert "Failed to persist result entity" in caplog.text


async def _hang(request: httpx.Request) -> httpx.Response:
    await asyncio.sleep(60)
    raise AssertionError("unreachable")


async def _unavailable_for_a_while(request: httpx.Request) -> httpx.Response:
    return httpx.Response(503, headers={"Retry-After": "60"})


@pytest.mark.parametrize("outcome", [_hang, _unavailable_for_a_while], ids=["hangs", "503 with slow backoff"])
def test_the_whole_write_is_bounded_by_the_record_deadline(
    tmp_path: Path, evals, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, outcome
) -> None:
    monkeypatch.setattr(result_persistence, "RECORD_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(result_persistence, "_RECORD_RETRY", RetryPolicy(max_retries=1, backoff_base=60.0))
    routes, client = evals(outcome, outcome)
    started = time.monotonic()
    _persist_agent(tmp_path, client)
    assert time.monotonic() - started < 5
    assert len(routes.requests) >= 1
    assert "Failed to persist result entity" in caplog.text
