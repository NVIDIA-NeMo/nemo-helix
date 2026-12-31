# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Accepted Job attempts and the real gateway OTLP, Intake HTTP, and bundle contracts."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from nemo_evals.gateway.routing import JUDGE_SCORE, JUDGE_THRESHOLD, ROUTER_OUTCOME, ROUTER_SESSION, SELECTED_MODEL
from nemo_evals.gateway.spans import JOB_ATTEMPT_ATTRIBUTE, CallerSpan, call_span
from nemo_evals.gateway.tokens import TrialClaims
from nemo_evals.gateway.usage import TokenUsage
from nemo_evals.jobs.harbor_scoring import harbor_scoring_task
from nemo_evals.taskset_runs import model_usage
from nemo_evals.taskset_runs.bundle_writer import write_taskset_bundle
from nemo_evals.taskset_runs.model_usage import UsageSource, load_model_usage, read_model_usage
from nemo_evals.taskset_runs.specs import AcceptedTaskOutput, TasksetBundleSpec
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.schema import Page, PaginationData
from nhx.intake.spans.api.dependencies import get_spans_service, require_workspace_access
from nhx.intake.spans.api.spans import router
from nhx.intake.spans.domain import IntakeSpan
from nhx.intake.spans.ingest.otlp import _span_to_domain
from nhx.testing.client import mock_async_nemo_client
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import build_trials_from_job_dir
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial

RUN = "run-0123456789abcdef"
TRIAL = "test__abc"
SESSION = f"{RUN}-task-0:{TRIAL}"
TRACE = sha256(SESSION.encode()).hexdigest()[:32]
ATTEMPT = "att"
ROOT = f"results/{ATTEMPT}/agent-eval-results"
REF = f"default/task-files#{ROOT}"
NOW = datetime(2026, 10, 15, 12, tzinfo=UTC)


def call(
    second=0, *, attrs=None, routing=False, session=SESSION, attempt=ATTEMPT, tokens=None, span_id=None, parent=None
):
    at = NOW + timedelta(seconds=second)
    resource = call_span(
        TrialClaims(session=session, job_attempt_id=attempt, intake_workspace="default", model_access="open"),
        name="chat.completions",
        started_at=at,
        ended_at=at + timedelta(seconds=1),
        error=False,
        routing=routing,
        span_id=span_id,
        caller=CallerSpan(TRACE, parent) if parent else None,
        attributes={
            "gen_ai.request.model": "requested",
            "gen_ai.operation.name": "chat",
            **(tokens or TokenUsage(7, 2, 3, 4)).attributes(),
            **(attrs or {}),
        },
    )
    return _span_to_domain(
        workspace="default",
        span=resource.scope_spans[0].spans[0],
        resource_attributes={},
        scope_data={},
        ingested_at=NOW,
    )


class Spans:
    """Storage below Intake's actual filter parser, one span per page."""

    def __init__(self):
        self.rows = []
        self.queries = []
        self.fail_page = None
        self.hold_page = None

    async def list_spans(self, *, filters, page, page_size, mode, sort):
        marker, attempt = filters.raw_attribute_filters
        assert attempt.key == JOB_ATTEMPT_ATTRIBUTE and attempt.value == ATTEMPT
        self.queries.append((filters.workspace, filters.session_id, marker.key, page))
        if self.fail_page == page:
            raise HTTPException(403)
        if self.hold_page == page:
            await asyncio.Event().wait()
        matches = [
            row
            for row in self.rows
            if row.attributes_bool.get(marker.key) is marker.value
            and row.attributes_string.get(attempt.key) == attempt.value
            and row.session_id == filters.session_id
        ]
        data = matches[page - 1 : page]
        return Page[IntakeSpan](
            data=data,
            pagination=PaginationData(
                page=page,
                page_size=1,
                current_page_size=len(data),
                total_pages=len(matches),
                total_results=len(matches),
            ),
        )


@pytest.fixture
def spans():
    return Spans()


@pytest.fixture
async def intake(spans):
    app = FastAPI()
    app.include_router(router, prefix="/apis/intake")
    app.dependency_overrides[require_workspace_access] = lambda: None
    app.dependency_overrides[get_spans_service] = lambda: spans
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http_client:
        async with AsyncIntakeClient(base_url="http://test", http_client=http_client) as client:
            yield client


