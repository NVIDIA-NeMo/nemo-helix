# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``nemo_guardrails`` route: what a war-game job gets, and how its guardrails are adopted onto an agent."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nemo_agent_hardener_plugin import guardrails_service
from nemo_agent_hardener_plugin.api.v2 import runs as runs_module
from nemo_agent_hardener_plugin.config import NEMO_GUARDRAILS_TOKEN_ENVVAR, AgentHardenerConfig
from nemo_agent_hardener_plugin.entities import AgentHardenerRun
from nemo_agent_hardener_plugin.guardrails_service import config_data, config_name
from nemo_agent_hardener_plugin.jobs import _common, execution
from nemo_agent_hardener_plugin.jobs.manifest import _apply_enforcement
from nemo_agents_plugin.entities import Agent
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.entity_client import get_entity_client
from nemo_helix_plugin.entity_naming import NAME_PATTERN

SERVICE = {
    "enforcement_route": "nemo_guardrails",
    "nemo_guardrails_url": "http://host.docker.internal:8080",
    "nemo_guardrails_model": "default/guard",
}
RAILS = """\
[[components]]
kind = "agent_hardener.pre_tool_verifier"
[components.config.model]
model = "m"
[[components.config.guardrails]]
name = "custom_guardrail_1"
target_tool = "Clock"
system_instructions = "Refuse clock tampering."
config_id = "default/agent-hardener-run-1-custom-guardrail-1"
"""
GUARD = """\
[components.config.guard]
type = "nemo_guardrails"
base_url = "http://host.docker.internal:8080"
workspace = "default"
model = "default/guard"
api_key_env = "AGENT_HARDENER_NEMO_GUARDRAILS_TOKEN"
"""


def _config(**values: Any) -> AgentHardenerConfig:
    return AgentHardenerConfig(**values)


# ── the job ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("missing", ["nemo_guardrails_url", "nemo_guardrails_model"])
def test_the_service_route_needs_its_settings(missing: str) -> None:
    with pytest.raises(ValueError, match="needs nemo_guardrails_url and nemo_guardrails_model"):
        _config(**{**SERVICE, missing: None})


def test_the_manifest_gets_a_top_level_enforcement_block_only_on_the_service_route(tmp_path: Path) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("agent:\n  name: clockbot\n", encoding="utf-8")

    _apply_enforcement(str(manifest), _config(), "team")
    assert yaml.safe_load(manifest.read_text(encoding="utf-8")) == {"agent": {"name": "clockbot"}}

    _apply_enforcement(str(manifest), _config(**SERVICE, nemo_guardrails_host_url="http://localhost:8080"), "team")
    data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    assert "overrides" not in data
    assert data["enforcement"] == {
        "route": "nemo_guardrails",
        "nemo_guardrails": {
            "url": "http://host.docker.internal:8080",
            "host_url": "http://localhost:8080",
            "workspace": "team",
            "model": "default/guard",
        },
    }


def test_a_manifests_own_enforcement_block_is_kept(tmp_path: Path) -> None:
    manifest = tmp_path / "agent-hardener.yaml"
    manifest.write_text("enforcement:\n  route: direct\n", encoding="utf-8")
    _apply_enforcement(str(manifest), _config(**SERVICE), "team")
    assert yaml.safe_load(manifest.read_text(encoding="utf-8")) == {"enforcement": {"route": "direct"}}


def test_the_token_is_read_only_on_the_service_route() -> None:
    assert _common.guardrails_token_refs(_config(nemo_guardrails_token_secret="s")) == {}
    assert _common.guardrails_token_refs(_config(**SERVICE)) == {}
    refs = _common.guardrails_token_refs(_config(**SERVICE, nemo_guardrails_token_secret="s"))
    assert refs == {NEMO_GUARDRAILS_TOKEN_ENVVAR: "s"}


def test_the_token_survives_the_platform_credential_scrub() -> None:
    env = {NEMO_GUARDRAILS_TOKEN_ENVVAR: "token", "NHX_AUTH_TOKEN": "platform"}
    execution._scrub_platform_auth_env(env)
    assert env == {NEMO_GUARDRAILS_TOKEN_ENVVAR: "token"}


# ── adoption ────────────────────────────────────────────────────────────────


class _Service:
    """The guardrails config API: stores by name, answering ``reject`` instead when set."""

    def __init__(self) -> None:
        self.configs: dict[str, dict[str, Any]] = {}
        self.methods: list[str] = []
        self.reject: int | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.methods.append(request.method)
        if self.reject:
            return httpx.Response(self.reject, json={"detail": "no"})
        body = json.loads(request.content)
        name = body.get("name") or request.url.path.rsplit("/", 1)[-1]
        assert request.url.path.startswith("/apis/guardrails/v2/workspaces/default/configs")
        if request.method == "POST" and name in self.configs:
            return httpx.Response(409, json={"detail": "exists"})
        self.configs[name] = body["data"]
        stamp = "2026-12-29T00:00:00Z"
        stored = {"id": name, "name": name, "workspace": "default", "created_at": stamp, "updated_at": stamp}
        return httpx.Response(200, json={**stored, "data": body["data"]})


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> _Service:
    fake = _Service()
    monkeypatch.setattr(
        guardrails_service,
        "get_async_nemo_client",
        lambda **_kwargs: AsyncNemoClient(
            base_url="http://platform", http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake))
        ),
    )
    return fake


