# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for job remote scheduling and schema explanation."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.job import NemoJob
from nemo_helix_plugin.scheduler import NemoJobScheduler
from pydantic import BaseModel


def _spec_async_sdk() -> AsyncNemoClient:
    return AsyncNemoClient(base_url="http://platform.test", workspace="default")


class _LegacyRawJob(NemoJob):
    """No schema declared."""

    name = "legacy-raw"
    description = "Legacy job without spec_schema."

    def run(self, config: dict) -> dict:
        return {"got": config}


def _mock_transport(capture: dict[str, str]) -> httpx.MockTransport:
    """Build a transport that captures the request and returns a canned job."""

    def handler(request: httpx.Request) -> httpx.Response:
        capture["url"] = str(request.url)
        capture["method"] = request.method
        capture["body"] = request.read().decode("utf-8")
        return httpx.Response(200, json={"id": "job-123", "status": "queued"})

    return httpx.MockTransport(handler)


class _NamespacedJob(NemoJob):
    """A job defined in a module whose top-level package shapes the API segment."""

    name = "example"


# Force the module on these fixture classes so URL construction sees a stable
# ``{api}`` segment regardless of how pytest rewrote the test module path.
# This mirrors what real plugin jobs get from `<plugin_name>.jobs.<name>`.
_NamespacedJob.__module__ = "my_tests_plugin.jobs.example"


class _CollectionOverrideJob(NemoJob):
    name = "custom"
    job_collection_path = "/custom-jobs"


_CollectionOverrideJob.__module__ = "my_tests_plugin.jobs.custom"


class TestSubmitRemoteURL:
    def test_default_endpoint_applied(self) -> None:
        scheduler = NemoJobScheduler()
        url = scheduler._build_submit_url(
            _NamespacedJob,
            base_url="https://nhx.test",
            workspace="ws-a",
        )
        assert url == "https://nhx.test/apis/my-tests-plugin/v2/workspaces/ws-a/jobs/example"

    def test_job_collection_path_override_honored(self) -> None:
        scheduler = NemoJobScheduler()
        url = scheduler._build_submit_url(
            _CollectionOverrideJob,
            base_url="https://nhx.test",
            workspace="ws-a",
        )
        assert url == "https://nhx.test/apis/my-tests-plugin/v2/workspaces/ws-a/custom-jobs"

    def test_missing_base_url_raises(self) -> None:
        scheduler = NemoJobScheduler()
        with pytest.raises(ValueError, match="requires base_url"):
            scheduler._build_submit_url(_NamespacedJob, base_url=None, workspace="ws")


class _FakeEntryPoint:
    """Stands in for ``importlib.metadata.EntryPoint``: a ``value`` string and a ``load`` hook."""

    def __init__(self, value: str, loaded: object = None, *, error: Exception | None = None) -> None:
        self.value = value
        self._loaded = loaded
        self._error = error
        self.loads = 0

    def load(self) -> object:
        self.loads += 1
        if self._error is not None:
            raise self._error
        return self._loaded


def _not_loadable(value: str) -> _FakeEntryPoint:
    return _FakeEntryPoint(value, error=AssertionError(f"{value} must not be imported"))