@pytest.fixture
def trials(tmp_path, harbor_plan):
    """Use real Harbor serialization, with no sandbox records or peer IP."""
    task = harbor_scoring_task(harbor_plan.spec.tasks[0].spec, reward_key="reward")
    job = tmp_path / "evidence" / "harbor" / "job"
    trial = job / TRIAL
    trial.mkdir(parents=True)
    (trial / "result.json").write_text(
        json.dumps(
            {
                "task_name": task.id,
                "trial_name": TRIAL,
                "verifier_result": {"rewards": {"reward": 1.0}},
                "trial_uri": trial.as_uri(),
                "task_id": {"path": task.id},
                "task_checksum": "abc",
                "config": {"task": {"path": task.id}, "trial_name": TRIAL},
                "agent_info": {"name": "test", "version": "1"},
            }
        )
    )
    result = AgentEvaluator().run_sync(
        tasks=[task],
        trials=build_trials_from_job_dir(job, [task]),
        config=AgentEvalRunConfig(run_id=f"{RUN}-task-0"),
    )
    result.persist(tmp_path, write_dashboard=False)
    return [AgentEvalTrial.model_validate_json(row) for row in (tmp_path / "trials.jsonl").read_bytes().splitlines()]


@pytest.fixture
async def files(tmp_path, trials, harbor_plan):
    def serve(request):
        if request.url.path.endswith("/task-files/files"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "path": f"{ROOT}/{path.name}",
                            "file_ref": f"{REF}/{path.name}",
                            "file_url": path.as_uri(),
                            "size": path.stat().st_size,
                        }
                        for path in tmp_path.iterdir()
                        if path.is_file()
                    ]
                },
            )
        if request.url.path.endswith("/run-plan/-/plan.json"):
            body = harbor_plan.model_dump_json().encode()
        else:
            prefix = f"/apis/files/v2/workspaces/default/filesets/task-files/-/{ROOT}/"
            assert request.url.path.startswith(prefix)
            path = tmp_path / request.url.path.removeprefix(prefix)
            if not path.is_file():
                return httpx.Response(404)
            body = path.read_bytes()
        return httpx.Response(200, stream=httpx.ByteStream(body))

    async with mock_async_nemo_client(serve, AsyncFilesClient) as client:
        yield client


async def read(intake, trials, *, ref=REF):
    return (
        await read_model_usage(intake=intake, workspace="default", run_id=RUN, sources=[UsageSource(0, ref, trials)])
    )[0]


async def test_only_the_accepted_attempt_is_counted_without_sandbox_records(intake, spans, trials):
    leaf = call(attrs={"gen_ai.response.model": "served"})
    leaf.start_time = NOW.replace(tzinfo=None)
    leaf.end_time = (NOW + timedelta(seconds=1)).replace(tzinfo=None)
    spans.rows = [
        leaf,
        leaf,  # Duplicate storage rows do not double count.
        call(session=f"{RUN}-task-1:{TRIAL}"),
        call(attempt="previous"),
        call(attempt=None),
        call(3600, attrs={"gen_ai.response.model": "served", "client.address": "unknown"}),
    ]
    usage = await read(intake, trials)
    assert usage.status == "observed" and not usage.routing
    assert usage.models["served"].model_dump() == {
        "calls": 2,
        "uncached_input_tokens": 14,
        "cached_input_tokens": 4,
        "cache_write_input_tokens": 6,
        "output_tokens": 8,
        "calls_missing_usage": 0,
    }
    assert len(spans.queries) == 4


async def test_snapshot_is_registered_by_persistence(files, intake, spans, trials, harbor_plan, harbor_run, tmp_path):
    spans.rows = [call()]
    usage = await read(intake, trials)
    spec = TasksetBundleSpec(
        workspace="default",
        run_id=RUN,
        plan_ref=harbor_run.plan_ref,
        plan_digest=sha256(harbor_plan.model_dump_json().encode()).hexdigest(),
        accepted=[AcceptedTaskOutput(task_index=0, job=f"{RUN}-task-0", bundle_ref=REF)],
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=20),
    )
    result = await write_taskset_bundle(spec, tmp_path / "merged", files=files, intake=intake)
    out = tmp_path / "merged"
    assert json.loads((out / "run.json").read_text())["artifacts"]["model_usage"] == "model_usage.json"
    assert json.loads((out / "model_usage.json").read_text()) == {"0": usage.model_dump(mode="json", exclude_none=True)}
    spans.fail_page = 1
    denied = await write_taskset_bundle(spec, out, files=files, intake=intake)
    assert denied.summary == result.summary
    saved = json.loads((out / "model_usage.json").read_text())["0"]
    assert saved["status"] == "unavailable" and saved["incomplete_sessions"] == [SESSION]


