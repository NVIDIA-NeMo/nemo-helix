# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""HTTP route-level tests for the /live single-row evaluation endpoint.

Drives the real router and the real SDK evaluator, with only the outbound inference call replaced.
The event-loop test is the load-bearing one: it is what catches a regression to ``run_sync``, which
would block the worker for the whole of generation plus judging.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from typing import Any, NoReturn

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_evals.api import dependencies as api_dependencies
from nemo_evals.api.schemas import MetricInline
from nemo_evals.api.v2 import live as live_routes
from nemo_evals.entities import MetricBundleEntity
from nemo_evals.jobs import metric_resolution
from nemo_evals.metric_storage import parse_bundle_ref
from nemo_evals.shared.metric_bundles.bundles import bundle_metric
from nemo_evals.shared.metric_bundles.hybrid import HybridMetricBundlePackager
from nemo_evals.shared.metric_bundles.inline import InlineMetricBundlePackager
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.dependencies import get_nemo_client
from nemo_helix_plugin.entities import EntityClient, parse_qualified_name
from nemo_helix_plugin.entity_client import get_entity_client
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.testing.files import InMemoryFilesService
from nhx.testing.secrets import InMemorySecretsService
from nhx_evals_sdk import inference as sdk_inference
from nhx_evals_sdk.execution import benchmark_execution
from nhx_evals_sdk.metrics.decision_judge import DecisionJudgeMetric
from nhx_evals_sdk.metrics.exact_match import ExactMatchMetric
from nhx_evals_sdk.metrics.llm_judge import LLMJudgeMetric
from nhx_evals_sdk.metrics.tool_calling import ToolCallingMetric
from nhx_evals_sdk.values.common import SecretRef, SupportedJobTypes
from nhx_evals_sdk.values.metrics import DecisionNoulQuestion
from nhx_evals_sdk.values.models import Model
from nhx_evals_sdk.values.scores import JSONScoreParser, RangeScore
from pytest_httpserver import HTTPServer
from werkzeug import Request as WerkzeugRequest
from werkzeug import Response as WerkzeugResponse

_BASE = "/v2/workspaces/default/evaluate/live"

#: How long held inference waits for the test to release it. Reached only when the loop is blocked,
#: where it ends the otherwise-deadlocked handler so the test fails instead of hanging.
_HELD_INFERENCE_GUARD_S = 30.0


def _exact_match_metric() -> dict[str, Any]:
    metric = ExactMatchMetric(reference="{{item.expected}}", candidate="{{sample.output_text}}")
    bundle = bundle_metric(metric, InlineMetricBundlePackager())
    return MetricInline.model_validate_json(bundle.model_dump_json()).model_dump(mode="json")


def _build_app(concurrency: int = 64) -> FastAPI:
    """Build the route's app with its own concurrency cap.

    Each app gets a fresh semaphore, so tests neither contend over one shared cap nor have to
    rebind a module attribute. The default is wide enough that tests which are not about the cap
    never trip it.
    """
    app = FastAPI()
    app.include_router(live_routes.router, prefix="/v2/workspaces/{workspace}")

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        """An unrelated cheap endpoint, used to observe whether the loop is still turning.

        Every metric in these tests is inline with no model references, so reference resolution
        never reaches the entity or platform clients the app overrides to ``None``.
        """
        return {"status": "ok"}

    app.dependency_overrides[get_entity_client] = lambda: None
    # A real client, pointed nowhere: no metric here carries a secret or a model reference, so it is
    # constructed and never called. Faking it would hide a resolution the route really does perform.
    app.dependency_overrides[get_nemo_client] = lambda: AsyncSecretsClient(
        base_url="http://secrets.invalid", workspace="default"
    )
    sem = asyncio.Semaphore(concurrency)
    app.dependency_overrides[live_routes.get_live_semaphore] = lambda: sem
    return app


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield TestClient(_build_app())