class TestApiSegmentFor:
    """Cover ``_api_segment_for``, which builds the ``{api}`` portion of submit URLs."""

    @staticmethod
    def _install(monkeypatch: pytest.MonkeyPatch, entries: dict[str, _FakeEntryPoint]) -> None:
        monkeypatch.setattr("nemo_helix_plugin.discovery.discover_entry_points", lambda group: entries)

    def test_matches_entry_point_value_without_loading_any_job(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nemo_helix_plugin.scheduler import _api_segment_for

        class _J(NemoJob):
            name = "evaluate"

        _J.__module__ = "nemo_agents_plugin.jobs.evaluate_agent"
        target = f"{_J.__module__}:{_J.__qualname__}"
        entries = {
            "anonymizer.run": _not_loadable("nemo_anonymizer_plugin.jobs.run:RunJob"),
            "agents.evaluate": _not_loadable(target),
            "evals.evaluate": _not_loadable("nemo_evals.jobs.evaluate:EvaluateJob"),
        }
        self._install(monkeypatch, entries)

        assert _api_segment_for(_J) == "agents"
        assert all(entry.loads == 0 for entry in entries.values())

    def test_loads_only_same_named_candidates_for_a_reexported_class(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nemo_helix_plugin.scheduler import _api_segment_for

        class _J(NemoJob):
            name = "evaluate"

        _J.__module__ = "nemo_agents_plugin.jobs._impl"
        other = _FakeEntryPoint("nemo_evals.jobs.evaluate:EvaluateJob", loaded=object())
        reexport = _FakeEntryPoint("nemo_agents_plugin.jobs:EvaluateAgentJob", loaded=_J)
        unrelated = _not_loadable("nemo_anonymizer_plugin.jobs.run:RunJob")
        self._install(monkeypatch, {"anonymizer.run": unrelated, "agents.evaluate": reexport, "evals.evaluate": other})

        assert _api_segment_for(_J) == "agents"
        assert unrelated.loads == 0

    def test_matches_value_even_when_name_breaks_the_key_convention(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nemo_helix_plugin.scheduler import _api_segment_for

        class _J(NemoJob):
            name = "not-the-key-suffix"

        _J.__module__ = "nemo_agents_plugin.jobs.evaluate_agent"
        self._install(monkeypatch, {"agents.evaluate": _not_loadable(f"{_J.__module__}:{_J.__qualname__}")})

        assert _api_segment_for(_J) == "agents"

    def test_finds_a_reexport_whose_name_breaks_the_key_convention(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nemo_helix_plugin.scheduler import _api_segment_for

        class _J(NemoJob):
            name = "not-the-key-suffix"

        _J.__module__ = "nemo_agents_plugin.jobs._impl"
        reexport = _FakeEntryPoint("nemo_agents_plugin.jobs:EvaluateAgentJob", loaded=_J)
        other = _FakeEntryPoint("nemo_evals.jobs.evaluate:EvaluateJob", loaded=object())
        self._install(monkeypatch, {"agents.evaluate": reexport, "evals.evaluate": other})

        assert _api_segment_for(_J) == "agents"

    def test_skips_a_candidate_that_fails_to_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nemo_helix_plugin.scheduler import _api_segment_for

        class _J(NemoJob):
            name = "evaluate"

        _J.__module__ = "nemo_agents_plugin.jobs._impl"
        broken = _FakeEntryPoint("nemo_broken.jobs:EvaluateJob", error=ImportError("boom"))
        reexport = _FakeEntryPoint("nemo_agents_plugin.jobs:EvaluateAgentJob", loaded=_J)
        self._install(monkeypatch, {"broken.evaluate": broken, "agents.evaluate": reexport})

        assert _api_segment_for(_J) == "agents"

    def test_falls_back_to_module_when_not_registered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nemo_helix_plugin.scheduler import _api_segment_for

        class _J(NemoJob):
            name = "say-hello"

        _J.__module__ = "nemo_example_plugin.jobs.say_hello"
        unrelated = _FakeEntryPoint("nemo_anonymizer_plugin.jobs.run:RunJob", loaded=object())
        self._install(monkeypatch, {"anonymizer.run": unrelated})
        assert _api_segment_for(_J) == "example-plugin"

    def test_fallback_strips_nemo_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nemo_helix_plugin.scheduler import _api_segment_for

        class _J(NemoJob):
            name = "evaluate"

        _J.__module__ = "nemo_evals.jobs.evaluate"
        self._install(monkeypatch, {})
        assert _api_segment_for(_J) == "evals"

    def test_handles_missing_nemo_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nemo_helix_plugin.scheduler import _api_segment_for

        class _J(NemoJob):
            name = "x"

        _J.__module__ = "tests.fixtures.things"
        self._install(monkeypatch, {})
        assert _api_segment_for(_J) == "tests"


class TestSubmitRemoteBody:
    def test_body_carries_spec_profile_options_and_metadata(self) -> None:
        scheduler = NemoJobScheduler()
        body = scheduler._build_submit_body(
            {"num_records": 100},
            profile="research",
            options={"slurm": {"nodes": 4}},
            metadata={"name": "nightly", "project": "dd-prod"},
        )
        assert body == {
            "name": "nightly",
            "project": "dd-prod",
            "spec": {"num_records": 100},
            "profile": "research",
            "options": {"slurm": {"nodes": 4}},
        }

    def test_body_omits_profile_when_none(self) -> None:
        scheduler = NemoJobScheduler()
        body = scheduler._build_submit_body({"x": 1}, profile=None, options=None, metadata=None)
        assert body == {"spec": {"x": 1}}

    def test_body_omits_empty_options(self) -> None:
        scheduler = NemoJobScheduler()
        body = scheduler._build_submit_body({"x": 1}, profile="p", options={}, metadata=None)
        assert body == {"spec": {"x": 1}, "profile": "p"}


class TestSubmitRemoteHTTP:
    def test_posts_to_plugin_service_and_returns_response(self) -> None:
        capture: dict[str, str] = {}
        client = httpx.Client(transport=_mock_transport(capture))
        scheduler = NemoJobScheduler()

        result = scheduler.submit_remote(
            _NamespacedJob,
            {"foo": "bar"},
            base_url="https://nhx.test",
            workspace="ws-a",
            profile="research",
            options={"slurm": {"nodes": 4}},
            metadata={"name": "sub-1"},
            http_client=client,
        )

        assert result == {"id": "job-123", "status": "queued"}
        assert capture["method"] == "POST"
        assert capture["url"] == "https://nhx.test/apis/my-tests-plugin/v2/workspaces/ws-a/jobs/example"
        body = json.loads(capture["body"])
        assert body["spec"] == {"foo": "bar"}
        assert body["profile"] == "research"
        assert body["options"] == {"slurm": {"nodes": 4}}
        assert body["name"] == "sub-1"

    def test_http_error_propagates(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(422, json={"error": "bad spec"})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        scheduler = NemoJobScheduler()
        with pytest.raises(httpx.HTTPStatusError):
            scheduler.submit_remote(
                _NamespacedJob,
                {},
                base_url="https://nhx.test",
                http_client=client,
            )

    def test_default_client_uses_the_configured_ca_bundle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NHX_CLIENT_SSL_CERT_FILE", "/etc/ssl/private-ca.pem")
        seen: dict[str, object] = {}
        real_client = httpx.Client

        def _client(**kwargs: object) -> httpx.Client:
            seen.update(kwargs)
            return real_client(transport=_mock_transport({}))

        monkeypatch.setattr("nemo_helix_plugin.scheduler.httpx", SimpleNamespace(Client=_client))
        NemoJobScheduler().submit_remote(_NamespacedJob, {}, base_url="https://nhx.test")

        assert seen["verify"] == "/etc/ssl/private-ca.pem"


class _ExplainSpec(BaseModel):
    name: str
    count: int = 1


class _ExplainJob(NemoJob):
    name = "example"
    spec_schema = _ExplainSpec


_ExplainJob.__module__ = "my_tests_plugin.jobs.example"


class _ExplainInputSpec(BaseModel):
    raw: str


class _ExplainInputJob(NemoJob):
    name = "example-in"
    spec_schema = _ExplainSpec
    input_spec_schema = _ExplainInputSpec


_ExplainInputJob.__module__ = "my_tests_plugin.jobs.example_in"


class _NoSchemaJob(NemoJob):
    name = "raw"


_NoSchemaJob.__module__ = "my_tests_plugin.jobs.raw"


class TestExplain:
    def test_reads_spec_schema_from_pydantic_locally(self) -> None:
        bundle = NemoJobScheduler().explain(_ExplainJob, profile="research")

        assert bundle["job_key"].endswith(".example")
        assert bundle["endpoint"] == "/apis/my-tests-plugin/v2/workspaces/{workspace}/jobs/example"
        assert bundle["profile"] == "research"
        assert bundle["profile_providers"] == []
        assert bundle["options"] == {}

        spec = bundle["spec_schema"]
        assert spec is not None
        assert spec["type"] == "object"
        assert set(spec["properties"]) == {"name", "count"}
        assert spec["required"] == ["name"]
        assert bundle["input_spec_schema"] is None

    def test_returns_input_spec_schema_when_declared(self) -> None:
        bundle = NemoJobScheduler().explain(_ExplainInputJob)

        assert bundle["spec_schema"] is not None
        inp = bundle["input_spec_schema"]
        assert inp is not None
        assert set(inp["properties"]) == {"raw"}

    def test_returns_none_schemas_when_job_declares_no_spec_schema(self) -> None:
        bundle = NemoJobScheduler().explain(_NoSchemaJob)

        assert bundle["spec_schema"] is None
        assert bundle["input_spec_schema"] is None
        assert bundle["endpoint"].endswith("/jobs/raw")

    def test_works_without_any_network_context(self) -> None:
        bundle = NemoJobScheduler().explain(_ExplainJob)

        assert "{workspace}" in bundle["endpoint"]


class _DummySpec(BaseModel):
    """Placeholder BaseModel for tests that only care the call raises."""


class TestCompileMarker:
    def test_compile_raises_when_not_overridden(self) -> None:
        with pytest.raises(NotImplementedError, match="must override compile"):
            asyncio.run(
                _LegacyRawJob.compile(
                    workspace="ws",
                    spec=_DummySpec(),
                    entity_client=None,
                    job_name=None,
                    async_sdk=_spec_async_sdk(),
                )
            )
