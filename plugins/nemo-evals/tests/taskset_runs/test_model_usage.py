# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Harbor evidence and the real gateway OTLP and Intake HTTP contracts, without a cluster."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from nemo_evals.gateway.routing import JUDGE_SCORE, JUDGE_THRESHOLD, ROUTER_OUTCOME, ROUTER_SESSION, SELECTED_MODEL
from nemo_evals.gateway.spans import call_span
from nemo_evals.gateway.tokens import TrialClaims
from nemo_evals.gateway.usage import TokenUsage
from nemo_evals.jobs.harbor_scoring import harbor_scoring_task
from nemo_evals.taskset_runs import model_usage
from nemo_evals.taskset_runs.bundle_writer import write_taskset_bundle
from nemo_evals.taskset_runs.model_usage import UsageSource, read_model_usage
from nemo_evals.taskset_runs.specs import AcceptedTaskOutput, TasksetBundleSpec
from nemo_helix_plugin.files.client import AsyncFilesClient
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.intake.span_attributes import GATEWAY_CALL_ATTRIBUTE
from nemo_helix_plugin.schema import Page, PaginationData
from nhx.intake.spans.api.dependencies import get_spans_service, require_workspace_access
from nhx.intake.spans.api.spans import router
from nhx.intake.spans.domain import IntakeSpan
from nhx.intake.spans.ingest.otlp import _span_to_domain
from nhx.testing.client import mock_async_nemo_client
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import build_trials_from_job_dir
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig

RUN = "run-0123456789abcdef"
TRIAL = "test__abc"
SESSION = f"{RUN}-task-0:{TRIAL}"
ROOT = "results/att/agent-eval-results"
SOURCE = UsageSource(0, f"default/task-files#{ROOT}")
NOW = datetime(2026, 10, 15, 12, tzinfo=UTC)
BOX = {
    "session_id": f"{TRIAL}__env",
    "role": "agent",
    "ip": "10.2.3.4",
    "started_at": NOW.isoformat(),
    "stopped_at": (NOW + timedelta(seconds=10)).isoformat(),
}
RECORD = "nemo-applied-egress-sandbox.json"