def _chat_response(text: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def test_offline_row_scores_without_creating_a_job(client: TestClient) -> None:
    """A row that already carries its output is scored inline and returned synchronously."""
    resp = client.post(
        _BASE,
        json={
            "dataset": [{"expected": "Paris", "output": "Paris"}],
            "metrics": [_exact_match_metric()],
            "field_mapping": {"output": "output"},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["output"] == "Paris"
    assert [m["metric"] for m in body["metrics"]] == ["exact-match"]
    assert body["metrics"][0]["error"] is None
    assert body["metrics"][0]["scores"][0]["mean"] == pytest.approx(1.0)


def test_model_target_generates_server_side(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a target the server generates the candidate and returns it alongside the scores."""

    async def fake_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, request, max_retries, kwargs
        return _chat_response("Paris")

    monkeypatch.setattr(benchmark_execution, "make_inference_request", fake_inference)

    resp = client.post(
        _BASE,
        json={
            "dataset": [{"expected": "Paris", "question": "Capital of France?"}],
            "metrics": [_exact_match_metric()],
            "target": {"url": "http://models.test/v1/chat/completions", "name": "test-model"},
            "prompt_template": {"messages": [{"role": "user", "content": "{{item.question}}"}]},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["output"] == "Paris"
    assert body["metrics"][0]["scores"][0]["mean"] == pytest.approx(1.0)


def test_generation_applies_prompt_template_and_system_prompt(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tuned prompt reaches the model. This is the fidelity gap client-side generation had."""
    seen: list[dict[str, Any]] = []

    async def fake_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, max_retries, kwargs
        seen.append(request)
        return _chat_response("Paris")

    monkeypatch.setattr(benchmark_execution, "make_inference_request", fake_inference)

    resp = client.post(
        _BASE,
        json={
            "dataset": [{"expected": "Paris", "question": "Capital of France?"}],
            "metrics": [_exact_match_metric()],
            "target": {"url": "http://models.test/v1/chat/completions", "name": "test-model"},
            "prompt_template": {"messages": [{"role": "user", "content": "{{item.question}}"}]},
            "params": {"system_prompt": "Answer with one word.", "inference": {"temperature": 0.0}},
        },
    )
    assert resp.status_code == 200, resp.text
    assert len(seen) == 1
    request = seen[0]
    assert request["messages"][-1]["content"] == "Capital of France?"
    assert any(
        message["role"] == "system" and message["content"] == "Answer with one word." for message in request["messages"]
    )
    assert request["temperature"] == pytest.approx(0.0)


def test_unreachable_target_fails_immediately_without_retrying(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed generation surfaces the upstream status, with no retry budget to burn first.

    The retry loop lives inside ``make_inference_request``, which these tests replace, so counting
    calls would prove nothing. What is asserted instead is the settings handed to it: ``max_retries``
    is the pin that removes the original reason Studio generated client-side.
    """
    seen: list[tuple[int, float | None]] = []

    async def failing_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, request
        seen.append((max_retries, kwargs.get("timeout")))
        raise RuntimeError("upstream returned 502 Bad Gateway")

    monkeypatch.setattr(benchmark_execution, "make_inference_request", failing_inference)

    resp = client.post(
        _BASE,
        json={
            "dataset": [{"expected": "Paris", "question": "Capital of France?"}],
            "metrics": [_exact_match_metric()],
            "target": {"url": "http://models.test/v1/chat/completions", "name": "test-model"},
            "prompt_template": {"messages": [{"role": "user", "content": "{{item.question}}"}]},
        },
    )
    assert resp.status_code == 502, resp.text
    assert "502 Bad Gateway" in resp.text
    assert seen == [(0, live_routes.LIVE_REQUEST_TIMEOUT_S)]


def test_timeout_returns_an_error_rather_than_hanging(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model that never returns bounds out at the route's own timeout."""
    monkeypatch.setattr(live_routes, "LIVE_TIMEOUT_S", 0.1)

    async def never_returns(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, request, max_retries, kwargs
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    monkeypatch.setattr(benchmark_execution, "make_inference_request", never_returns)

    with TestClient(_build_app()) as client:
        resp = client.post(
            _BASE,
            json={
                "dataset": [{"expected": "Paris", "question": "Capital of France?"}],
                "metrics": [_exact_match_metric()],
                "target": {"url": "http://models.test/v1/chat/completions", "name": "test-model"},
                "prompt_template": {"messages": [{"role": "user", "content": "{{item.question}}"}]},
            },
        )
    assert resp.status_code == 504


@pytest.mark.asyncio
async def test_slow_scoring_does_not_block_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unrelated cheap endpoint is served while a live evaluation is still mid-inference.

    This is the check that catches ``Evaluator().run_sync(...)``: run_sync spawns a worker thread
    and joins it, pinning this loop for the entire call. Patching the inference function rather
    than the evaluator keeps the real execution path -- and therefore the real sync bridge -- in play.

    Inference is held open until the test releases it, and the test releases it only after /ping
    has answered. So the ping can be served first only if the loop is free while scoring waits.
    A pinned loop cannot serve the ping until inference ends, which it does only when
    ``_HELD_INFERENCE_GUARD_S`` runs out. The assertions check the order of these events, never
    their timing, so a GC pause or a slow runner cannot fail the test.
    """
    inference_started = threading.Event()
    inference_finished = threading.Event()
    release = threading.Event()
    released_by_test: list[bool] = []

    # Threading primitives, not asyncio ones: under run_sync this coroutine runs on a worker
    # thread's own loop, and the test must still be able to observe and release it.
    async def held_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, request, max_retries, kwargs
        inference_started.set()
        try:
            released_by_test.append(await asyncio.to_thread(release.wait, _HELD_INFERENCE_GUARD_S))
        finally:
            inference_finished.set()
        return _chat_response("Paris")

    monkeypatch.setattr(benchmark_execution, "make_inference_request", held_inference)

    transport = httpx.ASGITransport(app=_build_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        scoring = asyncio.create_task(
            client.post(
                _BASE,
                json={
                    "dataset": [{"expected": "Paris", "question": "Capital of France?"}],
                    "metrics": [_exact_match_metric()],
                    "target": {"url": "http://models.test/v1/chat/completions", "name": "test-model"},
                    "prompt_template": {"messages": [{"role": "user", "content": "{{item.question}}"}]},
                },
                timeout=None,
            ),
            name="live-evaluation",
        )
        try:
            assert await asyncio.to_thread(inference_started.wait, _HELD_INFERENCE_GUARD_S), "inference never started"
            ping = await client.get("/ping")
            assert ping.status_code == 200
            assert not inference_finished.is_set(), (
                "/ping was served only after inference finished: the live handler blocked the event loop"
            )
            assert not scoring.done()
        finally:
            release.set()
            scored = await scoring

    assert released_by_test == [True]
    assert scored.status_code == 200, scored.text
    assert scored.json()["output"] == "Paris"


@pytest.mark.asyncio
async def test_excess_concurrency_is_rejected_not_fanned_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the cap, extra live tests are refused rather than queued into more inference calls."""
    in_flight = 0
    peak = 0

    async def slow_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        nonlocal in_flight, peak
        del model, request, max_retries, kwargs
        in_flight += 1
        peak = max(peak, in_flight)
        try:
            await asyncio.sleep(0.3)
            return _chat_response("Paris")
        finally:
            in_flight -= 1

    monkeypatch.setattr(benchmark_execution, "make_inference_request", slow_inference)

    body = {
        "dataset": [{"expected": "Paris", "question": "Capital of France?"}],
        "metrics": [_exact_match_metric()],
        "target": {"url": "http://models.test/v1/chat/completions", "name": "test-model"},
        "prompt_template": {"messages": [{"role": "user", "content": "{{item.question}}"}]},
    }
    transport = httpx.ASGITransport(app=_build_app(concurrency=1))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        responses = await asyncio.gather(*(client.post(_BASE, json=body, timeout=30.0) for _ in range(3)))

    statuses = sorted(resp.status_code for resp in responses)
    assert 429 in statuses
    assert peak == 1


# ---- judge secret wiring ---------------------------------------------------


def _judge_metric(secret: str | None) -> dict[str, Any]:
    """An inline llm-judge metric whose model authenticates with a platform secret reference."""
    model = Model(
        url="http://judge.test/v1/chat/completions",
        name="judge-model",
        api_key_secret=SecretRef(root=secret) if secret else None,
    )
    metric = LLMJudgeMetric(
        model=model,
        scores=[RangeScore(name="helpfulness", minimum=1, maximum=5, parser=JSONScoreParser(json_path="helpfulness"))],
        job_type=SupportedJobTypes.OFFLINE,
    )
    bundle = bundle_metric(metric, HybridMetricBundlePackager())
    return MetricInline.model_validate_json(bundle.model_dump_json()).model_dump(mode="json")


def _app_with_secrets(
    make_secrets_service: type[InMemorySecretsService], secrets: dict[tuple[str, str], str]
) -> tuple[FastAPI, InMemorySecretsService]:
    app = _build_app()
    secrets_service = make_secrets_service(secrets)
    app.dependency_overrides[get_nemo_client] = secrets_service.client
    return app, secrets_service


def test_judge_secret_reaches_the_judge_model(monkeypatch: pytest.MonkeyPatch, make_secrets_service) -> None:
    """End to end: the route's resolver, not the SDK's env-reading default, supplies the judge key.

    The unit tests above exercise the resolver directly; only this one proves it is actually the
    resolver the backend uses, which is what the per-request `LocalBackend` swap is for.
    """
    seen_keys: list[str | None] = []

    async def fake_judge_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, request, max_retries
        # The judge carries its key two ways: preflight passes `api_key=`, while the scoring call
        # (llm_judge.py:362) passes only `client=`, whose AsyncOpenAI was built with the key.
        judge_client = kwargs.get("client")
        seen_keys.append(kwargs.get("api_key") if judge_client is None else judge_client.api_key)
        return _chat_response('{"helpfulness": 4}')

    monkeypatch.setattr(sdk_inference, "make_inference_request", fake_judge_inference)

    app, secrets_service = _app_with_secrets(make_secrets_service, {("default", "judge-key"): "sk-judge-secret"})
    with TestClient(app) as client:
        resp = client.post(
            _BASE,
            json={
                "dataset": [{"question": "Capital of France?", "output": "Paris"}],
                "metrics": [_judge_metric("judge-key")],
                "field_mapping": {"output": "output"},
            },
        )

    assert resp.status_code == 200, resp.text
    assert secrets_service.lookups == [("default", "judge-key")]
    assert seen_keys and set(seen_keys) == {"sk-judge-secret"}


def test_missing_judge_secret_fails_instead_of_scoring(monkeypatch: pytest.MonkeyPatch, make_secrets_service) -> None:
    """An unresolvable judge key must not come back as a score on a 200."""

    async def fake_judge_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, request, max_retries, kwargs
        raise AssertionError("inference must not run without a resolved judge key")

    monkeypatch.setattr(sdk_inference, "make_inference_request", fake_judge_inference)

    app, secrets_service = _app_with_secrets(make_secrets_service, {})
    with TestClient(app) as client:
        resp = client.post(
            _BASE,
            json={
                "dataset": [{"question": "Capital of France?", "output": "Paris"}],
                "metrics": [_judge_metric("judge-key")],
                "field_mapping": {"output": "output"},
            },
        )

    # The judge is the only metric here, so nothing scored at all -- a total failure, not a
    # partial one, and it must not come back as a 200.
    assert resp.status_code == 502, resp.text
    assert "judge-key" in resp.text
    assert secrets_service.lookups == [("default", "judge-key")]


_EDITOR = AuthContext(principal_id="sub-123", principal_email="editor@ex.com", principal_groups=["team-a"])


def _delegated_service_client(monkeypatch: pytest.MonkeyPatch, service_secrets_client) -> list[dict[str, Any]]:
    """Make the route see ``_EDITOR`` as the caller and hand it ``service_secrets_client`` as its service client."""
    calls: list[dict[str, Any]] = []

    @asynccontextmanager
    async def fake_get_async_nemo_client(**kwargs: Any) -> AsyncGenerator[object, None]:
        calls.append(kwargs)
        yield service_secrets_client

    monkeypatch.setattr(api_dependencies, "current_auth_context", lambda: _EDITOR)
    monkeypatch.setattr(api_dependencies, "get_async_nemo_client", fake_get_async_nemo_client)
    return calls


def test_judge_secret_is_read_by_evals_on_behalf_of_the_caller(
    monkeypatch: pytest.MonkeyPatch, make_secrets_service
) -> None:
    """Secrets serves values only to service principals, so the caller's own client must never read one.

    The request-scoped client here holds the same secret: if the route read through it, the lookup
    would land there instead and the service client would see nothing.
    """
    seen_keys: list[str | None] = []

    async def fake_judge_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, request, max_retries
        judge_client = kwargs.get("client")
        seen_keys.append(kwargs.get("api_key") if judge_client is None else judge_client.api_key)
        return _chat_response('{"helpfulness": 4}')

    monkeypatch.setattr(sdk_inference, "make_inference_request", fake_judge_inference)
    service_secrets = make_secrets_service({("default", "judge-key"): "sk-judge-secret"})
    calls = _delegated_service_client(monkeypatch, service_secrets.client())

    request_secrets = make_secrets_service({("default", "judge-key"): "sk-judge-secret"})
    app = _build_app()
    app.dependency_overrides[get_nemo_client] = request_secrets.client
    with TestClient(app) as client:
        resp = client.post(
            _BASE,
            json={
                "dataset": [{"question": "Capital of France?", "output": "Paris"}],
                "metrics": [_judge_metric("judge-key")],
                "field_mapping": {"output": "output"},
            },
        )

    assert resp.status_code == 200, resp.text
    assert "sk-judge-secret" not in resp.text
    assert request_secrets.lookups == []
    assert service_secrets.lookups == [("default", "judge-key")]
    assert seen_keys and set(seen_keys) == {"sk-judge-secret"}
    [call] = calls
    assert call["as_service"] == "evals"
    assert call["internal"] is True
    delegated = call["on_behalf_of"]
    assert (delegated.id, delegated.email, list(delegated.groups)) == ("sub-123", "editor@ex.com", ["team-a"])


class _DenyingSecretsClient(AsyncSecretsClient):
    """Stands in for Secrets refusing the delegated caller ``secrets.read`` in the secret's workspace."""

    def __init__(self) -> None:
        super().__init__(base_url="http://secrets.invalid", workspace="default")
        self.lookups: list[tuple[str, str]] = []

    async def access_secret(self, *, workspace: str | None = None, name: str) -> NoReturn:
        self.lookups.append((workspace or "default", name))
        raise PermissionDeniedError(
            httpx.Response(403, json={"detail": "Forbidden"}, request=httpx.Request("GET", "/"))
        )


def test_cross_workspace_secret_denied_to_the_caller_fails_before_inference(
    monkeypatch: pytest.MonkeyPatch, make_secrets_service
) -> None:
    """A ref into a workspace the caller cannot read is asked for there, refused, and never reaches a judge.

    A denial must not degrade to "no such secret" or fall back to another client: either would let the
    judge run with whatever key it found elsewhere.
    """

    async def fake_judge_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, request, max_retries, kwargs
        raise AssertionError("inference must not run when the caller may not read the judge key")

    monkeypatch.setattr(sdk_inference, "make_inference_request", fake_judge_inference)
    service_secrets = _DenyingSecretsClient()
    _delegated_service_client(monkeypatch, service_secrets)

    request_secrets = make_secrets_service({("team-b", "judge-key"): "sk-team-b"})
    app = _build_app()
    app.dependency_overrides[get_nemo_client] = request_secrets.client
    with TestClient(app) as client:
        resp = client.post(
            _BASE,
            json={
                "dataset": [{"question": "Capital of France?", "output": "Paris"}],
                "metrics": [_judge_metric("team-b/judge-key")],
                "field_mapping": {"output": "output"},
            },
        )

    assert resp.status_code == 502, resp.text
    assert "403" in resp.text
    assert "sk-team-b" not in resp.text
    assert service_secrets.lookups == [("team-b", "judge-key")]
    assert request_secrets.lookups == []


def test_one_failing_metric_does_not_hide_the_others(client: TestClient) -> None:
    """A broken metric reports its own error; its siblings still return scores.

    This is the troubleshooting property: with eight metrics in a live test, the one that failed
    has to be identifiable instead of collapsing the whole response into a single error.
    """
    # tool-calling needs its reference to render to a list of OpenAI-style tool calls; a bare
    # string does not, so this metric fails while the exact-match beside it succeeds.
    broken = ToolCallingMetric(reference="{{item.not_tool_calls}}")
    broken_inline = MetricInline.model_validate_json(
        bundle_metric(broken, HybridMetricBundlePackager()).model_dump_json()
    ).model_dump(mode="json")

    resp = client.post(
        _BASE,
        json={
            "dataset": [{"expected": "Paris", "output": "Paris", "not_tool_calls": "nonsense"}],
            "metrics": [_exact_match_metric(), broken_inline],
            "field_mapping": {"output": "output"},
        },
    )

    assert resp.status_code == 200, resp.text
    by_metric = {m["metric"]: m for m in resp.json()["metrics"]}
    assert by_metric["exact-match"]["error"] is None
    assert by_metric["exact-match"]["scores"][0]["mean"] == pytest.approx(1.0)
    assert by_metric["tool-calling"]["scores"] == []
    assert "tool call" in by_metric["tool-calling"]["error"].lower()


def test_too_many_model_backed_metrics_is_rejected(client: TestClient) -> None:
    """The cap that matters is on metrics that cost an upstream call, not on metric count."""
    resp = client.post(
        _BASE,
        json={
            "dataset": [{"expected": "Paris", "output": "Paris"}],
            "metrics": [_judge_metric("judge-key") for _ in range(live_routes.MAX_MODEL_BACKED_METRICS + 1)],
            "field_mapping": {"output": "output"},
        },
    )

    assert resp.status_code == 422
    assert "model-backed" in resp.text


def _cascade_metric() -> dict[str, Any]:
    """An inline decision-judge metric with a fallback judge: two models behind one metric."""
    metric = DecisionJudgeMetric(
        model=Model(url="http://decide.test/v1", name="decision-model"),
        state_template="{{item.output}}",
        questions=[DecisionNoulQuestion(name="grounded", instructions="Is the answer grounded?")],
        confidence_threshold=0.9,
        fallback=LLMJudgeMetric(
            model=Model(url="http://judge.test/v1/chat/completions", name="judge-model"),
            scores=[RangeScore(name="grounded", minimum=0, maximum=1)],
            job_type=SupportedJobTypes.OFFLINE,
        ),
    )
    bundle = bundle_metric(metric, HybridMetricBundlePackager())
    return MetricInline.model_validate_json(bundle.model_dump_json()).model_dump(mode="json")


def test_a_fallback_judge_counts_toward_the_model_backed_cap(client: TestClient) -> None:
    """Three cascades are three metrics but six models, which is over the cap of upstream calls."""
    assert 3 <= live_routes.MAX_MODEL_BACKED_METRICS < 6
    resp = client.post(
        _BASE,
        json={
            "dataset": [{"expected": "Paris", "output": "Paris"}],
            "metrics": [_cascade_metric() for _ in range(3)],
            "field_mapping": {"output": "output"},
        },
    )

    assert resp.status_code == 422
    assert "6 model-backed metrics requested" in resp.text


# ---- stored metric references ----------------------------------------------


def _files_serving(bundle_ref: str, payload: bytes) -> InMemoryFilesService:
    """An in-memory Files service holding *payload* where *bundle_ref* points."""
    workspace, fileset, path = parse_bundle_ref(bundle_ref)
    files = InMemoryFilesService()
    files.filesets[(workspace, fileset)] = {path: payload}
    return files


class _FakeBundleEntities(EntityClient):
    """Returns one stored metric entity, whatever name is asked for.

    Subclasses the real client because the route only forwards an entity client that passes an
    isinstance(EntityClient) check, and silently resolves references without one otherwise.
    """

    def __init__(self, entity: MetricBundleEntity) -> None:
        self._entity = entity
        self.lookups: list[tuple[str, str]] = []

    async def get(self, entity_type, name: str, *, workspace: str | None = None, parent: str | None = None):
        del entity_type, parent
        self.lookups.append(parse_qualified_name(name, default_workspace=workspace))
        return self._entity


def test_stored_metric_reference_is_resolved_and_scored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `workspace/metric-name` ref is loaded from storage and scored like an inline metric.

    Studio stores reusable metrics; without this a caller would have to inline a stored metric
    client-side just to live-test it, which defeats the point of having stored it.
    """
    bundle = bundle_metric(
        ExactMatchMetric(reference="{{item.expected}}", candidate="{{sample.output_text}}"),
        HybridMetricBundlePackager(),
    )
    payload = bundle.model_dump_json().encode()
    entity = MetricBundleEntity(
        name="stored-exact",
        workspace="default",
        metric_type="exact-match",
        outputs=bundle.outputs,
        payload_kind=bundle.payload.kind,
        bundle_ref="default/metric-bundles#stored-exact.json",
        payload_digest=bundle.payload.digest,
    )
    entities = _FakeBundleEntities(entity)
    # The Files client is built inside metric_resolution, not in the route module; exact-match
    # carries no model refs, so this stands in for the only client that call actually needs.
    files = _files_serving(entity.bundle_ref, payload)
    monkeypatch.setattr(metric_resolution, "client_from_platform", lambda *_args, **_kw: files.client(), raising=True)

    app = _build_app()
    app.dependency_overrides[get_entity_client] = lambda: entities

    with TestClient(app) as client:
        resp = client.post(
            _BASE,
            json={
                "dataset": [{"expected": "Paris", "output": "Paris"}],
                "metrics": ["default/stored-exact"],
                "field_mapping": {"output": "output"},
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [m["metric"] for m in body["metrics"]] == ["exact-match"]
    assert body["metrics"][0]["scores"][0]["mean"] == pytest.approx(1.0)
    assert entities.lookups == [("default", "stored-exact")]


def test_targeted_run_keeps_sibling_scores_when_one_metric_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a target, a failing metric reports its own error and the others still score."""

    async def fake_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, request, max_retries, kwargs
        return _chat_response("Paris")

    monkeypatch.setattr(benchmark_execution, "make_inference_request", fake_inference)

    broken = MetricInline.model_validate_json(
        bundle_metric(ToolCallingMetric(reference="{{item.expected}}"), HybridMetricBundlePackager()).model_dump_json()
    ).model_dump(mode="json")

    resp = client.post(
        _BASE,
        json={
            "dataset": [{"expected": "Paris", "question": "Capital of France?"}],
            "metrics": [_exact_match_metric(), broken],
            "target": {"url": "http://models.test/v1/chat/completions", "name": "test-model"},
            "prompt_template": {"messages": [{"role": "user", "content": "{{item.question}}"}]},
        },
    )

    assert resp.status_code == 200, resp.text
    by_metric = {m["metric"]: m for m in resp.json()["metrics"]}
    assert by_metric["exact-match"]["error"] is None
    assert by_metric["exact-match"]["scores"][0]["mean"] == pytest.approx(1.0)
    assert by_metric["tool-calling"]["scores"] == []
    assert "tool call" in by_metric["tool-calling"]["error"].lower()


def test_failed_target_generation_is_not_reported_as_metric_errors(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row the target never answered for fails the request, not each metric separately."""

    async def failing_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del model, request, max_retries, kwargs
        raise RuntimeError("upstream returned 503 Service Unavailable")

    monkeypatch.setattr(benchmark_execution, "make_inference_request", failing_inference)

    resp = client.post(
        _BASE,
        json={
            "dataset": [{"expected": "Paris", "question": "Capital of France?"}],
            "metrics": [_exact_match_metric()],
            "target": {"url": "http://models.test/v1/chat/completions", "name": "test-model"},
            "prompt_template": {"messages": [{"role": "user", "content": "{{item.question}}"}]},
        },
    )

    assert resp.status_code == 502, resp.text
    assert "target generation failed" in resp.text
    assert "503 Service Unavailable" in resp.text


def test_inline_cloudpickle_metric_is_rejected_by_default(detonating_cloudpickle_metric: dict[str, Any]) -> None:
    with TestClient(_build_app()) as client:
        resp = client.post(
            _BASE,
            json={
                "dataset": [{"expected": "Paris", "output": "Paris"}],
                "metrics": [detonating_cloudpickle_metric],
                "field_mapping": {"output": "output"},
            },
        )

    assert resp.status_code == 422
    assert "cloudpickle metrics are disabled on this deployment" in resp.json()["detail"]


def test_stored_cloudpickle_metric_is_rejected_by_default(
    monkeypatch: pytest.MonkeyPatch, detonating_cloudpickle_metric: dict[str, Any]
) -> None:
    """A cloudpickle metric stored before the deployment disabled them is refused when referenced."""
    bundle = MetricInline.model_validate(detonating_cloudpickle_metric)
    assert bundle.payload.digest is not None
    entity = MetricBundleEntity(
        name="stored-custom",
        workspace="default",
        metric_type=bundle.metric_type,
        outputs=bundle.outputs,
        payload_kind="cloudpickle",
        bundle_ref="default/metric-bundles#stored-custom.json",
        payload_digest=bundle.payload.digest,
    )
    monkeypatch.setattr(
        metric_resolution,
        "client_from_platform",
        lambda *_args, **_kw: _files_serving(entity.bundle_ref, bundle.model_dump_json().encode()).client(),
        raising=True,
    )
    app = _build_app()
    app.dependency_overrides[get_entity_client] = lambda: _FakeBundleEntities(entity)

    with TestClient(app) as client:
        resp = client.post(
            _BASE,
            json={
                "dataset": [{"expected": "Paris", "output": "Paris"}],
                "metrics": ["default/stored-custom"],
                "field_mapping": {"output": "output"},
            },
        )

    assert resp.status_code == 422
    assert "cloudpickle metrics are disabled on this deployment" in resp.json()["detail"]


_GATEWAY_ROUTE = "/apis/inference-gateway/v2/workspaces/default/model/{name}/-/v1"


def test_gateway_calls_are_made_as_the_caller_when_auth_is_on(
    monkeypatch: pytest.MonkeyPatch, httpserver: HTTPServer
) -> None:
    """A key-less gateway target and judge reach the platform as evals on behalf of the caller.

    Sent as resolved, they carry the SDK's placeholder key, which an auth-on gateway refuses with 401
    and the route reports as 502. The public host stands in for a URL the API may not reach itself.
    The calls must land on the service client's platform URL.
    """
    seen: list[tuple[str, dict[str, str]]] = []

    def gateway(request: WerkzeugRequest) -> WerkzeugResponse:
        seen.append((request.path, dict(request.headers)))
        text = "Paris" if "/model/target/" in request.path else '{"helpfulness": 4}'
        return WerkzeugResponse(json.dumps(_chat_response(text)), content_type="application/json")

    httpserver.expect_request(
        re.compile(r"/apis/inference-gateway/.*/chat/completions"), method="POST"
    ).respond_with_handler(gateway)
    service_client = AsyncNemoClient(
        base_url=httpserver.url_for("").rstrip("/"),
        default_headers={"X-NHX-Principal-Id": "service:evals", "X-NHX-Principal-On-Behalf-Of": "sub-123"},
    )
    _delegated_service_client(monkeypatch, service_client)
    monkeypatch.setattr(live_routes, "current_auth_context", lambda: _EDITOR)
    monkeypatch.setattr(live_routes, "platform_auth_enabled", lambda: True)
    public = "https://nhx.example.test"
    judge = LLMJudgeMetric(
        model=Model(url=public + _GATEWAY_ROUTE.format(name="judge"), name="judge"),
        scores=[RangeScore(name="helpfulness", minimum=1, maximum=5, parser=JSONScoreParser(json_path="helpfulness"))],
    )
    judge_inline = MetricInline.model_validate_json(
        bundle_metric(judge, HybridMetricBundlePackager()).model_dump_json()
    ).model_dump(mode="json")

    with TestClient(_build_app()) as client:
        resp = client.post(
            _BASE,
            json={
                "dataset": [{"expected": "Paris", "question": "Capital of France?"}],
                "metrics": [_exact_match_metric(), judge_inline],
                "target": {"url": public + _GATEWAY_ROUTE.format(name="target"), "name": "target"},
                "prompt_template": {"messages": [{"role": "user", "content": "{{item.question}}"}]},
            },
        )

    assert resp.status_code == 200, resp.text
    by_metric = {m["metric"]: m for m in resp.json()["metrics"]}
    assert by_metric["exact-match"]["scores"][0]["mean"] == pytest.approx(1.0)
    assert by_metric["llm-judge"]["error"] is None
    assert {path.split("/model/")[1].split("/")[0] for path, _ in seen} == {"judge", "target"}
    for _, headers in seen:
        assert headers.get("X-Nhx-Principal-On-Behalf-Of") == "sub-123"
        assert headers.get("X-Nhx-Principal-Id") == "service:evals"
        assert "Authorization" not in headers


def test_gateway_target_is_called_as_resolved_when_auth_is_off(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With auth off there is no caller to call as, so the target keeps its URL and no proxy starts."""
    called: list[str] = []

    async def fake_inference(model, request, max_retries=3, **kwargs) -> dict[str, Any]:
        del request, max_retries, kwargs
        called.append(model.url)
        return _chat_response("Paris")

    monkeypatch.setattr(benchmark_execution, "make_inference_request", fake_inference)
    monkeypatch.setattr(live_routes, "current_auth_context", lambda: _EDITOR)
    monkeypatch.setattr(live_routes, "platform_auth_enabled", lambda: False)
    target_url = "http://nemo-api:8080" + _GATEWAY_ROUTE.format(name="target")

    resp = client.post(
        _BASE,
        json={
            "dataset": [{"expected": "Paris", "question": "Capital of France?"}],
            "metrics": [_exact_match_metric()],
            "target": {"url": target_url, "name": "target"},
            "prompt_template": {"messages": [{"role": "user", "content": "{{item.question}}"}]},
        },
    )

    assert resp.status_code == 200, resp.text
    assert called == [target_url]
