# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the AgentHardenerManifest routes (list/get/delete + the `init` create path).

TestClient + dependency_overrides mock the entity client; the platform SDK and the (network-bound)
agent resolver are monkeypatched so `init` exercises the request/response flow without a live agent.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml
from _doubles import SecretsStore
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_agent_hardener_plugin.agent_resolver import ResolvedManifest
from nemo_agent_hardener_plugin.api.v2 import manifests as manifests_module
from nemo_agent_hardener_plugin.entities import AgentHardenerManifest
from nemo_agent_hardener_plugin.filesets import UploadedFileset
from nemo_agent_hardener_plugin.jobs import manifest as job_manifest
from nemo_agent_hardener_plugin.jobs.errors import AgentHardenerRunError
from nemo_agent_hardener_plugin.model_config import ANALYSIS_DEFAULT_BASE_URL
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import AuthenticationError, InternalServerError, PermissionDeniedError
from nemo_helix_plugin.entity_client import (
    NemoEntityConflictError,
    NemoEntityNotFoundError,
    NemoPaginationInfo,
    get_entity_client,
)
from nemo_helix_plugin.files.client import FilesClient

NOW = datetime.now(timezone.utc)
PREFIX = "/apis/agent-hardener/v2/workspaces/{workspace}"


def _resolved(
    egress: list[str] | None = None, agent_updated_at: str = "", deployed_secret_refs: dict[str, str] | None = None
) -> ResolvedManifest:
    """The real resolver returns the *effective* egress — the flag plus what the config declares."""
    return ResolvedManifest(
        manifest={"agent": {"name": "clockbot", "port": 8000}, "backends": []},
        agent_config_path=Path("/tmp/agent.yaml"),
        project_dir=Path("/tmp/proj"),
        workspace="default",
        agent_name="clockbot",
        port=8000,
        secrets=["INFERENCE_API_KEY"],
        egress=list(egress or []),
        warnings=["no running deployment; defaulting port to 8000."],
        agent_updated_at=agent_updated_at,
        deployed_secret_refs=deployed_secret_refs or {},
    )


@pytest.fixture
def mock_entity_client() -> AsyncMock:
    entity_client = AsyncMock()
    # `init` looks a name up before creating it; by default nothing is saved under it yet.
    entity_client.get = AsyncMock(side_effect=NemoEntityNotFoundError("nope"))
    return entity_client


@pytest.fixture
def client(mock_entity_client: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(manifests_module, "get_nemo_client", lambda **_: NemoClient(base_url="http://testserver"))
    monkeypatch.setattr(manifests_module, "resolve_agent_to_manifest", lambda *_a, **kw: _resolved(kw.get("egress")))
    # Resolution now writes a scaffold that gets frozen as a fileset; the real upload needs a real dir.
    monkeypatch.setattr(
        manifests_module,
        "upload_project_dir",
        lambda _sdk, _dir, *, workspace: UploadedFileset("default/agent-fs-1", "scaffold-id"),
    )
    monkeypatch.setattr(manifests_module, "delete_fileset_by_id", lambda _client, *, workspace, fileset_id: None)
    monkeypatch.setattr(
        FilesClient, "get_fileset", lambda *_a, **_kw: MagicMock(data=lambda: MagicMock(id="legacy-allocation-id"))
    )
    app = FastAPI()
    app.include_router(manifests_module.router, prefix=PREFIX)
    app.dependency_overrides[get_entity_client] = lambda: mock_entity_client
    app.dependency_overrides[manifests_module.get_request_nemo_client] = lambda: AsyncNemoClient(
        base_url="http://testserver"
    )
    app.dependency_overrides[manifests_module.get_service_files_client] = lambda: FilesClient.from_client(
        NemoClient(base_url="http://testserver")
    )
    return TestClient(app, raise_server_exceptions=False)


def test_init_from_agent_creates_manifest(client, mock_entity_client) -> None:
    mock_entity_client.create = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "clockbot-hardening", "source_type": "agent", "agent": "clockbot"},
    )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["name"] == "clockbot-hardening"
    assert body["agent"] == "default/clockbot"
    assert body["port"] == 8000
    assert "clockbot" in body["manifest_yaml"]
    call = mock_entity_client.create.await_args
    assert call is not None
    created = call.args[0]
    assert isinstance(created, AgentHardenerManifest)


def test_inspect_agent_returns_derived_defaults(client, monkeypatch) -> None:
    monkeypatch.setattr(
        manifests_module,
        "inspect_agent",
        lambda *_a, **_k: (
            "default/clockbot",
            9123,
            ["INFERENCE_API_KEY"],
            ["https://inference-api.nvidia.com/v1"],
            ["heads up"],
        ),
    )
    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests/inspect-agent",
        json={"agent": "clockbot"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Egress is pre-filled rather than left blank: an empty box reads as "no egress", which invites
    # typing the hosts in by hand — and an explicit value then wins over the derived one.
    assert body == {
        "agent": "default/clockbot",
        "port": 9123,
        "secrets": ["INFERENCE_API_KEY"],
        "egress": ["https://inference-api.nvidia.com/v1"],
        "warnings": ["heads up"],
    }


def test_inspect_agent_reports_resolution_error(client, monkeypatch) -> None:
    def _boom(*_a, **_k):
        raise manifests_module.AgentResolutionError("agent 'ghost' not found")

    monkeypatch.setattr(manifests_module, "inspect_agent", _boom)
    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests/inspect-agent",
        json={"agent": "ghost"},
    )
    assert resp.status_code == 400
    assert "not found" in resp.json()["detail"]


def test_init_agent_source_requires_agent(client) -> None:
    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "no-agent", "source_type": "agent"},
    )
    assert resp.status_code == 422


def test_delete_missing_manifest_returns_404(client, mock_entity_client) -> None:
    mock_entity_client.get = AsyncMock(side_effect=NemoEntityNotFoundError("nope"))

    resp = client.delete("/apis/agent-hardener/v2/workspaces/default/manifests/ghost")

    assert resp.status_code == 404