async def test_decisions_link_native_and_callback_provider_usage(intake, spans, trials):
    parent = "1" * 16
    nested = "2" * 16
    spans.rows = [
        call(4, routing=True, span_id=parent, attrs={ROUTER_OUTCOME: True, SELECTED_MODEL: "big", ROUTER_SESSION: "a"}),
        call(
            1,
            attrs={
                SELECTED_MODEL: "ws/small",
                "gen_ai.response.model": "provider-small",
                ROUTER_SESSION: "a",
                JUDGE_SCORE: 0.0,
                JUDGE_THRESHOLD: 0.7,
            },
        ),
        call(4, parent=parent, attrs={"gen_ai.response.model": "provider-big"}),
        call(5, parent=parent, routing=True, span_id=nested, attrs={ROUTER_OUTCOME: True, SELECTED_MODEL: "nested"}),
        call(5, parent=nested, attrs={"gen_ai.response.model": "provider-big"}),
        call(6, attrs={"gen_ai.response.model": "unrelated"}),  # Same session, different parent.
    ]
    usage = await read(intake, trials)
    assert usage.status == "observed"
    sessions = {s.router_session_id: s for s in usage.routing}
    native, callback = sessions["a"].decisions
    assert sessions["a"].switches == 1
    assert native.selected_model == "ws/small" and native.provider_model == "provider-small"
    assert native.judge_verdict.score == 0 and native.judge_verdict.threshold == 0.7
    assert native.models["provider-small"].output_tokens == 4
    assert callback.selected_model == "big" and callback.provider_model == "provider-big"
    assert callback.models["provider-big"].calls == 2
    assert sessions[None].decisions[0].models["provider-big"].calls == 1
    assert usage.models["provider-big"].calls == 2  # Parents and nested decisions don't inflate totals.


async def test_callback_with_multiple_provider_models_keeps_the_breakdown(intake, spans, trials):
    parent = "1" * 16
    spans.rows = [
        call(routing=True, span_id=parent, attrs={ROUTER_OUTCOME: True, SELECTED_MODEL: "small"}),
        call(parent=parent, attrs={"gen_ai.response.model": "judge"}),
        call(parent=parent, attrs={"gen_ai.response.model": "generation"}),
    ]
    usage = await read(intake, trials)
    [decision] = usage.routing[0].decisions
    assert decision.provider_model is None
    assert set(decision.models) == {"judge", "generation"}
    assert all(counts.calls == 1 for counts in decision.models.values())


async def test_missing_usage_zero_and_partial_pages_are_distinct(intake, spans, trials):
    empty = await read(intake, trials)
    assert empty.status == "unavailable" and empty.missing_sessions == [SESSION]
    assert empty.collection_error is None
    spans.rows = [
        call(tokens=TokenUsage()),
        call(1, tokens=TokenUsage(0, 0, 0, 0), attrs={"gen_ai.response.model": "zero"}),
    ]
    usage = await read(intake, trials)
    assert usage.status == "partial" and usage.models["requested"].calls_missing_usage == 1
    assert usage.models["requested"].uncached_input_tokens is None
    assert usage.models["zero"].cached_input_tokens == usage.models["zero"].output_tokens == 0
    spans.fail_page = 2
    usage = await read(intake, trials)
    assert usage.status == "partial" and usage.incomplete_sessions == [SESSION]
    assert "zero" not in usage.models


async def test_timeout_preserves_counts_and_is_explicit(monkeypatch, intake, spans, trials):
    spans.rows = [call(), call(1)]
    spans.hold_page = 2
    task_timeout = asyncio.timeout(None)
    list_spans = spans.list_spans

    async def expire_on_second_page(**kwargs):
        if kwargs["page"] == 2:
            # Page 1 has been counted; expire the real timeout while page 2 is held.
            task_timeout.reschedule(asyncio.get_running_loop().time())
        return await list_spans(**kwargs)

    def timeout(seconds):
        if seconds == model_usage._TASK_READ_TIMEOUT_SECONDS:
            return task_timeout
        return asyncio.timeout(seconds)

    monkeypatch.setattr(spans, "list_spans", expire_on_second_page)
    monkeypatch.setattr(
        model_usage,
        "asyncio",
        SimpleNamespace(
            Semaphore=asyncio.Semaphore,
            timeout=timeout,
            gather=asyncio.gather,
            CancelledError=asyncio.CancelledError,
        ),
    )
    usage = await read(intake, trials)
    assert task_timeout.expired()
    assert usage.status == "partial" and usage.collection_error == "timeout"
    assert usage.models["requested"].calls == 1


