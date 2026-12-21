# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
from unittest.mock import patch

import pytest
from nemo_agents_plugin.cli import AgentsCLI
from nemo_agents_plugin.sdk import AgentsResource
from nemo_agents_plugin.service import AgentsService
from nemo_helix_ext.cli.core.context import CLIContext
from nemo_helix_plugin.entities.client import EntitiesClient
from nemo_helix_plugin.entities.types import EntityCreateInput
from nemo_helix_plugin.files.client import FilesClient
from nhx.core.files.service import FilesService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import create_test_client
from typer.testing import CliRunner


@pytest.mark.integration
@pytest.mark.parametrize("tagged", [False, True])
def test_register_uploads_only_included_files(tmp_path: Path, tagged: bool) -> None:
    example = Path(__file__).resolve().parents[2] / "examples/nemo-agent-config/agent-deepagents.yaml"
    config = example.read_bytes()
    if not tagged:
        config = config.replace(b"config_format: nemo-agents-spec-v1\n", b"")
        assert b"config_format" not in config
    expected = {"agent.yaml": config, "workspace/input.txt": b"agent input\n"}
    excluded = {
        ".env": b"SYNTHETIC_ONLY=1",
        ".helixignore": b"private.txt\n",
        "private.txt": b"local notes",
        "artifacts/.fabric/run-result.json": b'{"output":"local conversation"}',
    }
    for name, content in (expected | excluded).items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    with create_test_client(lambda: NemoServiceAdapter(AgentsService()), FilesService, workspace="default") as client:
        with patch("nemo_agents_plugin.fabric.validation.validate_fabric_config"):
            result = CliRunner().invoke(
                AgentsCLI().get_cli(),
                ["register", "--name", "test-agent", "--agent-config", str(tmp_path / "agent.yaml")],
                obj=CLIContext(_client=client, overrides={"workspace": "default"}),
            )
        assert result.exit_code == 0, result.output
        stored = AgentsResource(client).get("test-agent")
        assert stored["config_format"] == stored["config"]["config_format"] == "nemo-agents-spec-v1"

        files = FilesClient.from_client(client)
        entries = files.list_files(workspace="default", name="test-agent-ethos").data().data
        assert {
            entry.path: files.download_file(workspace="default", name="test-agent-ethos", path=entry.path).read()
            for entry in entries
        } == expected


@pytest.mark.integration
def test_register_raw_nat_workflow_preserves_stored_config() -> None:
    workflow = {"workflow": {"_type": "react_agent"}}
    with create_test_client(lambda: NemoServiceAdapter(AgentsService()), workspace="default") as client:
        agents = AgentsResource(client)
        agents.register(name="legacy", config=workflow, config_format="nat-workflow-v1")
        stored = agents.get("legacy")
        assert stored["config_format"] == "nat-workflow-v1"
        assert stored["config"] == workflow


@pytest.mark.integration
def test_reading_agent_from_before_format_tags_preserves_nat_without_rewriting() -> None:
    workflow = {"workflow": {"_type": "react_agent"}}
    with create_test_client(lambda: NemoServiceAdapter(AgentsService()), workspace="default") as client:
        entities = EntitiesClient.from_client(client)
        entities.create_entity(
            entity_type="agent", workspace="default", body=EntityCreateInput(name="legacy", data={"config": workflow})
        ).data()

        agent = AgentsResource(client).get("legacy")
        assert agent["config_format"] == "nat-workflow-v1"
        assert agent["config"] == workflow
        record = entities.get_entity_by_name(entity_type="agent", workspace="default", name="legacy").data()
        assert record.data == {"config": workflow}
