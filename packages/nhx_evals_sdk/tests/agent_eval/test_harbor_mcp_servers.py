# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``HarborMcpServer``: the MCP servers a Harbor run gives its agent."""

from __future__ import annotations

from typing import Any

import pytest
from nhx_evals_sdk.agent_eval.runtimes.harbor.mcp_servers import HarborMcpServer
from nhx_evals_sdk.agent_eval.runtimes.harbor.runtime import HarborRuntimeConfig
from pydantic import ValidationError


def test_a_server_reads_as_harbors_own_mcp_server_config() -> None:
    """A server copied from a task's ``[[environment.mcp_servers]]`` means the same here."""
    harbor_config = pytest.importorskip("harbor.models.task.config", reason="needs the harbor extra")

    assert set(HarborMcpServer.model_fields) == set(harbor_config.MCPServerConfig.model_fields)
    for server in (
        {"name": "docs", "url": "https://mcp.example.com/sse"},
        {"name": "docs", "transport": "http", "url": "https://mcp.example.com/mcp"},
        {"name": "files", "transport": "stdio", "command": "npx", "args": ["-y", "server-filesystem", "/app"]},
    ):
        ours = HarborMcpServer.model_validate(server).model_dump()
        assert ours == harbor_config.MCPServerConfig.model_validate(server).model_dump()


@pytest.mark.parametrize(
    ("server", "message"),
    [
        ({"name": "docs"}, "needs a `url`"),
        ({"name": "docs", "transport": "stdio"}, "needs a `command`"),
        ({"name": "docs", "transport": "stdio", "command": "serve", "url": "https://x.example"}, "not a `url`"),
        ({"name": "docs", "url": "https://x.example", "command": "serve"}, "not a `command`"),
        ({"name": "docs", "url": "https://x.example", "args": ["--verbose"]}, "not a `command`"),
        ({"name": "", "url": "https://x.example"}, "name"),
        ({"name": "docs", "url": "https://x.example", "env": {"A": "b"}}, "env"),
    ],
)
def test_a_server_has_the_fields_of_its_transport_and_no_others(server: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        HarborMcpServer.model_validate(server)


@pytest.mark.parametrize(
    "server",
    [
        # Assembled, so the secrets scan doesn't read the source line as a URL holding a credential.
        {"name": "docs", "url": "https://user:" + "sk-not-a-real-key-0123" + "@mcp.example.com/sse"},
        {"name": "docs", "transport": "stdio", "command": "serve", "args": ["--api-key", "sk-not-a-real-key-0123"]},
    ],
)
def test_a_server_holding_a_credential_is_refused_without_echoing_it(server: dict[str, Any]) -> None:
    """Harbor writes MCP servers to the job directory as given, and has no secret to give them instead."""
    with pytest.raises(ValidationError, match="can't hold a credential") as excinfo:
        HarborMcpServer.model_validate(server)
    assert "sk-not-a-real-key-0123" not in str(excinfo.value)


def test_two_servers_of_one_run_cannot_share_a_name() -> None:
    """Harbor would keep the last and drop the first without saying so."""
    servers = [{"name": "docs", "url": "https://a.example"}, {"name": "docs", "url": "https://b.example"}]
    with pytest.raises(ValidationError, match="repeated: docs"):
        HarborRuntimeConfig.model_validate({"mcp_servers": servers})