def call(second=0, *, attrs=None, routing=False, session=SESSION, tokens=None):
    at = NOW + timedelta(seconds=second)
    resource = call_span(
        TrialClaims(session=session, intake_workspace="default", model_access="open"),
        name="chat.completions",
        started_at=at,
        ended_at=at + timedelta(seconds=1),
        error=False,
        routing=routing,
        attributes={
            "gen_ai.request.model": "requested",
            "gen_ai.operation.name": "chat",
            **(
                tokens
                or TokenUsage(
                    uncached_input_tokens=7, cached_input_tokens=2, cache_write_input_tokens=3, output_tokens=4
                )
            ).attributes(),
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
    """Stand in for storage below Intake's filter parser, one span per page."""

    def __init__(self):
        self.rows = []
        self.queries = []
        self.fail_page = None

    async def list_spans(self, *, filters, page, page_size, mode, sort):
        [marker] = filters.raw_attribute_filters
        self.queries.append(
            (filters.workspace, filters.session_id, filters.source_format, marker.key, marker.value, page)
        )
        if self.fail_page == page:
            raise HTTPException(403)
        matches = [
            row
            for row in self.rows
            if row.attributes_bool.get(marker.key) is marker.value and row.session_id == filters.session_id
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
def evidence(tmp_path, harbor_plan):
    """Run the Harbor adapter and serializer to get the exact trial ID, path and descriptor keys."""
    task = harbor_scoring_task(harbor_plan.spec.tasks[0].spec, reward_key="reward")
    job = tmp_path / "evidence" / "harbor" / "job"
    trial = job / TRIAL
    (trial / "artifacts").mkdir(parents=True)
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
    (trial / RECORD).write_text(json.dumps(BOX))
    (trial / "nemo-applied-egress-verifier.json").write_text(
        json.dumps(BOX | {"role": "verifier", "session_id": f"{TRIAL}__verifier__test"})
    )
    (trial / "artifacts" / "nemo-applied-egress-fake.json").write_text(json.dumps(BOX))
    result = AgentEvaluator().run_sync(
        tasks=[task], trials=build_trials_from_job_dir(job, [task]), config=AgentEvalRunConfig(run_id=f"{RUN}-task-0")
    )
    result.persist(tmp_path, write_dashboard=False)
    return trial


@pytest.fixture
async def files(tmp_path, evidence, harbor_plan):
    def serve(request):
        if request.url.path.endswith("/task-files/files"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "path": f"{ROOT}/{path.name}",
                            "file_ref": f"{SOURCE.bundle_ref}/{path.name}",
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


async def read(files, intake):
    return (await read_model_usage(files=files, intake=intake, workspace="default", run_id=RUN, sources=[SOURCE]))[0]


async def test_live_usage_matches_merged_bundle(files, intake, spans, harbor_plan, harbor_run, tmp_path):
    leaf = call(attrs={"gen_ai.response.model": "served"})
    # ClickHouse's default DateTime64 read gives naive UTC, even for OTLP times with an offset.
    leaf.start_time = NOW.replace(tzinfo=None)
    leaf.end_time = (NOW + timedelta(seconds=1)).replace(tzinfo=None)
    spans.rows = [
        leaf,
        leaf,
        call(session=f"{RUN}-task-1:{TRIAL}"),
        call(9, attrs={"client.address": BOX["ip"], "gen_ai.response.model": "served"}),
        call(1, routing=True),  # A router without a reported decision.
    ]
    usage = await read(files, intake)
    assert usage.status == "observed"
    assert list(usage.models) == ["served"] and not usage.routing
    assert usage.models["served"].model_dump() == {
        "calls": 2,
        "uncached_input_tokens": 14,
        "cached_input_tokens": 4,
        "cache_write_input_tokens": 6,
        "output_tokens": 8,
        "calls_missing_usage": 0,
    }
    assert spans.queries == [("default", SESSION, "otel", GATEWAY_CALL_ATTRIBUTE, True, page) for page in (1, 2, 3)] + [
        ("default", SESSION, "otel", ROUTER_OUTCOME, True, 1)
    ]

    spec = TasksetBundleSpec(
        workspace="default",
        run_id=RUN,
        plan_ref=harbor_run.plan_ref,
        plan_digest=sha256(harbor_plan.model_dump_json().encode()).hexdigest(),
        accepted=[AcceptedTaskOutput(task_index=0, job=f"{RUN}-task-0", bundle_ref=SOURCE.bundle_ref)],
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=20),
    )
    out = tmp_path / "merged"
    result = await write_taskset_bundle(spec, out, files=files, intake=intake)
    assert json.loads((out / "run.json").read_text())["artifacts"]["model_usage"] == "model_usage.json"
    assert json.loads((out / "model_usage.json").read_text()) == {"0": usage.model_dump(mode="json", exclude_none=True)}
    spans.fail_page = 1
    denied = await write_taskset_bundle(spec, out, files=files, intake=intake)
    assert denied.summary == result.summary
    assert json.loads((out / "model_usage.json").read_text())["0"]["status"] == "unavailable"


async def test_routing_uses_actual_choices_in_session_order_and_counts_only_leaf_usage(files, intake, spans):
    parent = {ROUTER_OUTCOME: True, ROUTER_SESSION: "a"}
    spans.rows = [
        call(4, routing=True, attrs=parent | {SELECTED_MODEL: "big"}),
        call(1, routing=True, attrs=parent | {SELECTED_MODEL: "small"}),
        call(2, routing=True, attrs=parent | {SELECTED_MODEL: "big", ROUTER_SESSION: "b"}),
        call(3, routing=True, attrs=parent | {SELECTED_MODEL: "small"}),
        call(3, attrs={"gen_ai.response.model": "judge"}),
        call(
            4,
            attrs={
                "gen_ai.response.model": "served",
                SELECTED_MODEL: "ws/model",
                JUDGE_SCORE: 0.0,
                JUDGE_THRESHOLD: 0.7,
            },
        ),
        call(11, routing=True, attrs=parent | {SELECTED_MODEL: "late"}),
    ]
    usage = await read(files, intake)
    assert usage.status == "partial"
    assert usage.unattributed_routing == {"outside_lifetime": 1}
    assert {model: counts.calls for model, counts in usage.models.items()} == {"served": 1, "judge": 1}
    sessions = {s.router_session_id: s for s in usage.routing}
    assert all(s.session_id == SESSION for s in usage.routing)
    assert [d.selected_model for d in sessions["a"].decisions] == ["small", "small", "big"]
    assert sessions["a"].switches == 1 and sessions["b"].switches == 0
    assert sessions[None].decisions[0].model_dump() == {
        "selected_model": "ws/model",
        "judge_verdict": {"score": 0.0, "threshold": 0.7},
    }


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"ip": None}, "missing_ip"),
        ({"stopped_at": None}, "incomplete_lifetime"),
        ({"started_at": None}, "incomplete_lifetime"),
        ({"role": "verifier"}, "missing_evidence"),
        ({"session_id": "other"}, "unreadable_evidence"),
        ({"stopped_at": "2026-10-15T11:59:59Z"}, "unreadable_evidence"),
        ({"started_at": "2026-10-15T12:00:00"}, "unreadable_evidence"),
        ({"ip": "invalid"}, "unreadable_evidence"),
    ],
)
async def test_incomplete_or_foreign_evidence_excludes_calls(files, intake, spans, evidence, changes, reason):
    (evidence / RECORD).write_text(json.dumps(BOX | changes))
    spans.rows = [call(attrs={SELECTED_MODEL: "choice"})]
    usage = await read(files, intake)
    assert usage.status == "partial" and usage.unattributed == {reason: 1}
    assert not usage.models and not usage.routing


