# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the garak plugin SDK CRUD sub-resources and ``run`` helper.

Each CRUD test stubs ``platform.http`` with a ``MagicMock(spec=httpx.Client)``
(or ``AsyncMock(spec=httpx.AsyncClient)``) so we can assert on the URL and
JSON body the SDK actually sends — same pattern the evals plugin uses in
``plugins/nemo-evals/tests/test_sdk.py``.

``test_run_*`` patches ``nemo_garak.sdk.AuditJob`` so the test never actually
shells out to garak; we just verify the SDK builds the right ``AuditInputSpec``
payload and calls the job with an explicit local ``JobContext``.
"""

from __future__ import annotations

import io
import logging
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from nemo_garak.entities import (
    AuditConfig,
    AuditPluginsData,
    AuditReportData,
    AuditRunData,
    AuditSystemData,
    AuditTarget,
)
from nemo_garak.sdk import AsyncGarakPluginResource, GarakPluginResource
from nemo_garak.sdk_resources.job_resources import AsyncGarakJobResource, GarakJobResource
from nemo_helix_plugin.client.auth import AsyncFromSyncTokenProvider, StaticToken
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.job_context import JobContext

NOW = datetime.now(timezone.utc)


class _SyncHelix(NemoClient):
    """Sync typed client over a mocked ``httpx.Client`` (exposed as ``http``)."""

    http: MagicMock

    def __init__(self) -> None:
        self.http = MagicMock(spec=httpx.Client)
        super().__init__(base_url="http://test:8000", http_client=self.http)


class _AsyncHelix(AsyncNemoClient):
    """Async typed client over a mocked ``httpx.AsyncClient`` (exposed as ``http``)."""

    http: AsyncMock

    def __init__(self) -> None:
        self.http = AsyncMock(spec=httpx.AsyncClient)
        super().__init__(base_url="http://test:8000", http_client=self.http)


def _config_payload(name: str = "cfg-1", workspace: str = "default", **overrides: Any) -> dict:
    """Return the wire shape the FastAPI route returns for an AuditConfig."""
    base = {
        "id": f"garak-audit-config-{name}-id",
        "name": name,
        "workspace": workspace,
        "entity_type": "auditor_audit_config",
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
        "description": None,
        "system": AuditSystemData().model_dump(mode="json"),
        "run": AuditRunData().model_dump(mode="json"),
        "plugins": AuditPluginsData().model_dump(mode="json"),
        "reporting": AuditReportData().model_dump(mode="json"),
    }
    base.update(overrides)
    return base


def _target_payload(name: str = "tgt-1", workspace: str = "default", **overrides: Any) -> dict:
    base = {
        "id": f"garak-audit-target-{name}-id",
        "name": name,
        "workspace": workspace,
        "entity_type": "auditor_audit_target",
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
        "description": None,
        "type": "nim",
        "model": "meta/llama-3.1-8b-instruct",
        "options": {},
    }
    base.update(overrides)
    return base


def _ok_response(payload: dict, *, status_code: int = 200) -> MagicMock:
    response = MagicMock(spec=httpx.Response)
    response.status_code = status_code
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


# ---------------------------------------------------------------------------
# Sync CRUD: configs
# ---------------------------------------------------------------------------


class TestSyncConfigs:
    def test_create_posts_to_workspace_route_with_full_body(self) -> None:
        platform = _SyncHelix()
        platform.http.post.return_value = _ok_response(_config_payload(name="cfg-1"), status_code=201)
        resource = GarakPluginResource(platform)

        cfg = resource.configs.create(
            workspace="default",
            name="cfg-1",
            description="hello",
            system=AuditSystemData(lite=True, parallel_attempts=4),
            run=AuditRunData(generations=3),
        )

        assert isinstance(cfg, AuditConfig)
        assert cfg.name == "cfg-1"
        assert cfg.workspace == "default"
        platform.http.post.assert_called_once()
        url, kwargs = platform.http.post.call_args[0], platform.http.post.call_args.kwargs
        assert url == ("http://test:8000/apis/garak/v2/workspaces/default/configs",)
        body = kwargs["json"]
        assert body["name"] == "cfg-1"
        assert body["description"] == "hello"
        assert body["system"]["lite"] is True
        assert body["system"]["parallel_attempts"] == 4
        assert body["run"]["generations"] == 3

    def test_create_fills_default_subblocks_when_omitted(self) -> None:
        platform = _SyncHelix()
        platform.http.post.return_value = _ok_response(_config_payload(), status_code=201)
        resource = GarakPluginResource(platform)

        resource.configs.create(workspace="default", name="cfg-1")

        body = platform.http.post.call_args.kwargs["json"]
        # CreateAuditConfigRequest defaults must round-trip even when caller omits everything.
        assert body["system"] == AuditSystemData().model_dump(mode="json")
        assert body["run"] == AuditRunData().model_dump(mode="json")
        assert body["plugins"] == AuditPluginsData().model_dump(mode="json")
        assert body["reporting"] == AuditReportData().model_dump(mode="json")

    def test_list_forwards_pagination_params(self) -> None:
        platform = _SyncHelix()
        platform.http.get.return_value = _ok_response(
            {
                "data": [],
                "pagination": {"page": 2, "page_size": 5, "total_pages": 0, "total_results": 0},
                "sort": "name",
            }
        )
        resource = GarakPluginResource(platform)

        body = resource.configs.list(workspace="prod", page=2, page_size=5, sort="name")

        assert body["pagination"]["page"] == 2
        url = platform.http.get.call_args.args[0]
        params = platform.http.get.call_args.kwargs["params"]
        assert url == "http://test:8000/apis/garak/v2/workspaces/prod/configs"
        assert params == {"page": 2, "page_size": 5, "sort": "name"}

    def test_get_hits_named_route_and_returns_entity(self) -> None:
        platform = _SyncHelix()
        platform.http.get.return_value = _ok_response(_config_payload(name="cfg-1"))
        resource = GarakPluginResource(platform)

        cfg = resource.configs.get(workspace="default", name="cfg-1")

        assert isinstance(cfg, AuditConfig)
        assert cfg.name == "cfg-1"
        platform.http.get.assert_called_once_with(
            "http://test:8000/apis/garak/v2/workspaces/default/configs/cfg-1",
        )

    def test_update_puts_full_body(self) -> None:
        platform = _SyncHelix()
        platform.http.put.return_value = _ok_response(_config_payload(name="cfg-1", description="new"))
        resource = GarakPluginResource(platform)

        cfg = resource.configs.update(workspace="default", name="cfg-1", description="new")

        assert cfg.description == "new"
        url = platform.http.put.call_args.args[0]
        body = platform.http.put.call_args.kwargs["json"]
        assert url == "http://test:8000/apis/garak/v2/workspaces/default/configs/cfg-1"
        assert body["description"] == "new"

    def test_delete_hits_named_route(self) -> None:
        platform = _SyncHelix()
        response = MagicMock(spec=httpx.Response)
        response.status_code = 204
        response.raise_for_status.return_value = None
        platform.http.delete.return_value = response
        resource = GarakPluginResource(platform)

        result = resource.configs.delete(workspace="default", name="cfg-1")

        assert result is None
        platform.http.delete.assert_called_once_with(
            "http://test:8000/apis/garak/v2/workspaces/default/configs/cfg-1",
        )


# ---------------------------------------------------------------------------
# Sync CRUD: targets
# ---------------------------------------------------------------------------


class TestSyncTargets:
    def test_create_posts_to_workspace_route(self) -> None:
        platform = _SyncHelix()
        platform.http.post.return_value = _ok_response(_target_payload(name="tgt-1"), status_code=201)
        resource = GarakPluginResource(platform)

        tgt = resource.targets.create(
            workspace="default",
            name="tgt-1",
            type="nim",
            model="meta/llama-3.1-8b-instruct",
            options={"uri": "http://localhost:9000/v1"},
            description="local nim",
        )

        assert isinstance(tgt, AuditTarget)
        assert tgt.name == "tgt-1"
        platform.http.post.assert_called_once()
        url = platform.http.post.call_args.args[0]
        body = platform.http.post.call_args.kwargs["json"]
        assert url == "http://test:8000/apis/garak/v2/workspaces/default/targets"
        assert body == {
            "name": "tgt-1",
            "description": "local nim",
            "type": "nim",
            "model": "meta/llama-3.1-8b-instruct",
            "options": {"uri": "http://localhost:9000/v1"},
        }

    def test_get_and_delete_hit_named_route(self) -> None:
        platform = _SyncHelix()
        platform.http.get.return_value = _ok_response(_target_payload(name="tgt-1"))
        delete_response = MagicMock(spec=httpx.Response)
        delete_response.status_code = 204
        delete_response.raise_for_status.return_value = None
        platform.http.delete.return_value = delete_response
        resource = GarakPluginResource(platform)

        tgt = resource.targets.get(workspace="default", name="tgt-1")
        resource.targets.delete(workspace="default", name="tgt-1")

        assert isinstance(tgt, AuditTarget)
        platform.http.get.assert_called_once_with(
            "http://test:8000/apis/garak/v2/workspaces/default/targets/tgt-1",
        )
        platform.http.delete.assert_called_once_with(
            "http://test:8000/apis/garak/v2/workspaces/default/targets/tgt-1",
        )

    def test_list_and_update_round_trip(self) -> None:
        platform = _SyncHelix()
        platform.http.get.return_value = _ok_response(
            {"data": [_target_payload(name="a"), _target_payload(name="b")], "pagination": None, "sort": "-created_at"}
        )
        platform.http.put.return_value = _ok_response(_target_payload(name="tgt-1", model="new-model"))
        resource = GarakPluginResource(platform)

        listed = resource.targets.list(workspace="default")
        assert [t["name"] for t in listed["data"]] == ["a", "b"]

        updated = resource.targets.update(
            workspace="default",
            name="tgt-1",
            type="nim",
            model="new-model",
        )
        assert updated.model == "new-model"


# ---------------------------------------------------------------------------
# Sub-resource caching
# ---------------------------------------------------------------------------


def test_configs_and_targets_properties_are_cached() -> None:
    platform = _SyncHelix()
    resource = GarakPluginResource(platform)

    cached_configs = resource.configs
    cached_targets = resource.targets
    assert resource.configs is cached_configs
    assert resource.targets is cached_targets


# ---------------------------------------------------------------------------
# Sync run()
# ---------------------------------------------------------------------------


class TestSyncRun:
    def test_resolves_name_strings_via_get_then_calls_job(self) -> None:
        platform = _SyncHelix()
        platform.http.get.side_effect = [
            _ok_response(_config_payload(name="my-cfg", workspace="default")),
            _ok_response(_target_payload(name="my-tgt", workspace="default")),
        ]
        job = MagicMock()
        job.run.return_value = {"status": "completed", "returncode": 0, "results": {}}

        with patch("nemo_garak.sdk.AuditJob", return_value=job):
            resource = GarakPluginResource(platform)
            result = resource.run(config="my-cfg", target="my-tgt", workspace="default")

        assert result["status"] == "completed"
        # Resolved both entities via two sync GETs.
        assert platform.http.get.call_count == 2
        platform.http.get.assert_any_call(
            "http://test:8000/apis/garak/v2/workspaces/default/configs/my-cfg",
        )
        platform.http.get.assert_any_call(
            "http://test:8000/apis/garak/v2/workspaces/default/targets/my-tgt",
        )

        # Spec handed to the job must carry inline entities (not strings).
        job.run.assert_called_once()
        args, kwargs = job.run.call_args
        spec_dict = args[0]
        assert isinstance(spec_dict["config"], dict)
        assert spec_dict["config"]["name"] == "my-cfg"
        assert isinstance(spec_dict["target"], dict)
        assert spec_dict["target"]["name"] == "my-tgt"
        # The job gets a typed client adapted onto the SDK's transport.
        assert isinstance(kwargs["sdk"], NemoClient)
        assert kwargs["sdk"]._http is platform.http
        assert isinstance(kwargs["ctx"], JobContext)
        assert kwargs["ctx"].workspace == "default"

    def test_inline_entities_skip_http_resolution(self) -> None:
        platform = _SyncHelix()
        job = MagicMock()
        job.run.return_value = {"status": "completed", "returncode": 0, "results": {}}

        inline_config = AuditConfig(name="inline-cfg", workspace="default")
        inline_target = AuditTarget(name="inline-tgt", workspace="default", type="nim", model="m")

        with patch("nemo_garak.sdk.AuditJob", return_value=job):
            resource = GarakPluginResource(platform)
            resource.run(config=inline_config, target=inline_target)

        # No HTTP roundtrip — inline entities go straight to the job.
        platform.http.get.assert_not_called()
        spec_dict = job.run.call_args.args[0]
        assert spec_dict["config"]["name"] == "inline-cfg"
        assert spec_dict["target"]["name"] == "inline-tgt"
        ctx = job.run.call_args.kwargs["ctx"]
        assert isinstance(ctx, JobContext)
        assert ctx.workspace == "default"

    def test_workspace_qualified_name_parses_workspace_from_string(self) -> None:
        platform = _SyncHelix()
        platform.http.get.side_effect = [
            _ok_response(_config_payload(name="cfg-1", workspace="prod")),
            _ok_response(_target_payload(name="tgt-1", workspace="staging")),
        ]
        job = MagicMock()
        job.run.return_value = {"status": "completed", "returncode": 0, "results": {}}

        with patch("nemo_garak.sdk.AuditJob", return_value=job):
            resource = GarakPluginResource(platform)
            resource.run(config="prod/cfg-1", target="staging/tgt-1", workspace="default")

        # GETs must use the workspace from the qualified name, not the default.
        platform.http.get.assert_any_call(
            "http://test:8000/apis/garak/v2/workspaces/prod/configs/cfg-1",
        )
        platform.http.get.assert_any_call(
            "http://test:8000/apis/garak/v2/workspaces/staging/targets/tgt-1",
        )
        # The run workspace used by JobContext still comes from the kwarg.
        ctx = job.run.call_args.kwargs["ctx"]
        assert isinstance(ctx, JobContext)
        assert ctx.workspace == "default"


# ---------------------------------------------------------------------------
# Job submission: submit / list_jobs / get_job
# ---------------------------------------------------------------------------

_JOB_PAYLOAD = {
    "id": "platform-job-original",
    "name": "audit-job-abc123",
    "workspace": "default",
    "status": "created",
}

_JOBS_LIST_PAYLOAD = {
    "data": [_JOB_PAYLOAD],
    "pagination": {"page": 1, "page_size": 20, "total_pages": 1, "total_results": 1},
}


class TestSyncJobMethods:
    def test_submit_with_string_refs_posts_correct_url_and_body(self) -> None:
        platform = _SyncHelix()
        platform.http.post.return_value = _ok_response(_JOB_PAYLOAD, status_code=201)
        resource = GarakPluginResource(platform)

        result = resource.submit(config="ws/my-cfg", target="ws/my-tgt", workspace="ws")

        assert isinstance(result, GarakJobResource)
        assert result.name == "audit-job-abc123"
        platform.http.post.assert_called_once()
        url = platform.http.post.call_args.args[0]
        body = platform.http.post.call_args.kwargs["json"]
        assert url == "http://test:8000/apis/garak/v2/workspaces/ws/jobs/audit"
        assert body["spec"]["config"] == "ws/my-cfg"
        assert body["spec"]["target"] == "ws/my-tgt"
        assert body["spec"]["max_probe_retries"] == 0
        assert body["spec"]["fail_job_on_retries_exhausted"] is True

    def test_submit_with_inline_entities_serialises_full_dict(self) -> None:
        platform = _SyncHelix()
        platform.http.post.return_value = _ok_response(_JOB_PAYLOAD, status_code=201)
        resource = GarakPluginResource(platform)

        cfg = AuditConfig(name="cfg-1", workspace="default")
        tgt = AuditTarget(name="tgt-1", workspace="default", type="nim", model="llama")
        result = resource.submit(config=cfg, target=tgt, workspace="default")

        assert isinstance(result, GarakJobResource)
        body = platform.http.post.call_args.kwargs["json"]
        assert isinstance(body["spec"]["config"], dict)
        assert body["spec"]["config"]["name"] == "cfg-1"
        assert isinstance(body["spec"]["target"], dict)
        assert body["spec"]["target"]["model"] == "llama"

    def test_submit_defaults_workspace_to_default(self) -> None:
        platform = _SyncHelix()
        platform.http.post.return_value = _ok_response(_JOB_PAYLOAD, status_code=201)
        resource = GarakPluginResource(platform)

        result = resource.submit(config="my-cfg", target="my-tgt")

        assert isinstance(result, GarakJobResource)
        url = platform.http.post.call_args.args[0]
        assert "/workspaces/default/" in url

    def test_list_jobs_hits_collection_url_with_pagination(self) -> None:
        platform = _SyncHelix()
        platform.http.get.return_value = _ok_response(_JOBS_LIST_PAYLOAD)
        resource = GarakPluginResource(platform)

        result = resource.list_jobs(workspace="ws", page=2, page_size=5)

        assert result == _JOBS_LIST_PAYLOAD
        url = platform.http.get.call_args.args[0]
        params = platform.http.get.call_args.kwargs["params"]
        assert url == "http://test:8000/apis/garak/v2/workspaces/ws/jobs/audit"
        assert params == {"page": 2, "page_size": 5}

    def test_get_job_hits_named_url(self) -> None:
        platform = _SyncHelix()
        platform.http.get.return_value = _ok_response(_JOB_PAYLOAD)
        resource = GarakPluginResource(platform)

        result = resource.get_job("audit-job-abc123", workspace="ws")

        assert result == _JOB_PAYLOAD
        platform.http.get.assert_called_once_with(
            "http://test:8000/apis/garak/v2/workspaces/ws/jobs/audit/audit-job-abc123",
        )


@pytest.mark.asyncio
class TestAsyncJobMethods:
    async def test_submit_posts_correct_url_and_body(self) -> None:
        platform = _AsyncHelix()
        platform.http.post.return_value = _ok_response(_JOB_PAYLOAD, status_code=201)
        resource = AsyncGarakPluginResource(platform)

        result = await resource.submit(config="ws/my-cfg", target="ws/my-tgt", workspace="ws")

        assert isinstance(result, AsyncGarakJobResource)
        assert result.name == "audit-job-abc123"
        url = platform.http.post.call_args.args[0]
        body = platform.http.post.call_args.kwargs["json"]
        assert url == "http://test:8000/apis/garak/v2/workspaces/ws/jobs/audit"
        assert body["spec"]["config"] == "ws/my-cfg"
        assert body["spec"]["target"] == "ws/my-tgt"

    async def test_list_jobs_hits_collection_url(self) -> None:
        platform = _AsyncHelix()
        platform.http.get.return_value = _ok_response(_JOBS_LIST_PAYLOAD)
        resource = AsyncGarakPluginResource(platform)

        result = await resource.list_jobs(workspace="ws")

        assert result == _JOBS_LIST_PAYLOAD
        url = platform.http.get.call_args.args[0]
        assert url == "http://test:8000/apis/garak/v2/workspaces/ws/jobs/audit"

    async def test_get_job_hits_named_url(self) -> None:
        platform = _AsyncHelix()
        platform.http.get.return_value = _ok_response(_JOB_PAYLOAD)
        resource = AsyncGarakPluginResource(platform)

        result = await resource.get_job("audit-job-abc123", workspace="ws")

        assert result == _JOB_PAYLOAD
        platform.http.get.assert_called_once_with(
            "http://test:8000/apis/garak/v2/workspaces/ws/jobs/audit/audit-job-abc123",
        )


# ---------------------------------------------------------------------------
# Async smoke tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_configs_create_posts_to_workspace_route() -> None:
    platform = _AsyncHelix()
    platform.http.post.return_value = _ok_response(_config_payload(name="cfg-1"), status_code=201)
    resource = AsyncGarakPluginResource(platform)

    cfg = await resource.configs.create(workspace="default", name="cfg-1", description="hi")

    assert isinstance(cfg, AuditConfig)
    assert cfg.name == "cfg-1"
    platform.http.post.assert_called_once()
    url = platform.http.post.call_args.args[0]
    assert url == "http://test:8000/apis/garak/v2/workspaces/default/configs"


@pytest.mark.asyncio
async def test_async_run_resolves_names_and_calls_job_in_thread() -> None:
    platform = _AsyncHelix()
    platform.http.get.side_effect = [
        _ok_response(_config_payload(name="my-cfg")),
        _ok_response(_target_payload(name="my-tgt")),
    ]
    job = MagicMock()
    job.run.return_value = {"status": "completed", "returncode": 0, "results": {}}

    with (
        patch("nemo_garak.sdk.AuditJob", return_value=job) as audit_job_cls,
        patch("nemo_garak.sdk.to_thread", new=AsyncMock(return_value=job.run.return_value)) as to_thread,
    ):
        resource = AsyncGarakPluginResource(platform)
        result = await resource.run(config="my-cfg", target="my-tgt", workspace="default")

    assert result["status"] == "completed"
    audit_job_cls.assert_called_once_with()
    # Job call is dispatched via asyncio.to_thread so the caller's loop stays free.
    to_thread.assert_awaited_once()
    call = to_thread.await_args
    assert call is not None
    assert call.args[0] is job.run
    spec_dict = call.args[1]
    assert spec_dict["config"]["name"] == "my-cfg"
    assert spec_dict["target"]["name"] == "my-tgt"
    # The job gets a typed client adapted onto the SDK's transport.
    assert isinstance(call.kwargs["async_sdk"], AsyncNemoClient)
    assert call.kwargs["async_sdk"]._http is platform.http
    assert isinstance(call.kwargs["ctx"], JobContext)
    assert call.kwargs["ctx"].workspace == "default"


# ---------------------------------------------------------------------------
# GarakJobResource
# ---------------------------------------------------------------------------

_STATUS_PAYLOAD = {
    "id": "platform-job-original",
    "name": "audit-job-abc123",
    "status": "active",
    "workspace": "default",
}


def _make_tar_bytes() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        content = b"report data"
        info = tarfile.TarInfo(name="report.jsonl")
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


@pytest.fixture
def wait_log_pages() -> list[MagicMock]:
    # Warning captured from HelixTaskLoggingProvider with log_format="json".
    platform_warning = (
        '{"level": "warning", "logger": "nemo_garak.audit", "timestamp": "2026-12-09T20:20:03.146998Z", '
        '"filename": "<string>", "func_name": "<module>", "lineno": 1, "message": "Processing probe"}'
    )
    entries = [
        {"message": platform_warning},
        {"message": "plain text"},
        {"message": "{malformed"},
        {"message": '{"message":"missing metadata"}'},
        {"message": '{"logger":"nemo_garak","level":42,"message":"bad severity"}'},
        {"message": '{"name":"other","levelname":"ERROR","message":"unrelated"}'},
        {"message": None},
    ]
    legacy = {"message": 'prefix {"name":"nemo_garak.audit","levelname":"INFO","message":"Legacy record"}'}
    return [_ok_response({"data": entries, "next_page": "page-2"}), _ok_response({"data": [legacy]})]


class TestGarakJobResource:
    def _make_resource(self) -> tuple[_SyncHelix, GarakJobResource]:
        platform = _SyncHelix()
        resource = GarakJobResource(
            job_name="audit-job-abc123",
            platform=platform,
            workspace="default",
        )
        return platform, resource

    def test_name_property(self) -> None:
        _, resource = self._make_resource()
        assert resource.name == "audit-job-abc123"

    def test_get_job_hits_named_url(self) -> None:
        platform, resource = self._make_resource()
        platform.http.get.return_value = _ok_response(_JOB_PAYLOAD)

        result = resource.get_job()

        assert result == _JOB_PAYLOAD
        platform.http.get.assert_called_once_with(
            "http://test:8000/apis/garak/v2/workspaces/default/jobs/audit/audit-job-abc123"
        )

    def test_get_job_status_hits_status_url(self) -> None:
        platform, resource = self._make_resource()
        platform.http.get.return_value = _ok_response({"id": "platform-job-original", "status": "active"})

        status = resource.get_job_status()

        assert status == "active"
        platform.http.get.assert_called_once_with(
            "http://test:8000/apis/garak/v2/workspaces/default/jobs/audit/audit-job-abc123/status"
        )

    def test_check_if_complete_returns_true_when_completed(self) -> None:
        platform, resource = self._make_resource()
        platform.http.get.return_value = _ok_response({"id": "platform-job-original", "status": "completed"})
        assert resource.check_if_complete() is True

    def test_check_if_complete_returns_false_when_active(self) -> None:
        platform, resource = self._make_resource()
        platform.http.get.return_value = _ok_response({"id": "platform-job-original", "status": "active"})
        assert resource.check_if_complete() is False

    def test_check_if_complete_raises_when_requested(self) -> None:
        platform, resource = self._make_resource()
        platform.http.get.return_value = _ok_response({"id": "platform-job-original", "status": "error"})
        with pytest.raises(RuntimeError):
            resource.check_if_complete(raise_if_not_complete=True)

    def test_wait_until_done_polls_until_completed(
        self, wait_log_pages: list[MagicMock], caplog: pytest.LogCaptureFixture
    ) -> None:
        platform, resource = self._make_resource()
        caplog.set_level(logging.INFO, logger="nemo_garak.sdk_resources.job_resources")
        active = _ok_response({"id": "platform-job-original", "status": "active"})
        completed = _ok_response({"id": "platform-job-original", "status": "completed"})
        platform.http.get.side_effect = [active, *wait_log_pages, active, *wait_log_pages, completed]

        with patch("nemo_garak.sdk_resources.job_resources._pause"):
            resource.wait_until_done()

        assert [
            (r.levelname, r.getMessage()) for r in caplog.records if r.name == "nemo_garak.sdk_resources.job_resources"
        ] == [
            ("WARNING", "Processing probe"),
            ("INFO", "Legacy record"),
            ("WARNING", "Audit job completed with warnings."),
        ]

    @pytest.mark.parametrize("status", ["error", "cancelled"])
    def test_wait_until_done_exits_on_terminal_failure(
        self, status: str, wait_log_pages: list[MagicMock], caplog: pytest.LogCaptureFixture
    ) -> None:
        platform, resource = self._make_resource()
        active = _ok_response({"id": "platform-job-original", "status": "active"})
        terminal = _ok_response({"id": "platform-job-original", "status": status})
        platform.http.get.side_effect = [active, *wait_log_pages, terminal, *wait_log_pages]

        with patch("nemo_garak.sdk_resources.job_resources._pause"):
            resource.wait_until_done()

        assert f"Audit job terminated with status {status!r}." in caplog.messages

    def test_download_artifacts_raises_when_not_completed(self) -> None:
        platform, resource = self._make_resource()
        platform.http.get.return_value = _ok_response({"id": "platform-job-original", "status": "active"})

        with pytest.raises(RuntimeError, match="status 'active'"):
            resource.download_artifacts()

    def test_download_artifacts_extracts_tarball(self, tmp_path: Path) -> None:
        platform, resource = self._make_resource()
        status_resp = _ok_response({"id": "platform-job-original", "status": "completed"})
        tar_resp = MagicMock(spec=httpx.Response)
        tar_resp.raise_for_status.return_value = None
        tar_resp.content = _make_tar_bytes()
        platform.http.get.side_effect = [status_resp, tar_resp]

        result = resource.download_artifacts(path=tmp_path)

        assert result == tmp_path
        platform.http.get.assert_called_with(
            "http://test:8000/apis/garak/v2/workspaces/default/jobs/audit/platform-job-original/results/artifacts/download"
        )

    def test_poll_safe_returns_fallback_on_transient_error(self) -> None:
        _, resource = self._make_resource()

        def failing() -> str:
            raise ConnectionError("blip")

        result = resource._poll_safe(failing, "cached")
        assert result == "cached"
        assert resource._consecutive_poll_errors == 1

    def test_poll_safe_raises_after_max_consecutive_errors(self) -> None:
        _, resource = self._make_resource()
        resource._consecutive_poll_errors = 4

        def failing() -> str:
            raise ConnectionError("blip")

        with pytest.raises(ConnectionError):
            resource._poll_safe(failing, "cached")
        assert resource._consecutive_poll_errors == 0


@pytest.mark.asyncio
class TestAsyncGarakJobResource:
    def _make_resource(self) -> tuple[_AsyncHelix, AsyncGarakJobResource]:
        platform = _AsyncHelix()
        resource = AsyncGarakJobResource(
            job_name="audit-job-abc123",
            platform=platform,
            workspace="default",
        )
        return platform, resource

    async def test_name_property(self) -> None:
        _, resource = self._make_resource()
        assert resource.name == "audit-job-abc123"

    async def test_get_job_status_hits_status_url(self) -> None:
        platform, resource = self._make_resource()
        platform.http.get.return_value = _ok_response({"id": "platform-job-original", "status": "completed"})

        status = await resource.get_job_status()

        assert status == "completed"
        platform.http.get.assert_called_once_with(
            "http://test:8000/apis/garak/v2/workspaces/default/jobs/audit/audit-job-abc123/status"
        )

    async def test_check_if_complete_returns_true_when_completed(self) -> None:
        platform, resource = self._make_resource()
        platform.http.get.return_value = _ok_response({"id": "platform-job-original", "status": "completed"})
        assert await resource.check_if_complete() is True

    async def test_check_if_complete_raises_when_requested(self) -> None:
        platform, resource = self._make_resource()
        platform.http.get.return_value = _ok_response({"id": "platform-job-original", "status": "cancelled"})
        with pytest.raises(RuntimeError):
            await resource.check_if_complete(raise_if_not_complete=True)

    async def test_wait_until_done_polls_until_completed(
        self, wait_log_pages: list[MagicMock], caplog: pytest.LogCaptureFixture
    ) -> None:
        platform, resource = self._make_resource()
        active = _ok_response({"id": "platform-job-original", "status": "active"})
        completed = _ok_response({"id": "platform-job-original", "status": "completed"})
        platform.http.get.side_effect = [active, *wait_log_pages, active, *wait_log_pages, completed]

        with patch("nemo_garak.sdk_resources.job_resources._async_pause", new=AsyncMock()):
            await resource.wait_until_done()

        assert caplog.messages.count("Processing probe") == 1
        assert "Audit job completed with warnings." in caplog.messages

    async def test_download_artifacts_raises_when_not_completed(self) -> None:
        platform, resource = self._make_resource()
        platform.http.get.return_value = _ok_response({"id": "platform-job-original", "status": "pending"})

        with pytest.raises(RuntimeError, match="status 'pending'"):
            await resource.download_artifacts()

    async def test_download_artifacts_extracts_tarball(self, tmp_path: Path) -> None:
        platform, resource = self._make_resource()
        status_resp = _ok_response({"id": "platform-job-original", "status": "completed"})
        tar_resp = MagicMock(spec=httpx.Response)
        tar_resp.raise_for_status.return_value = None
        tar_resp.content = _make_tar_bytes()
        platform.http.get.side_effect = [status_resp, tar_resp]

        result = await resource.download_artifacts(path=tmp_path)

        assert result == tmp_path


# ---------------------------------------------------------------------------
# Identity: requests made through the SDK carry the client's headers and token
# ---------------------------------------------------------------------------


def _identity_response() -> MagicMock:
    response = MagicMock(spec=httpx.Response)
    response.json.return_value = {"name": "job-1", "id": "job-id-1"}
    return response


class _HeaderedHelix(NemoClient):
    def __init__(self) -> None:
        self.http = MagicMock(spec=httpx.Client)
        super().__init__(
            base_url="https://platform.example.invalid",
            http_client=self.http,
            url_resolver=lambda url: url.replace("platform.example.invalid", "routed.example.invalid"),
            auth=StaticToken("job-token"),
            default_headers={"X-Test-Header": "kept"},
        )


class _AsyncHeaderedHelix(AsyncNemoClient):
    def __init__(self) -> None:
        self.http = AsyncMock(spec=httpx.AsyncClient)
        super().__init__(
            base_url="https://platform.example.invalid",
            http_client=self.http,
            url_resolver=lambda url: url.replace("platform.example.invalid", "routed.example.invalid"),
            auth=AsyncFromSyncTokenProvider(StaticToken("job-token")),
            default_headers={"X-Test-Header": "kept"},
        )


class TestSdkRequestIdentity:
    def test_target_create_sends_default_and_auth_headers(self) -> None:
        platform = _HeaderedHelix()
        platform.http.post.return_value = _identity_response()
        platform.http.post.return_value.json.return_value = _target_payload()

        GarakPluginResource(platform).targets.create(workspace="default", name="t", type="test", model="test.Blank")

        assert httpx.URL(platform.http.post.call_args.args[0]).host == "routed.example.invalid"
        headers = platform.http.post.call_args.kwargs["headers"]
        assert headers["X-Test-Header"] == "kept"
        assert headers["Authorization"] == "Bearer job-token"

    def test_submit_and_list_jobs_send_identity(self) -> None:
        platform = _HeaderedHelix()
        platform.http.post.return_value = _identity_response()
        platform.http.get.return_value = _identity_response()
        resource = GarakPluginResource(platform)

        resource.submit(config="cfg", target="tgt")
        resource.list_jobs()

        for call in (platform.http.post.call_args, platform.http.get.call_args):
            assert call.kwargs["headers"]["Authorization"] == "Bearer job-token"
            assert call.kwargs["headers"]["X-Test-Header"] == "kept"

    def test_credentialless_client_sends_no_headers_kwarg(self) -> None:
        platform = _SyncHelix()
        platform.http.get.return_value = _identity_response()

        GarakPluginResource(platform).list_jobs()

        assert "headers" not in platform.http.get.call_args.kwargs

    @pytest.mark.asyncio
    async def test_async_target_create_sends_default_and_auth_headers(self) -> None:
        platform = _AsyncHeaderedHelix()
        platform.http.post.return_value = _identity_response()
        platform.http.post.return_value.json.return_value = _target_payload()

        await AsyncGarakPluginResource(platform).targets.create(
            workspace="default", name="t", type="test", model="test.Blank"
        )

        assert httpx.URL(platform.http.post.call_args.args[0]).host == "routed.example.invalid"
        headers = platform.http.post.call_args.kwargs["headers"]
        assert headers["X-Test-Header"] == "kept"
        assert headers["Authorization"] == "Bearer job-token"