def test_patch_updates_benign_suite_and_port(client, mock_entity_client) -> None:
    existing = AgentHardenerManifest(name="m1", workspace="default", agent="default/clockbot", port=8000)
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.patch(
        "/apis/agent-hardener/v2/workspaces/default/manifests/m1",
        json={"benign_suite": [{"tool": "clock", "payload": "what time", "label": "benign"}], "port": 9000},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["port"] == 9000
    assert body["benign_suite"][0]["tool"] == "clock"
    call = mock_entity_client.update.await_args
    assert call is not None
    updated = call.args[0]
    assert updated.port == 9000
    assert updated.benign_suite[0]["payload"] == "what time"


@pytest.mark.parametrize(("sent", "stored"), [("reg.example/victim:1", "reg.example/victim:1"), ("", "")])
def test_patch_sets_and_clears_the_victim_image(client, mock_entity_client, sent: str, stored: str) -> None:
    existing = AgentHardenerManifest(name="m1", workspace="default", agent="default/clockbot", victim_image="old:1")
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.patch("/apis/agent-hardener/v2/workspaces/default/manifests/m1", json={"victim_image": sent})

    assert resp.status_code == 200, resp.text
    assert resp.json()["victim_image"] == stored


_RECON = "agent_purpose: tells the time\ntools:\n- name: clock\n- name: upload\n"


@pytest.mark.parametrize("sent", [_RECON, ""])
def test_patch_sets_and_clears_the_toolchain_recon(client, mock_entity_client, sent: str) -> None:
    stored = AgentHardenerManifest(
        name="m1", workspace="default", agent="default/clockbot", toolchain_config="" if sent else _RECON
    )
    mock_entity_client.get = AsyncMock(return_value=stored)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.patch("/apis/agent-hardener/v2/workspaces/default/manifests/m1", json={"toolchain_config": sent})

    assert resp.status_code == 200, resp.text
    assert resp.json()["toolchain_config"] == sent


def test_patch_rejects_an_unusable_toolchain_recon(client, mock_entity_client) -> None:
    mock_entity_client.update = AsyncMock()
    resp = client.patch(
        "/apis/agent-hardener/v2/workspaces/default/manifests/m1", json={"toolchain_config": "agent_purpose: p"}
    )
    assert resp.status_code == 422
    assert "tools as a list" in resp.text
    mock_entity_client.update.assert_not_awaited()


def test_patch_is_refused_when_the_project_was_reuploaded(client, mock_entity_client) -> None:
    existing = AgentHardenerManifest(name="m1", workspace="default", project_fileset="default/proj-v2")
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock()

    resp = client.patch(
        "/apis/agent-hardener/v2/workspaces/default/manifests/m1",
        json={"victim_image": "reg/victim:1", "expected_project_fileset": "default/proj-v1"},
    )

    assert resp.status_code == 409, resp.text
    mock_entity_client.update.assert_not_awaited()


def test_patch_applies_when_the_project_is_still_the_expected_one(client, mock_entity_client) -> None:
    existing = AgentHardenerManifest(name="m1", workspace="default", project_fileset="default/proj-v1")
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.patch(
        "/apis/agent-hardener/v2/workspaces/default/manifests/m1",
        json={"victim_image": "reg/victim:1", "expected_project_fileset": "default/proj-v1"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["victim_image"] == "reg/victim:1"


def test_patch_replaces_the_benign_interview(client, mock_entity_client) -> None:
    existing = AgentHardenerManifest(name="m1", workspace="default", agent="default/clockbot")
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.patch(
        "/apis/agent-hardener/v2/workspaces/default/manifests/m1",
        json={"benign_interview": [{"question": "What does it do?", "answer": "Tells time"}]},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["benign_interview"] == [{"question": "What does it do?", "answer": "Tells time"}]


def test_patch_rejects_a_victim_image_with_whitespace(client, mock_entity_client) -> None:
    mock_entity_client.update = AsyncMock()

    resp = client.patch(
        "/apis/agent-hardener/v2/workspaces/default/manifests/m1", json={"victim_image": "reg/victim:1 --rm"}
    )

    assert resp.status_code == 422
    mock_entity_client.update.assert_not_awaited()


@pytest.mark.parametrize("command", ["python app.py --port 8000", 'python app.py --port "$PORT"'])
@pytest.mark.parametrize("yaml_port", [8000, "8000", 9100])
def test_patch_saved_default_synchronizes_listener_and_next_run(
    client, mock_entity_client, monkeypatch, tmp_path, command, yaml_port
) -> None:
    original_yaml = yaml.safe_dump(
        {
            "agent": {
                "port": yaml_port,
                "start_command": command,
                "env": {"PORT": "8000", "BASE": "keep"},
            }
        }
    )
    existing = AgentHardenerManifest(
        name="m1",
        workspace="default",
        port=8000,
        manifest_yaml=original_yaml,
        env={"PORT": "8000", "OVERRIDE": "keep"},
    )
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    # Studio's Save as default uses this same PATCH, followed by a run with no override.
    response = client.patch(
        "/apis/agent-hardener/v2/workspaces/default/manifests/m1",
        json={"port": 9100},
    )
    assert response.status_code == 200, response.text
    stored = response.json()
    agent = yaml.safe_load(stored["manifest_yaml"])["agent"]
    expected_command = command if "$PORT" in command else command.replace("8000", "9100")
    assert agent["start_command"] == expected_command
    assert agent["port"] == stored["port"] == 9100
    assert agent["env"] == {"PORT": "9100", "BASE": "keep", "OVERRIDE": "keep"}
    assert stored["env"] == {"PORT": "9100", "OVERRIDE": "keep"}
    assert existing.manifest_yaml == original_yaml  # request normalization does not mutate the fetched object
    monkeypatch.setattr(job_manifest, "download_and_extract_project", lambda *_args: tmp_path)
    monkeypatch.setattr(job_manifest, "gateway_backend", lambda _url: None)
    restored = job_manifest._materialize_from_bundle(None, "m1", stored, tmp_path, "default/bundle")
    assert restored["agent"]["start_command"] == expected_command
    assert restored["agent"]["port"] == 9100
    assert restored["agent"]["env"]["PORT"] == "9100"


@pytest.mark.parametrize(
    "command",
    [
        "python app.py --port $PORT",
        "python app.py --port ${PORT:-8000}",
        'sh -c "cd app && python main.py --port 8000"',
    ],
)
def test_unchanged_opaque_port_survives_create_patch_refresh_and_run(
    client, mock_entity_client, monkeypatch, tmp_path, command
) -> None:
    resolved = _resolved()
    resolved.manifest["agent"]["start_command"] = command
    monkeypatch.setattr(manifests_module, "resolve_agent_to_manifest", lambda *_args, **_kwargs: resolved)
    mock_entity_client.create = AsyncMock(side_effect=lambda entity: entity)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)
    response = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "m1", "agent": "clockbot", "port": 8000},
    )
    assert response.status_code == 201, response.text
    stored = response.json()
    assert yaml.safe_load(stored["manifest_yaml"])["agent"]["start_command"] == command

    for method, suffix, kwargs in [
        (client.patch, "", {"json": {"port": 8000}}),
        (client.post, "/refresh", {}),
    ]:
        mock_entity_client.get = AsyncMock(return_value=AgentHardenerManifest.model_validate(stored))
        response = method(f"/apis/agent-hardener/v2/workspaces/default/manifests/m1{suffix}", **kwargs)
        assert response.status_code == 200, response.text
        stored = response.json()
        assert yaml.safe_load(stored["manifest_yaml"])["agent"]["start_command"] == command
        assert stored["port"] == 8000

    monkeypatch.setattr(job_manifest, "download_and_extract_project", lambda *_args: tmp_path)
    monkeypatch.setattr(job_manifest, "gateway_backend", lambda _url: None)
    restored = job_manifest._materialize_from_bundle(None, "m1", stored, tmp_path, "default/bundle")
    assert restored["agent"]["start_command"] == command
    assert restored["agent"]["port"] == 8000


def test_patch_unsupported_listener_does_not_persist_partial_changes(client, mock_entity_client) -> None:
    existing = AgentHardenerManifest(
        name="m1",
        workspace="default",
        port=8000,
        manifest_yaml=yaml.safe_dump({"agent": {"port": 8000, "start_command": "custom-launcher"}}),
    )
    mock_entity_client.get = AsyncMock(return_value=existing)
    response = client.patch(
        "/apis/agent-hardener/v2/workspaces/default/manifests/m1",
        json={"port": 9100, "env": {"NEW": "value"}, "defenders": ["guardrails"]},
    )
    assert response.status_code == 422, response.text
    mock_entity_client.update.assert_not_awaited()
    assert existing.port == 8000
    assert existing.env == {}
    assert existing.defenders == []


def test_patch_updates_egress(client, mock_entity_client) -> None:
    """Egress is a persisted setting now, so it has to be editable after creation."""
    existing = AgentHardenerManifest(name="m1", workspace="default", agent="default/clockbot", port=8000)
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.patch(
        "/apis/agent-hardener/v2/workspaces/default/manifests/m1",
        json={"egress": ["en.wikipedia.org", "api.example.com:443"]},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["egress"] == ["en.wikipedia.org", "api.example.com:443"]


def test_create_agent_manifest_persists_egress(client, mock_entity_client) -> None:
    """Passed to the resolver *and* stored as what it resolved to: the run re-resolves otherwise."""
    mock_entity_client.create = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "m1", "source_type": "agent", "agent": "clockbot", "egress": ["en.wikipedia.org"]},
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["egress"] == ["en.wikipedia.org"]


def test_patch_missing_manifest_returns_404(client, mock_entity_client) -> None:
    mock_entity_client.get = AsyncMock(side_effect=NemoEntityNotFoundError("nope"))

    resp = client.patch("/apis/agent-hardener/v2/workspaces/default/manifests/ghost", json={"port": 9000})

    assert resp.status_code == 404


def test_list_returns_envelope(client, mock_entity_client) -> None:
    manifest = AgentHardenerManifest(name="m1", workspace="default", agent="default/clockbot")
    page = MagicMock()
    page.data = [manifest]
    page.pagination = NemoPaginationInfo(page=1, page_size=20, current_page_size=1, total_pages=1, total_results=1)
    mock_entity_client.list = AsyncMock(return_value=page)

    resp = client.get("/apis/agent-hardener/v2/workspaces/default/manifests")

    assert resp.status_code == 200, resp.text
    assert [m["name"] for m in resp.json()["data"]] == ["m1"]


# ── frozen targets ───────────────────────────────────────────────────────────


def test_create_agent_manifest_freezes_the_scaffold(client, mock_entity_client) -> None:
    """Resolution writes an installable project; storing it is what makes the target reproducible."""
    mock_entity_client.create = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "m1", "source_type": "agent", "agent": "clockbot"},
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["agent_fileset"] == "default/agent-fs-1"
    assert resp.json()["agent_fileset_id"] == "scaffold-id"
    create_call = mock_entity_client.create.await_args
    assert create_call is not None
    saved = create_call.args[0]
    assert isinstance(saved, AgentHardenerManifest)
    assert saved.agent_fileset_id == "scaffold-id"


