# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Agent updates, through the real services and entity store."""

from typing import Any

import pytest
from nemo_agents_plugin.service import AgentsService
from nemo_helix_plugin.agents.client import AgentsClient
from nemo_helix_plugin.agents.types import RegisterAgentRequest, UpdateAgentRequest
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import ClientContext, create_test_client

pytestmark = pytest.mark.integration

_CONFIG: dict[str, Any] = {
    "config_format": "nemo-agents-spec-v1",
    "name": "calc",
    "default_harness": "hermes",
    "harnesses": {"hermes": {"kind": "hermes"}},
    "models": {"default": {"provider": "openai", "model": "openai/gpt-5.4"}},
}


class _TestAgentsService(NemoServiceAdapter):
    def __init__(self) -> None:
        super().__init__(AgentsService())


def test_update_persists_and_keeps_identity() -> None:
    with create_test_client(_TestAgentsService, client_type=ClientContext, workspace="default") as ctx:
        client = AgentsClient.from_client(ctx.client)
        created = client.register_agent(
            body=RegisterAgentRequest(name="calc", config=_CONFIG, labels={"team": "support"})
        ).data()

        for config in (
            {"models": {"default": {"model": "default/new-model"}}},
            {"instructions": {"system": {"content": "Be brief."}}},
        ):
            client.update_agent(name="calc", body=UpdateAgentRequest(config=config)).data()

        stored = client.get_agent(name="calc").data()
        assert stored.id == created.id
        assert stored.labels == {"team": "support"}
        assert stored.config["models"]["default"]["model"] == "default/new-model"
        assert stored.config["models"]["default"]["provider"] == "openai"
        assert stored.config["instructions"]["system"]["content"] == "Be brief."

        client.update_agent(name="calc", body=UpdateAgentRequest(config={"instructions": None})).data()
        assert "instructions" not in client.get_agent(name="calc").data().config
