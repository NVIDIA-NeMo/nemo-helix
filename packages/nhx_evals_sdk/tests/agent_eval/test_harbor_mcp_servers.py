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


def _url_server(query: str) -> dict[str, Any]:
    return {"name": "search", "transport": "streamable-http", "url": f"https://mcp.example.com/mcp?{query}"}


def _stdio_server(*args: str) -> dict[str, Any]:
    return {"name": "search", "transport": "stdio", "command": "serve", "args": list(args)}


@pytest.mark.parametrize(
    ("server", "named"),
    [
        # With no headers and no environment to give, a key in the query string is what a user reaches for.
        (_url_server("apiKey=opaque-value-0123"), "query parameter `apiKey`"),
        (_url_server("v=2&access_token=opaque-value-0123"), "query parameter `access_token`"),
        (_stdio_server("--x-api-key=opaque-value-0123"), "argument `x-api-key`"),
        (_stdio_server("--token", "opaque-value-0123"), "argument `token`"),
        (_stdio_server("--header", "Authorization: Bearer opaque-value-0123"), "argument `Authorization`"),
        (_stdio_server("SERVICE_PASSWORD=opaque-value-0123"), "argument `SERVICE_PASSWORD`"),
    ],
)
def test_a_value_whose_name_says_credential_is_refused_and_only_the_name_is_shown(
    server: dict[str, Any], named: str
) -> None:
    """An opaque key has no shape to recognize, so the name it sits under is what gives it away."""
    with pytest.raises(ValidationError, match="can't hold a credential") as excinfo:
        HarborMcpServer.model_validate(server)
    assert f"Named like a credential: {named}." in str(excinfo.value)
    assert "opaque-value-0123" not in str(excinfo.value)


@pytest.mark.parametrize(
    "server",
    [
        _url_server("version=2&topic=tokenizers"),
        # A number or a switch under such a name is a setting, not a credential.
        _url_server("max_tokens=4096"),
        _stdio_server("--token-limit", "4096", "--use-auth-token=false"),
        # `${NAME}` names a credential without carrying it.
        _stdio_server("--api-key", "${SEARCH_API_KEY}"),
        _stdio_server("-y", "@modelcontextprotocol/server-filesystem", "/app", "--root=/srv/data"),
    ],
)
def test_ordinary_query_parameters_and_arguments_are_accepted(server: dict[str, Any]) -> None:
    HarborMcpServer.model_validate(server)


def test_two_servers_of_one_run_cannot_share_a_name() -> None:
    """Harbor would keep the last and drop the first without saying so."""
    servers = [{"name": "docs", "url": "https://a.example"}, {"name": "docs", "url": "https://b.example"}]
    with pytest.raises(ValidationError, match="repeated: docs"):
        HarborRuntimeConfig.model_validate({"mcp_servers": servers})