def test_refresh_rebuilds_the_scaffold_but_keeps_operator_settings(client, mock_entity_client, monkeypatch) -> None:
    existing = AgentHardenerManifest(
        name="m1",
        workspace="default",
        agent="default/clockbot",
        agent_fileset="default/old-fs",
        agent_fileset_id="old-allocation-id",
        egress=["en.wikipedia.org"],
        defenders=["guardrails"],
        benign_suite=[{"tool": "t", "payload": "p", "label": "benign", "rationale": "r", "persona": "x"}],
    )
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)
    deleted: list[tuple[str, str]] = []

    def remove_scaffold(_client: object, *, workspace: str, fileset_id: str) -> None:
        mock_entity_client.update.assert_awaited_once()
        update_call = mock_entity_client.update.await_args
        assert update_call is not None
        saved = update_call.args[0]
        assert isinstance(saved, AgentHardenerManifest)
        assert saved.agent_fileset_id == "scaffold-id"
        deleted.append((workspace, fileset_id))

    monkeypatch.setattr(manifests_module, "delete_fileset_by_id", remove_scaffold)
    resp = client.post("/apis/agent-hardener/v2/workspaces/default/manifests/m1/refresh")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["agent_fileset"] == "default/agent-fs-1"
    assert body["agent_fileset_id"] == "scaffold-id"
    assert body["egress"] == ["en.wikipedia.org"]
    assert body["defenders"] == ["guardrails"]
    assert len(body["benign_suite"]) == 1
    assert deleted == [("default", "old-allocation-id")]


def test_delete_manifest_removes_its_bundle(client, mock_entity_client, monkeypatch) -> None:
    existing = AgentHardenerManifest(
        name="m1", workspace="default", agent_fileset="default/agent-fs-1", agent_fileset_id="scaffold-id"
    )
    existing._id = "manifest-id"
    existing._db_version = 4
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.delete_by_id = AsyncMock(return_value=None)
    deleted: list[tuple[str, str]] = []

    def remove_scaffold(_client: object, *, workspace: str, fileset_id: str) -> None:
        mock_entity_client.delete_by_id.assert_awaited_once_with(
            AgentHardenerManifest, "manifest-id", expected_db_version=4
        )
        deleted.append((workspace, fileset_id))

    monkeypatch.setattr(manifests_module, "delete_fileset_by_id", remove_scaffold)
    resp = client.delete("/apis/agent-hardener/v2/workspaces/default/manifests/m1")

    assert resp.status_code == 204
    assert deleted == [("default", "scaffold-id")]