async def test_reused_ip_and_overlapping_boxes(files, intake, spans, evidence, tmp_path):
    rows = tmp_path / "trials.jsonl"
    row = json.loads(rows.read_text())
    descriptors = row["evidence"]["descriptors"]
    name = "nemo-applied-egress-other.json"
    descriptors[f"artifact:{name}"] = {"kind": "artifact", "ref": f"{descriptors['trial_dir']['ref']}/{name}"}
    rows.write_text(json.dumps(row))
    (evidence / name).write_text(json.dumps(BOX | {"ip": "10.2.3.5", "session_id": TRIAL}))
    spans.rows = [
        call(),
        call(1, attrs={"client.address": BOX["ip"]}),
        call(2, attrs={"client.address": "10.2.3.9"}),
        call(-1),
        call(10),
        call(11),
    ]
    usage = await read(files, intake)
    assert usage.unattributed == {"ambiguous_sandbox": 1, "address_mismatch": 1, "outside_lifetime": 3}
    assert usage.models["requested"].calls == 1
    (evidence / name).write_text(
        json.dumps(
            BOX
            | {
                "started_at": (NOW + timedelta(seconds=11)).isoformat(),
                "stopped_at": (NOW + timedelta(seconds=12)).isoformat(),
            }
        )
    )
    usage = await read(files, intake)
    assert usage.unattributed == {"address_mismatch": 1, "outside_lifetime": 2}
    assert usage.models["requested"].calls == 3


async def test_missing_telemetry_is_distinct_from_zero_and_partial_pages(files, intake, spans):
    empty = await read(files, intake)
    assert empty.status == "unavailable" and not empty.models and empty.missing_sessions == [SESSION]
    spans.rows = [
        call(tokens=TokenUsage()),
        call(1, tokens=TokenUsage(0, 0, 0, 0), attrs={"gen_ai.response.model": "zero"}),
    ]
    usage = await read(files, intake)
    assert usage.status == "partial"
    assert usage.models["requested"].calls_missing_usage == 1
    assert usage.models["requested"].uncached_input_tokens is None
    assert usage.models["zero"].cached_input_tokens == 0 and usage.models["zero"].output_tokens == 0
    spans.fail_page = 2
    usage = await read(files, intake)
    assert usage.status == "partial" and usage.incomplete_sessions == [SESSION]
    assert "zero" not in usage.models