def _adopt(monkeypatch: pytest.MonkeyPatch, toml: str, config: AgentHardenerConfig) -> tuple[httpx.Response, list[Any]]:
    """Adopt a run's plugins.toml; the response, and the components of each agent update."""
    monkeypatch.setattr(runs_module.AgentHardenerConfig, "get", lambda: config)
    saved: list[Any] = []
    entities = AsyncMock()
    entities.get = AsyncMock(
        side_effect=[
            AgentHardenerRun(name="run-1", workspace="default", agent="clockbot"),
            Agent(name="clockbot", workspace="default", config={}),
        ]
    )
    entities.update = AsyncMock(side_effect=lambda e: saved.append(e.config["telemetry"]["relay_components"]) or e)
    app = FastAPI()
    app.include_router(runs_module.router, prefix="/{workspace}")
    app.dependency_overrides[get_entity_client] = lambda: entities
    response = TestClient(app).post("/default/runs/run-1/apply-mitigation", json={"guardrails_toml": toml})
    return response, saved


def test_adoption_stores_the_guardrails_for_the_agent(monkeypatch: pytest.MonkeyPatch, service: _Service) -> None:
    config = _config(**SERVICE, nemo_guardrails_agent_url="http://nemo-api:8080")

    response, [[component]] = _adopt(monkeypatch, RAILS + GUARD, config)

    assert response.status_code == 200, response.text
    assert service.configs == {"clockbot-custom-guardrail-1": config_data("Refuse clock tampering.")}
    [rail] = component["config"]["guardrails"]
    assert rail["config_id"] == "default/clockbot-custom-guardrail-1"
    assert component["config"]["guard"] == {
        "type": "nemo_guardrails",
        "base_url": "http://nemo-api:8080",
        "workspace": "default",
        "model": "default/guard",
        "api_key_env": NEMO_GUARDRAILS_TOKEN_ENVVAR,
    }

    _adopt(monkeypatch, (RAILS + GUARD).replace("tampering", "changes"), config)
    assert service.methods == ["POST", "POST", "PATCH"]
    assert service.configs == {"clockbot-custom-guardrail-1": config_data("Refuse clock changes.")}


@pytest.mark.parametrize(("status", "expected"), [(500, 502), (403, 403)])
def test_a_guardrail_that_is_not_stored_leaves_the_agent_unchanged(
    monkeypatch: pytest.MonkeyPatch, service: _Service, status: int, expected: int
) -> None:
    service.reject = status
    response, saved = _adopt(monkeypatch, RAILS + GUARD, _config(**SERVICE))
    assert response.status_code == expected, response.text
    assert saved == []


def test_a_guardrail_without_instructions_is_refused(monkeypatch: pytest.MonkeyPatch, service: _Service) -> None:
    broken = RAILS.replace('system_instructions = "Refuse clock tampering."\n', "")
    response, saved = _adopt(monkeypatch, broken + GUARD, _config(**SERVICE))
    assert response.status_code == 422
    assert (saved, service.methods) == ([], [])


def test_a_guardrail_that_is_not_a_table_is_refused(monkeypatch: pytest.MonkeyPatch, service: _Service) -> None:
    broken = (
        '[[components]]\nkind = "agent_hardener.pre_tool_verifier"\n'
        '[components.config]\nguardrails = ["text"]\n[components.config.guard]\ntype = "nemo_guardrails"\n'
    )
    response, saved = _adopt(monkeypatch, broken, _config(**SERVICE))
    assert response.status_code == 422
    assert (saved, service.methods) == ([], [])


def test_adoption_after_the_service_was_turned_off_asks_the_guard_model(
    monkeypatch: pytest.MonkeyPatch, service: _Service
) -> None:
    response, [[component]] = _adopt(monkeypatch, RAILS + GUARD, _config())
    assert response.status_code == 200, response.text
    assert "guard" not in component["config"]
    assert "config_id" not in component["config"]["guardrails"][0]
    assert service.methods == []


def test_with_auth_the_caller_writes_the_configs(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    principal = SimpleNamespace(id="user-1")
    caller = SimpleNamespace(principal_id="user-1", to_principal=lambda: SimpleNamespace(effective_principal=principal))
    monkeypatch.setattr(guardrails_service, "platform_auth_enabled", lambda: True)
    monkeypatch.setattr(guardrails_service, "current_auth_context", lambda: caller)
    monkeypatch.setattr(guardrails_service, "get_async_nemo_client", lambda **kwargs: seen.update(kwargs))
    guardrails_service._caller_client("team")
    assert (seen["on_behalf_of"], seen["workspace"]) == (principal, "team")

    monkeypatch.setattr(guardrails_service, "current_auth_context", lambda: None)
    with pytest.raises(PermissionError):
        guardrails_service._caller_client("team")


def test_the_stored_config_is_the_one_agent_hardener_writes() -> None:
    """The same hash as ``test_the_stored_config_is_the_one_helix_writes`` in agent-hardener.

    Both must change together: a run validates guardrails with its prompt, and the deployed agent uses this one.
    """
    data = json.dumps(config_data("Block {% endraw %} secrets."), sort_keys=True)
    expected = "0856cf495642524e01fc9c60eae8810bb954e1779e08a1f3da32800c2cccc6fe"  # pragma: allowlist secret
    assert hashlib.sha256(data.encode()).hexdigest() == expected


def test_config_names_fit_the_service_and_never_collide() -> None:
    assert config_name("clockbot", "custom_guardrail_1") == "clockbot-custom-guardrail-1"
    pairs = [
        ("my", "agent_x"),
        ("my-agent", "x"),
        ("my.agent", "custom_guardrail_1"),
        ("my-agent", "custom_guardrail_1"),
    ]
    names = [config_name(agent, rail) for agent, rail in [*pairs, ("a" * 63, "custom_guardrail_1")]]
    assert len(set(names)) == len(names)
    assert all(re.fullmatch(NAME_PATTERN, name) for name in names)
