# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared test doubles for the agent-hardener plugin unit tests.

The records/manifest/sdk modules talk to the entity store through the typed
:class:`EntitiesClient` via :func:`client_from_platform`. Unit tests fake the entity store as a
``SimpleNamespace(entities=...)`` shape, so that boundary is patched to route the typed-client
calls back onto that fake.
This keeps the per-test ``entities`` fakes (and the capturing run-service doubles) unchanged.

The typed client method calls are translated to the fake's shape here, once:
create_entity/get_entity_by_name/update_entity_by_name/list_entities -> entities.create/
get_entity_by_name/update_entity_by_name/list, with the request ``body``/``query_params``
flattened back to the ``data``/``sort``/``page_size`` kwargs the fakes expect.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any

import pytest
from _doubles import SecretsStore
from nemo_agent_hardener_plugin import sdk as sdk_module
from nemo_agent_hardener_plugin.cli import _shared as shared_module
from nemo_agent_hardener_plugin.entities import AGENT_HARDENER_MANIFEST_TYPE, AGENT_HARDENER_RUN_TYPE
from nemo_agent_hardener_plugin.jobs import _common as common_module
from nemo_agent_hardener_plugin.jobs import manifest as manifest_module
from nemo_agent_hardener_plugin.jobs import records as records_module
from nemo_agent_hardener_plugin.jobs import victim_context as victim_context_module
from nemo_helix_plugin.agent_hardener.client import AgentHardenerClient
from nemo_helix_plugin.agent_hardener.types import AgentHardenerManifest, AgentHardenerRun
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.jobs import executor as executor_module
from nemo_helix_plugin.jobs.execution_profiles import SubprocessJobExecutionProfile

_REAL_AGENT_HARDENER_RESOURCE = sdk_module.AgentHardenerPluginResource


def _data(body: Any) -> Any:
    """Flatten the request body (EntityCreateInput/EntityUpdate) to its data dict."""
    return body.data


def _ok(value: Any) -> Any:
    """Typed-client responses expose ``.data()``; wrap the fake so call sites can call it."""
    return SimpleNamespace(data=lambda: value)


def _page(value: Any) -> Any:
    """Typed paginated responses expose ``.page().items``; surface the fake's iteration through it."""
    return SimpleNamespace(page=lambda: SimpleNamespace(items=iter(value)))


def _fake_entities_client(platform: Any, _client_cls: Any) -> Any:
    """Build a typed-client-shaped stub that delegates to the fake ``platform.entities`` namespace."""
    entities = platform.entities
    return SimpleNamespace(
        with_retry=lambda retry: _fake_entities_client(platform, _client_cls),
        create_entity=lambda *, entity_type, workspace, body: _ok(
            entities.create(entity_type, workspace=workspace, data=_data(body))
        ),
        get_entity_by_name=lambda *, name, entity_type, workspace: _ok(
            entities.get_entity_by_name(name=name, entity_type=entity_type, workspace=workspace)
        ),
        update_entity_by_name=lambda *, name, entity_type, workspace, body: _ok(
            entities.update_entity_by_name(name=name, entity_type=entity_type, workspace=workspace, data=_data(body))
        ),
        update_entity_by_id=lambda *, entity_id, workspace, entity_type, body: _ok(
            entities.update_entity_by_id(entity_id=entity_id, workspace=workspace, entity_type=entity_type, body=body)
        ),
        list_entities=lambda *, entity_type, workspace, query_params=None: _page(
            entities.list(
                entity_type,
                sort=query_params.get("sort") if query_params else None,
                workspace=workspace,
                page_size=query_params.get("page_size") if query_params else None,
            )
        ),
    )


