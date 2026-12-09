# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCP servers a Harbor run gives its agent, on top of the ones each task declares.

:class:`HarborMcpServer` has the fields of Harbor's ``MCPServerConfig``, so a server reads the same here as
in a task's ``[[environment.mcp_servers]]``. It is its own model because Harbor is an optional SDK extra and
``HarborRuntimeConfig`` must validate without it.

Harbor gives an MCP server a URL or a command, and nothing else: no environment variables and no headers.
A server named here therefore can't be handed a secret, and Harbor writes what it is given to the job
directory. A user and password in a URL and a value shaped like an issued token are refused. Any other
secret in a URL or an argument passes, so the check is a backstop and not a guarantee.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Any, Literal, Self

from nhx_evals_sdk.agent_eval.runtimes.harbor.agent_layer import has_url_credentials
from nhx_evals_sdk.agent_eval.runtimes.provenance import credential_shaped_settings
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class HarborMcpServer(BaseModel):
    """One MCP server the agent can call: reached at a URL, or started by a command in the task container."""

    # Validation error text never echoes inputs, so a rejected credential isn't printed back.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str = Field(min_length=1, description="Name the agent knows the server by.")
    transport: Literal["sse", "streamable-http", "stdio"] = Field(
        default="sse",
        description="How the agent talks to the server: `sse` or `streamable-http` to a `url`, or `stdio` to a "
        "`command` the agent starts in the task container. `http` is read as `streamable-http`.",
    )
    url: str | None = Field(default=None, description="The server's URL, for `sse` and `streamable-http`.")
    command: str | None = Field(
        default=None, description="Program that starts the server, for `stdio`. The task's image must have it."
    )
    args: list[str] = Field(default_factory=list, description="Arguments to `command`.")

    @field_validator("transport", mode="before")
    @classmethod
    def _http_is_streamable_http(cls, value: Any) -> Any:
        return "streamable-http" if value == "http" else value

    @model_validator(mode="after")
    def _transport_has_its_fields(self) -> Self:
        if self.transport == "stdio":
            if not self.command:
                raise ValueError("an MCP server with transport `stdio` needs a `command`")
            if self.url is not None:
                raise ValueError("an MCP server with transport `stdio` takes a `command`, not a `url`")
        else:
            if not self.url:
                raise ValueError(f"an MCP server with transport `{self.transport}` needs a `url`")
            if self.command is not None or self.args:
                raise ValueError(f"an MCP server with transport `{self.transport}` takes a `url`, not a `command`")
        return self

    @model_validator(mode="after")
    def _carries_no_credentials(self) -> Self:
        settings = self.model_dump(exclude={"name", "transport"}, exclude_none=True)
        if has_url_credentials(settings) or credential_shaped_settings(settings):
            raise ValueError(
                "an MCP server's `url`, `command` and `args` are written to the job directory as they are, so "
                "they can't hold a credential. Harbor gives a run's MCP servers no secrets; an MCP server that "
                "needs one belongs to a registered agent."
            )
        return self


def require_unique_mcp_server_names(servers: Sequence[HarborMcpServer]) -> None:
    """Refuse two servers with one name: Harbor keeps only the last, silently."""
    counts = Counter(server.name for server in servers)
    repeated = sorted(name for name, count in counts.items() if count > 1)
    if repeated:
        raise ValueError(f"MCP server names must be unique; repeated: {', '.join(repeated)}")