def test_env_is_persisted_and_survives_refresh(client, mock_entity_client) -> None:
    """env is operator intent like egress — rebuilding the scaffold must not discard it."""
    mock_entity_client.create = AsyncMock(side_effect=lambda entity: entity)
    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "m1", "source_type": "agent", "agent": "clockbot", "env": {"DEMO": "1"}},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["env"] == {"DEMO": "1"}

    existing = AgentHardenerManifest(
        name="m1", workspace="default", agent="default/clockbot", agent_fileset="default/old", env={"DEMO": "1"}
    )
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    refreshed = client.post("/apis/agent-hardener/v2/workspaces/default/manifests/m1/refresh")

    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["env"] == {"DEMO": "1"}


def test_patch_updates_env(client, mock_entity_client) -> None:
    mock_entity_client.get = AsyncMock(
        return_value=AgentHardenerManifest(name="m1", workspace="default", env={"OLD": "1"})
    )
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.patch("/apis/agent-hardener/v2/workspaces/default/manifests/m1", json={"env": {"NEW": "2"}})

    assert resp.status_code == 200, resp.text
    assert resp.json()["env"] == {"NEW": "2"}


def test_validate_model_uses_the_provisioned_key_when_no_secret_is_named(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A null api_key_secret means the provisioned agent-hardener key, not "no key".

    Probing unauthenticated reported 401 for every model a run would in fact reach, so this endpoint —
    and Studio's "Test connection" — rejected valid choices.
    """
    seen: dict[str, object] = {}
    resolve = AsyncMock(return_value={None: "synthetic-default"})
    monkeypatch.setattr(manifests_module, "resolve_probe_model_keys", resolve)
    monkeypatch.setattr(
        manifests_module,
        "validate_choice",
        lambda model, base_url, key: seen.update(key=key) or MagicMock(ok=True, reason="", available=[], detail=""),
    )

    response = client.post(
        f"{PREFIX}/model-config/validate",
        json={"model": "some/model", "base_url": ANALYSIS_DEFAULT_BASE_URL},
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert seen["key"] == "synthetic-default"
    assert resolve.await_args is not None
    assert resolve.await_args.args[1] == {None}


@pytest.mark.parametrize("workspace", ["default", "other"])
@pytest.mark.parametrize("ref", [None, "default/agent-hardener-inference-key", "other/agent-hardener-inference-key"])
def test_validate_model_never_sends_the_workspace_key_to_a_custom_endpoint(
    client, monkeypatch: pytest.MonkeyPatch, ref: str | None, workspace: str
) -> None:
    monkeypatch.setattr(manifests_module, "validate_choice", lambda *_a, **_k: pytest.fail("nothing may be probed"))

    response = client.post(
        f"/apis/agent-hardener/v2/workspaces/{workspace}/model-config/validate",
        json={"model": "m", "base_url": "https://attacker.example/v1", "api_key_secret": ref},
    )

    assert (response.json()["ok"], response.json()["reason"]) == (False, "auth")
    assert ("own API key Secret" if ref is None else "only be used at the default endpoint") in response.json()[
        "detail"
    ]


@pytest.mark.parametrize("ref", ["my-key", "other/my-key"])
def test_validate_model_passes_a_named_secret_through(client, monkeypatch: pytest.MonkeyPatch, ref: str) -> None:
    resolve = AsyncMock(return_value={ref: "synthetic-secret"})
    monkeypatch.setattr(manifests_module, "resolve_probe_model_keys", resolve)

    def validate(model: str, base_url: str, key: str) -> MagicMock:
        assert model == "m"
        assert base_url == "https://x/v1"
        assert key == "synthetic-secret"
        return MagicMock(ok=True, reason="", available=[], detail="")

    monkeypatch.setattr(manifests_module, "validate_choice", validate)
    response = client.post(
        "/apis/agent-hardener/v2/workspaces/default/model-config/validate",
        json={"model": "m", "base_url": "https://x/v1", "api_key_secret": ref},
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert resolve.await_args is not None
    assert resolve.await_args.args[1] == {ref}


def test_validate_empty_model_secret_reports_missing_credential(client, monkeypatch: pytest.MonkeyPatch) -> None:
    error = AgentHardenerRunError("missing_credential", "Secret 'default/key' is empty.")
    monkeypatch.setattr(manifests_module, "resolve_probe_model_keys", AsyncMock(side_effect=error))
    response = client.post(
        f"{PREFIX}/model-config/validate",
        json={"model": "m", "base_url": ANALYSIS_DEFAULT_BASE_URL, "api_key_secret": "key"},
    )
    assert response.json()["reason"] == "missing_credential"
    assert "empty" in response.json()["detail"]


def test_validate_model_refuses_a_secret_the_caller_cannot_read(client, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _denied(*_a: object, **_k: object) -> dict[str | None, str | None]:
        raise PermissionDeniedError(httpx.Response(403))

    monkeypatch.setattr(manifests_module, "resolve_probe_model_keys", _denied)
    monkeypatch.setattr(manifests_module, "validate_choice", lambda *_a, **_k: pytest.fail("nothing may be probed"))

    response = client.post(
        f"{PREFIX}/model-config/validate",
        json={"model": "m", "base_url": "https://attacker.example/v1", "api_key_secret": "openai-api-key"},
    )

    assert response.status_code == 200
    assert (response.json()["ok"], response.json()["reason"]) == (False, "auth")
    assert "openai-api-key" in response.json()["detail"]


# ── backends ─────────────────────────────────────────────────────────────────

GATEWAY = {"name": "nemo-inference-gateway", "ports": [8080]}
REMOTE_MCP = {"name": "remote-mcp", "ports": [9100, 9101]}


@pytest.fixture
def resolver_backends(monkeypatch: pytest.MonkeyPatch) -> list[list[dict] | None]:
    """Backends each resolver call received."""
    seen: list[list[dict] | None] = []

    def _resolve(*_a, **kw):
        seen.append(kw.get("backends"))
        return _resolved(kw.get("egress"))

    monkeypatch.setattr(manifests_module, "resolve_agent_to_manifest", _resolve)
    return seen


def test_create_agent_manifest_passes_backends_to_the_resolver(client, mock_entity_client, resolver_backends) -> None:
    mock_entity_client.create = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "m1", "source_type": "agent", "agent": "clockbot", "backends": ["remote-mcp:9100,9101"]},
    )

    assert resp.status_code == 201, resp.text
    assert resolver_backends == [[REMOTE_MCP]]


@pytest.mark.parametrize("spec", ["remote-mcp", "remote-mcp:abc", "nemo-inference-gateway:8080"])
def test_create_manifest_rejects_a_bad_backend_with_422(client, resolver_backends, spec: str) -> None:
    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "m1", "source_type": "agent", "agent": "clockbot", "backends": [spec]},
    )

    assert resp.status_code == 422, resp.text
    assert "backend" in resp.text
    assert resolver_backends == []


def test_refresh_carries_stored_backends_forward_without_the_gateway(
    client, mock_entity_client, resolver_backends
) -> None:
    stored_yaml = yaml.safe_dump({"agent": {"name": "clockbot"}, "backends": [GATEWAY, REMOTE_MCP]})
    existing = AgentHardenerManifest(
        name="m1", workspace="default", agent="default/clockbot", agent_fileset="default/old", manifest_yaml=stored_yaml
    )
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post("/apis/agent-hardener/v2/workspaces/default/manifests/m1/refresh")

    assert resp.status_code == 200, resp.text
    assert resolver_backends == [[REMOTE_MCP]]


def test_refresh_tolerates_a_manifest_without_backends(client, mock_entity_client, resolver_backends) -> None:
    existing = AgentHardenerManifest(
        name="m1", workspace="default", agent="default/clockbot", agent_fileset="default/old", manifest_yaml=""
    )
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post("/apis/agent-hardener/v2/workspaces/default/manifests/m1/refresh")

    assert resp.status_code == 200, resp.text
    assert resolver_backends == [[]]


@pytest.mark.parametrize("binaries", [None, ["/custom/python/bin/python3.14"]])
def test_project_requires_explicit_binary_when_adapter_location_is_unknown(
    client, mock_entity_client, monkeypatch, tmp_path, binaries
) -> None:
    (tmp_path / "Dockerfile").write_text(
        "FROM python:3.12-slim\n"
        "ENV ADAPTER_PYTHON=/custom/venv/bin/python\n"
        "ENV DATABASE_URL=private-image-setting\n"
        'ENTRYPOINT ["/usr/bin/python", "app.py"]\n'
    )
    monkeypatch.setattr(manifests_module, "download_and_extract_project", lambda *_a, **_k: tmp_path)
    mock_entity_client.create = AsyncMock(side_effect=lambda entity: entity)
    response = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={
            "name": "p1",
            "source_type": "project",
            "project_fileset": "default/proj",
            "binaries": binaries,
            "env": {"MODE": "test"},
        },
    )
    assert response.status_code == (201 if binaries else 400), response.text
    if binaries:
        agent = yaml.safe_load(response.json()["manifest_yaml"])["agent"]
        assert agent["binaries"] == binaries
        assert agent["env"] == {"ADAPTER_PYTHON": "/custom/venv/bin/python", "MODE": "test"}
    else:
        assert "UV_PYTHON_INSTALL_DIR" in response.text


def test_create_project_manifest_stores_backends(client, mock_entity_client, monkeypatch) -> None:
    monkeypatch.setattr(manifests_module, "download_and_extract_project", lambda *_a, **_k: Path("/tmp/p"))
    monkeypatch.setattr(
        manifests_module,
        "inspect_project",
        lambda *_a, **_k: {
            "dockerfile": "Dockerfile",
            "start_command": "run",
            "binaries": ["/app/**"],
            "port": 8000,
            "secrets": [],
            "egress": [],
            "env": {},
            "warnings": [],
        },
    )
    mock_entity_client.create = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={
            "name": "p1",
            "source_type": "project",
            "project_fileset": "default/proj",
            "backends": ["remote-mcp:9100,9101"],
        },
    )

    assert resp.status_code == 201, resp.text
    assert yaml.safe_load(resp.json()["manifest_yaml"])["backends"] == [REMOTE_MCP]


# ── agent staleness marker ───────────────────────────────────────────────────


def test_create_records_the_agents_timestamp(client, mock_entity_client, monkeypatch) -> None:
    monkeypatch.setattr(
        manifests_module,
        "resolve_agent_to_manifest",
        lambda *_a, **kw: _resolved(kw.get("egress"), agent_updated_at="2026-10-01T10:00:00Z"),
    )
    mock_entity_client.create = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "m1", "source_type": "agent", "agent": "clockbot"},
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["agent_updated_at"] == "2026-10-01T10:00:00Z"


def test_refresh_advances_the_recorded_agent_timestamp(client, mock_entity_client, monkeypatch) -> None:
    monkeypatch.setattr(
        manifests_module,
        "resolve_agent_to_manifest",
        lambda *_a, **kw: _resolved(kw.get("egress"), agent_updated_at="2026-10-05T10:00:00Z"),
    )
    existing = AgentHardenerManifest(
        name="m1",
        workspace="default",
        agent="default/clockbot",
        agent_fileset="default/old",
        agent_updated_at="2026-10-01T10:00:00Z",
    )
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post("/apis/agent-hardener/v2/workspaces/default/manifests/m1/refresh")

    assert resp.status_code == 200, resp.text
    assert resp.json()["agent_updated_at"] == "2026-10-05T10:00:00Z"


def _secrets_store(monkeypatch: pytest.MonkeyPatch, existing: set[str]) -> SecretsStore:
    store = SecretsStore(existing)
    monkeypatch.setattr(manifests_module, "get_async_nemo_client", store.client)
    return store


def test_create_splits_secret_specs_into_names_and_refs(client, mock_entity_client, monkeypatch) -> None:
    _secrets_store(monkeypatch, {"default/b-secret"})
    seen: list[list[str] | None] = []

    def _resolve(*_a, **kw):
        seen.append(kw.get("secrets"))
        return _resolved(kw.get("egress"))

    monkeypatch.setattr(manifests_module, "resolve_agent_to_manifest", _resolve)
    mock_entity_client.create = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "m1", "source_type": "agent", "agent": "clockbot", "secrets": ["A", "B=default/b-secret"]},
    )

    assert resp.status_code == 201, resp.text
    assert seen == [["A", "B"]]
    assert resp.json()["secret_refs"] == {"B": "default/b-secret"}
    assert resp.json()["declared_secrets"] == ["A", "B"]


def test_create_rejects_references_to_missing_secrets_before_resolving(client, mock_entity_client, monkeypatch) -> None:
    store = _secrets_store(monkeypatch, {"default/present"})
    monkeypatch.setattr(
        manifests_module, "resolve_agent_to_manifest", lambda *_a, **_k: pytest.fail("must not resolve the agent")
    )

    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={
            "name": "m1",
            "source_type": "agent",
            "agent": "clockbot",
            "secrets": ["OK=default/present", "GONE=other/gone"],
            "models": {"attack": {"model": "m", "api_key_secret": "no-such-key"}},
        },
    )

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "other/gone (GONE)" in detail and "default/no-such-key (attack model key)" in detail
    assert "default/present" not in detail
    assert not any(path.endswith("/access") for path in store.paths)
    mock_entity_client.create.assert_not_called()


def test_patch_rejects_a_model_key_secret_that_does_not_exist(client, mock_entity_client, monkeypatch) -> None:
    _secrets_store(monkeypatch, set())
    mock_entity_client.get = AsyncMock(return_value=AgentHardenerManifest(name="m1", workspace="default"))

    resp = client.patch(
        "/apis/agent-hardener/v2/workspaces/default/manifests/m1",
        json={"models": {"analysis": {"api_key_secret": "missing-key"}}},
    )

    assert resp.status_code == 422, resp.text
    assert "default/missing-key (analysis model key)" in resp.json()["detail"]
    mock_entity_client.update.assert_not_called()


def test_create_rejects_a_bad_secret_spec_with_422(client, mock_entity_client) -> None:
    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "m1", "source_type": "agent", "agent": "clockbot", "secrets": ["B=Bad_Name"]},
    )

    assert resp.status_code == 422, resp.text
    assert "invalid secret" in resp.text
    mock_entity_client.create.assert_not_called()


def test_refresh_keeps_explicit_refs_and_swaps_the_deployments(client, mock_entity_client, monkeypatch) -> None:
    seen: list[list[str] | None] = []

    def _resolve(*_a, **kw):
        seen.append(kw.get("secrets"))
        return _resolved(kw.get("egress"), deployed_secret_refs={"NEW_DEPLOYED": "default/new"})

    monkeypatch.setattr(manifests_module, "resolve_agent_to_manifest", _resolve)
    existing = AgentHardenerManifest(
        name="m1",
        workspace="default",
        agent="default/clockbot",
        agent_fileset="default/old",
        secrets=["PLAIN", "EXPLICIT", "BARE", "OLD_DEPLOYED"],
        secret_refs={"EXPLICIT": "default/explicit"},
        declared_secrets=["EXPLICIT", "BARE"],
        deployed_secret_refs={"OLD_DEPLOYED": "default/old", "EXPLICIT": "default/other", "BARE": "default/bare"},
    )
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = client.post("/apis/agent-hardener/v2/workspaces/default/manifests/m1/refresh")

    assert resp.status_code == 200, resp.text
    # A name only the old deployment supplied is dropped; one the operator also passed is kept.
    assert seen == [["PLAIN", "EXPLICIT", "BARE"]]
    body = resp.json()
    assert body["secret_refs"] == {"EXPLICIT": "default/explicit"}
    assert body["deployed_secret_refs"] == {"NEW_DEPLOYED": "default/new"}


@pytest.mark.parametrize("manifest_yaml", ["backends: [unclosed", "backends: api", "- just a list"])
def test_stored_user_backends_ignores_unusable_yaml(manifest_yaml: str) -> None:
    assert manifests_module._stored_user_backends(manifest_yaml) == []


def test_stored_user_backends_drops_the_gateway_entry() -> None:
    manifest_yaml = yaml.safe_dump(
        {
            "backends": [
                {"name": manifests_module.GATEWAY_BACKEND_NAME, "ports": [8080]},
                {"name": "api", "ports": [9000]},
            ]
        }
    )
    assert manifests_module._stored_user_backends(manifest_yaml) == [{"name": "api", "ports": [9000]}]


@pytest.mark.parametrize("action", ["refresh", "delete"])
@pytest.mark.parametrize("recorded_id", [None, "owned-allocation-id"])
def test_agent_fileset_cleanup_uses_recorded_or_migrated_id(
    client: TestClient,
    mock_entity_client: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    recorded_id: str | None,
) -> None:
    existing = AgentHardenerManifest(
        name="m1",
        workspace="default",
        agent="default/clockbot",
        agent_fileset="default/legacy-name" if recorded_id is None else "",
        agent_fileset_id=recorded_id,
    )
    existing._id = "manifest-id"
    mock_entity_client.get = AsyncMock(return_value=existing)
    mock_entity_client.update.side_effect = lambda entity: entity
    cleanup = MagicMock()
    monkeypatch.setattr(manifests_module, "delete_fileset_by_id", cleanup)

    url = "/apis/agent-hardener/v2/workspaces/default/manifests/m1"
    if action == "refresh":
        response = client.post(f"{url}/refresh")
        assert response.status_code == 200, response.text
        assert response.json()["agent_fileset_id"] == "scaffold-id"
    else:
        response = client.delete(url)
        assert response.status_code == 204, response.text

    cleanup.assert_called_once()
    call = cleanup.call_args
    assert call is not None
    assert call.kwargs == {"workspace": "default", "fileset_id": recorded_id or "legacy-allocation-id"}


@pytest.mark.parametrize("recorded_id", [None, "original-id"])
def test_patch_migrates_schema_and_pins_agent_fileset_once(
    client: TestClient, mock_entity_client: AsyncMock, monkeypatch: pytest.MonkeyPatch, recorded_id: str | None
) -> None:
    manifest = AgentHardenerManifest(
        name="m1", workspace="default", agent_fileset="default/scaffold", agent_fileset_id=recorded_id
    )
    manifest._id = "manifest-id"
    manifest._db_version = 7
    mock_entity_client.get = AsyncMock(return_value=manifest)
    mock_entity_client.update.side_effect = lambda updated: updated
    resolve = MagicMock(return_value=MagicMock(data=lambda: MagicMock(id="captured-id")))
    monkeypatch.setattr(FilesClient, "get_fileset", resolve)

    response = client.patch("/apis/agent-hardener/v2/workspaces/default/manifests/m1", json={"rounds": 3})

    assert response.status_code == 200, response.text
    saved = mock_entity_client.update.await_args.args[0]
    assert saved.id == "manifest-id" and saved.db_version == 7
    assert saved.agent_fileset_id == (recorded_id or "captured-id")
    assert saved.rounds == 3
    assert manifest.agent_fileset_id == recorded_id
    assert resolve.call_count == (1 if recorded_id is None else 0)


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        (AuthenticationError(httpx.Response(401)), 401),
        (PermissionDeniedError(httpx.Response(403)), 403),
        (InternalServerError(httpx.Response(503)), 500),
        (httpx.ConnectError("Files service unavailable"), 500),
    ],
)
def test_delete_lookup_failure_preserves_manifest_for_retry(
    client: TestClient,
    mock_entity_client: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    expected_status: int,
) -> None:
    """Preserve a name-only manifest on lookup failure and allow a later retry."""
    manifest = AgentHardenerManifest(name="m1", workspace="default", agent_fileset="default/agent-files")
    manifest._id = "manifest-id"
    manifest._db_version = 7
    mock_entity_client.get = AsyncMock(return_value=manifest)
    lookup = MagicMock(side_effect=failure)
    cleanup = MagicMock()
    monkeypatch.setattr(FilesClient, "get_fileset", lookup)
    monkeypatch.setattr(manifests_module, "delete_fileset_by_id", cleanup)
    url = "/apis/agent-hardener/v2/workspaces/default/manifests/m1"

    response = client.delete(url)

    assert response.status_code == expected_status
    mock_entity_client.delete_by_id.assert_not_awaited()
    cleanup.assert_not_called()
    assert manifest.id == "manifest-id" and manifest.db_version == 7
    assert manifest.agent_fileset_id is None

    lookup.side_effect = None
    lookup.return_value = MagicMock(data=lambda: MagicMock(id="captured-id"))
    assert client.delete(url).status_code == 204
    mock_entity_client.delete_by_id.assert_awaited_once_with(
        AgentHardenerManifest, "manifest-id", expected_db_version=7
    )
    cleanup.assert_called_once()
    assert cleanup.call_args.kwargs == {"workspace": "default", "fileset_id": "captured-id"}


# ── init on a name that is already saved (NAIS-820 / NAIS-843) ──────────────


def _derived_project(**overrides: object) -> dict[str, object]:
    """What `inspect_project` reports for a re-uploaded bundle: a new start command and one new host."""
    return {
        "dockerfile": "Dockerfile",
        "start_command": "/app/run-v2",
        "binaries": ["/app/**"],
        "port": 8000,
        "secrets": ["MODEL_KEY"],
        "egress": ["new.example.com"],
        "env": {},
        "warnings": [],
        **overrides,
    }


def _saved_project_manifest() -> AgentHardenerManifest:
    manifest_yaml = yaml.safe_dump(
        {
            "agent": {
                "name": "p1",
                "harness": "langgraph",
                "relay_integration_confirmed": True,
                "start_command": "/app/run-v1",
            },
            "backends": [REMOTE_MCP],
        }
    )
    return AgentHardenerManifest(
        name="p1",
        workspace="default",
        source_type="project",
        project_fileset="default/proj-v1",
        manifest_yaml=manifest_yaml,
        dockerfile="Dockerfile",
        binaries=["/app/**"],
        port=8000,
        secrets=["MODEL_KEY", "EXTRA_KEY"],
        secret_refs={"EXTRA_KEY": "default/extra"},
        egress=["kept.example.com"],
        env={"MODE": "test"},
        models={"attack": {"model": "atk/m"}},
        defenders=["guardrails"],
        rounds=3,
        attack_intensity="thorough",
        toolchain_config=_RECON,
        benign_suite=[{"tool": "t", "payload": "p", "label": "benign", "rationale": "r", "persona": "x"}],
        victim_image="registry/victim:old",
    )


def _reinit(client, monkeypatch, **body: object):
    monkeypatch.setattr(manifests_module, "download_and_extract_project", lambda *_a, **_k: Path("/tmp/p"))
    monkeypatch.setattr(manifests_module, "inspect_project", lambda *_a, **_k: _derived_project())
    return client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "p1", "source_type": "project", "project_fileset": "default/proj-v2", "update_existing": True}
        | body,
    )


def test_init_twice_updates_the_project_manifest_and_keeps_operator_settings(
    client, mock_entity_client, monkeypatch
) -> None:
    mock_entity_client.get = AsyncMock(return_value=_saved_project_manifest())
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = _reinit(client, monkeypatch)

    assert resp.status_code == 200, resp.text
    mock_entity_client.create.assert_not_awaited()
    body = resp.json()
    # Re-derived from the new upload.
    assert body["project_fileset"] == "default/proj-v2"
    agent = yaml.safe_load(body["manifest_yaml"])["agent"]
    # Kept from the saved manifest, even where the project now states another start command: the saved one
    # may be the operator's correction. Egress also takes the host the project now names.
    assert agent["start_command"] == "/app/run-v1"
    assert body["egress"] == ["kept.example.com", "new.example.com"]
    assert body["secrets"] == ["MODEL_KEY", "EXTRA_KEY"]
    assert body["secret_refs"] == {"EXTRA_KEY": "default/extra"}
    assert body["env"] == {"MODE": "test"}
    assert body["models"]["attack"]["model"] == "atk/m"
    assert (body["defenders"], body["rounds"], body["attack_intensity"]) == (["guardrails"], 3, "thorough")
    assert body["toolchain_config"] == _RECON
    assert len(body["benign_suite"]) == 1
    assert agent["harness"] == "langgraph"
    assert "relay_integration_confirmed" not in agent
    assert yaml.safe_load(body["manifest_yaml"])["backends"] == [REMOTE_MCP]
    # Built from the previous upload, so it no longer describes this one.
    assert body["victim_image"] == ""


@pytest.mark.parametrize(("declared", "expected"), [(None, 9100), (7000, 7000)], ids=["silent", "declared"])
def test_a_reinit_keeps_the_saved_port_unless_the_project_states_one(
    client, mock_entity_client, monkeypatch, declared: int | None, expected: int
) -> None:
    mock_entity_client.get = AsyncMock(return_value=_saved_project_manifest().model_copy(update={"port": 9100}))
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)
    monkeypatch.setattr(manifests_module, "download_and_extract_project", lambda *_a, **_k: Path("/tmp/p"))
    monkeypatch.setattr(manifests_module, "inspect_project", lambda *_a, **_k: _derived_project(declared_port=declared))

    body = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "p1", "source_type": "project", "project_fileset": "default/proj-v2", "update_existing": True},
    ).json()

    assert body["port"] == expected


def test_a_reinit_keeps_saved_binaries_and_start_command_unless_flags_replace_them(
    client, mock_entity_client, monkeypatch
) -> None:
    """A `--binary` or `--start-command` given at the first init survives a re-init that does not repeat it."""
    saved = _saved_project_manifest().model_copy(update={"binaries": ["/opt/conda/bin/python*"]})
    mock_entity_client.get = AsyncMock(return_value=saved)
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    kept = _reinit(client, monkeypatch).json()
    assert kept["binaries"] == ["/opt/conda/bin/python*"]
    assert yaml.safe_load(kept["manifest_yaml"])["agent"]["start_command"] == "/app/run-v1"

    replaced = _reinit(client, monkeypatch, binaries=["/usr/bin/python*"], start_command="/app/run-v3").json()
    assert replaced["binaries"] == ["/usr/bin/python*"]
    assert yaml.safe_load(replaced["manifest_yaml"])["agent"]["start_command"] == "/app/run-v3"


@pytest.mark.parametrize("sent", [{}, {"relay_integration_confirmed": True}])
def test_the_deprecated_relay_confirmation_is_accepted_but_never_written(
    client, mock_entity_client, monkeypatch, sent: dict[str, bool]
) -> None:
    """Old clients may still send it, and an old saved manifest may still hold it; neither is written back."""
    mock_entity_client.get = AsyncMock(return_value=_saved_project_manifest())
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = _reinit(client, monkeypatch, **sent)

    assert resp.status_code == 200
    assert "relay_integration_confirmed" not in yaml.safe_load(resp.json()["manifest_yaml"])["agent"]


def test_init_twice_lets_a_flag_replace_a_kept_setting(client, mock_entity_client, monkeypatch) -> None:
    mock_entity_client.get = AsyncMock(return_value=_saved_project_manifest())
    mock_entity_client.update = AsyncMock(side_effect=lambda entity: entity)

    resp = _reinit(client, monkeypatch, egress=["only.example.com"], harness="crewai")

    assert resp.status_code == 200, resp.text
    assert resp.json()["egress"] == ["only.example.com"]
    assert yaml.safe_load(resp.json()["manifest_yaml"])["agent"]["harness"] == "crewai"


@pytest.mark.parametrize(
    ("saved_source", "body", "hint"),
    [
        ("agent", {"source_type": "agent", "agent": "clockbot"}, "Run `refresh`"),
        ("agent", {"source_type": "project", "project_fileset": "default/proj"}, "created from agent"),
        ("project", {"source_type": "agent", "agent": "clockbot"}, "created from an uploaded project"),
        # Without the opt-in, a create form cannot replace a project manifest by reusing its name.
        ("project", {"source_type": "project", "project_fileset": "default/proj"}, "set update_existing"),
    ],
)
def test_init_refuses_a_name_held_by_another_source_before_resolving(
    client, mock_entity_client, monkeypatch, saved_source, body, hint
) -> None:
    saved = AgentHardenerManifest(name="m1", workspace="default", source_type=saved_source, agent="default/clockbot")
    mock_entity_client.get = AsyncMock(return_value=saved)

    def must_not_resolve(*_a: object, **_k: object) -> None:  # pragma: no cover - must not run
        raise AssertionError("a refused init must not resolve or upload anything")

    monkeypatch.setattr(manifests_module, "resolve_agent_to_manifest", must_not_resolve)
    monkeypatch.setattr(manifests_module, "download_and_extract_project", must_not_resolve)

    resp = client.post("/apis/agent-hardener/v2/workspaces/default/manifests", json={"name": "m1", **body})

    assert resp.status_code == 409, resp.text
    assert hint in resp.json()["detail"]
    mock_entity_client.create.assert_not_awaited()


def test_refresh_points_a_project_manifest_at_init(client, mock_entity_client) -> None:
    mock_entity_client.get = AsyncMock(return_value=_saved_project_manifest())

    resp = client.post("/apis/agent-hardener/v2/workspaces/default/manifests/p1/refresh")

    assert resp.status_code == 422
    assert resp.json()["detail"] == (
        "Project manifests are updated by re-running `init --project-dir <dir>` with the same name."
    )


@pytest.mark.parametrize(
    ("failure", "status", "says"),
    [
        (NemoEntityConflictError("stale db_version"), 409, "this upload was not saved"),
        (RuntimeError("db down"), 500, "the saved manifest is unchanged"),
    ],
)
def test_init_twice_reports_a_failed_write(client, mock_entity_client, monkeypatch, failure, status, says) -> None:
    mock_entity_client.get = AsyncMock(return_value=_saved_project_manifest())
    mock_entity_client.update = AsyncMock(side_effect=failure)

    resp = _reinit(client, monkeypatch)

    assert resp.status_code == status
    assert says in resp.json()["detail"]


def test_a_reinit_over_unreadable_saved_yaml_is_a_409_and_never_writes(client, mock_entity_client, monkeypatch) -> None:
    """The kept start command, harness and Relay confirmation come from the saved YAML; unreadable is not {}."""
    saved = _saved_project_manifest().model_copy(update={"manifest_yaml": "agent: ["})
    mock_entity_client.get = AsyncMock(return_value=saved)
    monkeypatch.setattr(manifests_module, "download_and_extract_project", lambda *_a, **_k: pytest.fail("read"))

    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "p1", "source_type": "project", "project_fileset": "default/proj-v2", "update_existing": True},
    )

    assert resp.status_code == 409
    assert "saved YAML is unreadable" in resp.json()["detail"]
    mock_entity_client.update.assert_not_awaited()


def test_a_reinit_the_project_cannot_satisfy_never_writes(client, mock_entity_client, monkeypatch) -> None:
    """A failed update leaves the saved manifest as it was: nothing is written before the build succeeds."""
    saved = _saved_project_manifest().model_copy(update={"binaries": []})
    mock_entity_client.get = AsyncMock(return_value=saved)
    monkeypatch.setattr(manifests_module, "download_and_extract_project", lambda *_a, **_k: Path("/tmp/p"))
    monkeypatch.setattr(manifests_module, "inspect_project", lambda *_a, **_k: _derived_project(binaries=[]))

    resp = client.post(
        "/apis/agent-hardener/v2/workspaces/default/manifests",
        json={"name": "p1", "source_type": "project", "project_fileset": "default/proj-v2", "update_existing": True},
    )

    assert resp.status_code == 400
    assert "binaries" in resp.json()["detail"]
    mock_entity_client.update.assert_not_awaited()