class _FakeAgentHardenerClient:
    """The Hardener service routes a Job calls, answered from the fake ``platform.entities`` namespace.

    A Job writes its run record and manifest through the service (it cannot call the Entity Store), so the
    translation is the service's: run create/replace and manifest patch onto the fake's entity calls.
    """

    def __init__(self, platform: Any) -> None:
        self._entities = platform.entities

    @classmethod
    def from_client(cls, platform: Any) -> Any:
        if isinstance(platform, NemoClient):
            return AgentHardenerClient.from_client(platform)
        return cls(platform)

    def create_run(self, *, workspace: str, body: Any) -> Any:
        created = self._entities.create(AGENT_HARDENER_RUN_TYPE, workspace=workspace, data=body.model_dump())
        return _ok(SimpleNamespace(name=getattr(created, "name", None)))

    def get_run(self, *, workspace: str, name: str) -> Any:
        record = self._entities.get_entity_by_name(name=name, entity_type=AGENT_HARDENER_RUN_TYPE, workspace=workspace)
        data = {"name": name, "workspace": workspace, **(getattr(record, "data", None) or {})}
        return _ok(AgentHardenerRun.model_validate(data))

    def update_run(self, *, workspace: str, name: str, body: Any) -> Any:
        self._entities.update_entity_by_name(
            name=name, entity_type=AGENT_HARDENER_RUN_TYPE, workspace=workspace, data=body.model_dump()
        )
        return _ok(None)

    def update_manifest(self, *, workspace: str, name: str, body: Any) -> Any:
        record = self._entities.get_entity_by_name(
            name=name, entity_type=AGENT_HARDENER_MANIFEST_TYPE, workspace=workspace
        )
        data = dict(getattr(record, "data", None) or {})
        data.update(body.model_dump(exclude_none=True, exclude={"expected_project_fileset"}))
        self._entities.update_entity_by_name(
            name=name, entity_type=AGENT_HARDENER_MANIFEST_TYPE, workspace=workspace, data=data
        )
        return _ok(None)


def _fake_agent_hardener_resource(platform: Any) -> Any:
    """Use a test SDK's mounted ``agent_hardener`` double when it has one."""
    resource = getattr(platform, "agent_hardener", None)
    if resource is not None:
        return resource
    return _REAL_AGENT_HARDENER_RESOURCE(platform)


_REAL_READ_SAVED_MANIFEST = manifest_module._read_saved_manifest


def _fake_read_saved_manifest(platform: Any, manifest_id: str, workspace: str) -> AgentHardenerManifest:
    if isinstance(platform, NemoClient):
        return _REAL_READ_SAVED_MANIFEST(platform, manifest_id, workspace)
    record = platform.entities.get_entity_by_name(
        name=manifest_id, entity_type=AGENT_HARDENER_MANIFEST_TYPE, workspace=workspace
    )
    data = dict(getattr(record, "data", None) or {})
    data.setdefault("name", manifest_id)
    data.setdefault("workspace", workspace)
    for field in ("id", "db_version"):
        if (value := getattr(record, field, None)) is not None:
            data[field] = value
    return AgentHardenerManifest.model_validate(data)


@pytest.fixture(autouse=True)
def _fake_entities_client_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route typed-client entity calls onto the fake ``entities`` namespace in every consuming module."""
    monkeypatch.setattr(manifest_module, "client_from_platform", _fake_entities_client)
    monkeypatch.setattr(records_module, "AgentHardenerClient", _FakeAgentHardenerClient)
    for mod in (records_module, manifest_module, victim_context_module):
        monkeypatch.setattr(mod, "_read_saved_manifest", _fake_read_saved_manifest)
    monkeypatch.setattr(sdk_module, "client_from_platform", _fake_entities_client)
    monkeypatch.setattr(shared_module, "AgentHardenerPluginResource", _fake_agent_hardener_resource)


@pytest.fixture
def execution_profiles() -> list[Any]:
    """The profiles the fake Jobs service registers; a local platform's subprocess default unless overridden."""
    return [SubprocessJobExecutionProfile(profile="default")]


@pytest.fixture(autouse=True)
def _fake_jobs_profiles(monkeypatch: pytest.MonkeyPatch, execution_profiles: list[Any]) -> None:
    """Answer the executor resolver's profile lookup from :func:`execution_profiles`."""

    async def _get_execution_profiles() -> Any:
        return SimpleNamespace(data=lambda: list(execution_profiles))

    jobs_client = SimpleNamespace(get_execution_profiles=_get_execution_profiles)
    monkeypatch.setattr(executor_module, "client_from_platform", lambda *_a: jobs_client)


@pytest.fixture
def no_provisioned_inference_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """For jobs run against SDK doubles that are not real clients: no provisioned model key is looked up."""
    monkeypatch.setattr(common_module, "resolve_model_key", lambda *_a, **_k: None)


@pytest.fixture
async def empty_secrets_client() -> AsyncGenerator[AsyncNemoClient]:
    async with SecretsStore(set()).client() as client:
        yield client
