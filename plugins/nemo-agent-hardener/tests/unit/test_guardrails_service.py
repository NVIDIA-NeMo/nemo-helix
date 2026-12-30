# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``nemo_guardrails`` route: what a war-game job gets."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from nemo_agent_hardener_plugin.config import NEMO_GUARDRAILS_TOKEN_ENVVAR, AgentHardenerConfig
from nemo_agent_hardener_plugin.jobs import _common, execution
from nemo_agent_hardener_plugin.jobs.manifest import _apply_enforcement

SERVICE = {
    "enforcement_route": "nemo_guardrails",
    "nemo_guardrails_url": "http://host.docker.internal:8080",
    "nemo_guardrails_model": "default/guard",
}


def _config(**values: Any) -> AgentHardenerConfig:
    return AgentHardenerConfig(**values)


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
