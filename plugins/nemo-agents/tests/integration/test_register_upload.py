# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
from unittest.mock import patch

import pytest
from nemo_agents_plugin.cli import AgentsCLI
from nemo_agents_plugin.service import AgentsService
from nemo_helix_ext.cli.core.context import CLIContext
from nemo_helix_plugin.files.client import FilesClient
from nhx.core.files.service import FilesService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import create_test_client
from typer.testing import CliRunner


@pytest.mark.integration
def test_register_uploads_only_included_files(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[2] / "examples/nemo-agent-config/agent-deepagents.yaml"
    expected = {"agent.yaml": example.read_bytes(), "workspace/input.txt": b"agent input\n"}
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

        files = FilesClient.from_client(client)
        entries = files.list_files(workspace="default", name="test-agent-ethos").data().data
        assert {
            entry.path: files.download_file(workspace="default", name="test-agent-ethos", path=entry.path).read()
            for entry in entries
        } == expected