async def test_global_budget_marks_even_unstarted_tasks_as_timed_out(monkeypatch, intake, spans, trials):
    spans.hold_page = 1
    monkeypatch.setattr(model_usage, "_READ_TIMEOUT_SECONDS", 0.02)
    snapshots = await read_model_usage(
        intake=intake,
        workspace="default",
        run_id=RUN,
        sources=[UsageSource(index, REF, trials) for index in range(20)],
    )
    assert len(snapshots) == 20
    assert all(row.status == "unavailable" and row.collection_error == "timeout" for row in snapshots.values())


async def test_inconsistent_counts_are_not_assumed_zero(intake, spans, trials):
    spans.rows = [
        call(tokens=TokenUsage(output_tokens=5), attrs={"gen_ai.usage.input_tokens": 10}),
        call(1, tokens=TokenUsage(1, 3, 0, 2), attrs={"gen_ai.usage.input_tokens": 2}),
        call(2, tokens=TokenUsage(1, 3, 0, 0), attrs={"gen_ai.usage.input_tokens": 20}),
    ]
    usage = await read(intake, trials)
    counts = usage.models["requested"]
    assert usage.status == "partial" and counts.calls == counts.calls_missing_usage == 3
    assert counts.cached_input_tokens is None and counts.uncached_input_tokens is None
    assert counts.output_tokens == 7


async def test_duplicate_trial_rows_do_not_duplicate_usage(intake, spans, trials):
    spans.rows = [call()]
    usage = await read(intake, trials * 2)
    assert usage.unattributed == {"ambiguous_trial": 1} and not usage.models


@pytest.mark.parametrize("ref", ["other/files#results/att/agent-eval-results", "default/files#path"])
async def test_foreign_or_unscoped_bundle_does_not_authorize_usage(intake, spans, trials, ref):
    usage = await read(intake, trials, ref=ref)
    assert usage.status == "unavailable" and usage.collection_error in {"read_failed", "missing_attempt"}
    assert not spans.queries


async def test_page_and_saved_snapshot_limits_are_explicit(monkeypatch, files, intake, spans, trials, tmp_path):
    spans.rows = [call(), call(1)]
    monkeypatch.setattr(model_usage, "_MAX_PAGES", 1)
    usage = await read(intake, trials)
    assert usage.status == "partial" and usage.incomplete_sessions == [SESSION]
    assert usage.models["requested"].calls == 1
    (tmp_path / "model_usage.json").write_text(json.dumps({"0": usage.model_dump(mode="json")}))
    assert (await load_model_usage(files=files, workspace="default", bundle_ref=REF))["0"] == usage
    monkeypatch.setattr(model_usage, "_MAX_SNAPSHOT_BYTES", 10)
    with pytest.raises(ValueError, match="Oversized"):
        await load_model_usage(files=files, workspace="default", bundle_ref=REF)


async def test_excluded_callback_decision_marks_usage_partial_without_parent_tokens(intake, spans, trials):
    parent = call(routing=True, attrs={ROUTER_OUTCOME: True, SELECTED_MODEL: "small"})
    parent.end_time = NOW - timedelta(seconds=1)
    spans.rows = [call(attrs={"gen_ai.response.model": "served"}), parent]
    usage = await read(intake, trials)
    assert usage.status == "partial" and usage.unattributed_routing == {"invalid_timestamp": 1}
    assert not usage.unattributed and not usage.routing
    assert usage.models["served"].calls == 1 and usage.models["served"].output_tokens == 4


async def test_distinct_routers_in_one_session_do_not_create_false_switches(intake, spans, trials):
    spans.rows = [
        call(attrs={SELECTED_MODEL: "ws/small", ROUTER_SESSION: "a", "nemo.virtual_model": "ws/router-a"}),
        call(1, attrs={SELECTED_MODEL: "ws/big", ROUTER_SESSION: "a", "nemo.virtual_model": "ws/router-b"}),
    ]
    usage = await read(intake, trials)
    assert usage.status == "observed"
    assert {session.virtual_model for session in usage.routing} == {"ws/router-a", "ws/router-b"}
    assert all(len(session.decisions) == 1 and session.switches == 0 for session in usage.routing)