async def test_optional_reads_have_a_shared_deadline(monkeypatch, intake):
    async def stalled(request):
        await asyncio.Event().wait()
        raise AssertionError

    monkeypatch.setattr(model_usage, "_READ_TIMEOUT_SECONDS", 0.01)
    async with mock_async_nemo_client(stalled, AsyncFilesClient) as files:
        async with asyncio.timeout(1):
            usage = await read_model_usage(
                files=files,
                intake=intake,
                workspace="default",
                run_id=RUN,
                sources=[UsageSource(i, SOURCE.bundle_ref) for i in range(20)],
            )
    assert len(usage) == 20 and all(row.status == "unavailable" for row in usage.values())


async def test_incomplete_counts_are_never_filled_from_harbor_or_assumed_zero(files, intake, spans):
    spans.rows = [
        call(tokens=TokenUsage(output_tokens=5), attrs={"gen_ai.usage.input_tokens": 10}),
        call(1, tokens=TokenUsage(1, 3, 0, 2), attrs={"gen_ai.usage.input_tokens": 2}),
        call(2, tokens=TokenUsage(1, 3, 0, 0), attrs={"gen_ai.usage.input_tokens": 20}),
    ]
    usage = await read(files, intake)
    counts = usage.models["requested"]
    assert usage.status == "partial" and counts.calls == counts.calls_missing_usage == 3
    assert counts.cached_input_tokens is None and counts.uncached_input_tokens is None
    assert counts.output_tokens == 7


async def test_multiple_rows_for_one_trial_do_not_duplicate_calls_or_select_a_window(files, intake, spans, tmp_path):
    rows = tmp_path / "trials.jsonl"
    rows.write_bytes(rows.read_bytes() * 2)
    spans.rows = [call()]
    usage = await read(files, intake)
    assert usage.unattributed == {"ambiguous_trial": 1}
    assert not usage.models


async def test_only_root_sandbox_evidence_in_the_accepted_bundle_is_read(files, intake, spans, tmp_path):
    rows = tmp_path / "trials.jsonl"
    row = json.loads(rows.read_text())
    descriptors = row["evidence"]["descriptors"]
    directory = f"evidence/harbor/../{TRIAL}"
    descriptors["trial_dir"]["ref"] = directory
    descriptors[f"artifact:{RECORD}"]["ref"] = f"{directory}/{RECORD}"
    rows.write_text(json.dumps(row))
    spans.rows = [call()]
    assert (await read(files, intake)).unattributed == {"missing_evidence": 1}
    usage = await read_model_usage(
        files=files, intake=intake, workspace="default", run_id=RUN, sources=[UsageSource(0, "other/files#path")]
    )
    assert usage[0].status == "unavailable" and len(spans.queries) == 2


async def test_page_and_record_limits_are_explicit(monkeypatch, files, intake, spans):
    spans.rows = [call(), call(1)]
    monkeypatch.setattr(model_usage, "_MAX_PAGES", 1)
    usage = await read(files, intake)
    assert usage.status == "partial" and usage.incomplete_sessions == [SESSION]
    assert usage.models["requested"].calls == 1
    assert len(spans.queries) == 2
    monkeypatch.setattr(model_usage, "_MAX_RECORD_BYTES", 10)
    spans.rows = [call()]
    assert (await read(files, intake)).unattributed == {"unreadable_evidence": 1}


async def test_excluded_callback_decisions_mark_usage_partial_without_counting_parent_tokens(files, intake, spans):
    spans.rows = [
        call(attrs={"gen_ai.response.model": "served"}),
        call(-1, routing=True, attrs={ROUTER_OUTCOME: True, SELECTED_MODEL: "small"}),
    ]
    usage = await read(files, intake)
    assert usage.status == "partial"
    assert usage.unattributed_routing == {"outside_lifetime": 1}
    assert not usage.unattributed and not usage.routing
    assert usage.models["served"].calls == 1
    assert usage.models["served"].output_tokens == 4
    spans.rows = spans.rows[1:]
    excluded_only = await read(files, intake)
    assert excluded_only.status == "partial"
    assert excluded_only.unattributed_routing == {"outside_lifetime": 1}
    assert not excluded_only.models
