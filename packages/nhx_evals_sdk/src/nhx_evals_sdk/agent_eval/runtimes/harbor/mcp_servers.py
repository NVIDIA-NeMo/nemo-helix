# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCP servers a Harbor run gives its agent, on top of the ones each task declares.

:class:`HarborMcpServer` has the fields of Harbor's ``MCPServerConfig``, so a server reads the same here as
in a task's ``[[environment.mcp_servers]]``. It is its own model because Harbor is an optional SDK extra and
``HarborRuntimeConfig`` must validate without it.

Harbor gives an MCP server a URL or a command, and nothing else: no environment variables and no headers.
A server named here therefore can't be handed a secret, and Harbor writes what it is given to the job
directory, so a URL or an argument that carries a credential this module recognizes is refused. It
recognizes a user and password in a URL, a query parameter, flag or header named like a key or a token,
and a value shaped like an issued token. It can't recognize every secret.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator, Sequence
from typing import Any, Literal, Self
from urllib.parse import parse_qsl, urlsplit

from nhx_evals_sdk.agent_eval.runtimes.harbor.agent_layer import has_url_credentials
from nhx_evals_sdk.agent_eval.runtimes.provenance import credential_shaped_settings
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: An argument that names its own value: ``--flag=value``, ``NAME=value`` or ``Header: value``.
_NAMED_ARG = re.compile(r"-{0,2}([A-Za-z][\w.-]*)\s*[=:]\s*(\S.*)", re.DOTALL)
#: A value no credential has: a number or a switch, as in ``--token-limit 4096``.
_PLAIN_VALUE = re.compile(r"[\d.,_]+|true|false|yes|no|on|off|none|null", re.IGNORECASE)


def _named_values(url: str | None, args: Sequence[str]) -> Iterator[tuple[str, str, str]]:
    """What a server's URL and arguments carry under a name, as ``(where, name, value)``.

    A query parameter of the URL, an argument that names its own value, and a ``--flag`` followed by its value.
    """
    if url:
        for name, value in parse_qsl(urlsplit(url).query):
            yield "query parameter", name, value
    flag: str | None = None
    for arg in args:
        named = _NAMED_ARG.fullmatch(arg)
        if named:
            yield "argument", named[1], named[2]
        elif flag is not None and not arg.startswith("-"):
            yield "argument", flag, arg
        flag = arg.lstrip("-") if arg.startswith("-") and named is None else None


def _credential_names(url: str | None, args: Sequence[str]) -> list[str]:
    """The query parameters and arguments whose name says they hold a credential, such as ``apiKey`` or ``--token``.

    Only names are returned, never values. ``${NAME}`` templates, numbers and switches pass.
    """
    found: list[str] = []
    for where, name, value in _named_values(url, args):
        if _PLAIN_VALUE.fullmatch(value):
            continue
        # `apiKey` and `x-api-key` read as `api_key`, the spelling the shared check knows.
        words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).replace("-", "_")
        if credential_shaped_settings({words: value}):
            found.append(f"{where} `{name}`")
    return list(dict.fromkeys(found))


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
        named = _credential_names(self.url, self.args)
        if has_url_credentials(settings) or credential_shaped_settings(settings) or named:
            raise ValueError(
                "an MCP server's `url`, `command` and `args` are written to the job directory as they are, so "
                "they can't hold a credential. Harbor gives a run's MCP servers no secrets; an MCP server that "
                "needs one belongs to a registered agent."
                + (f" Named like a credential: {', '.join(named)}." if named else "")
            )
        return self


def require_unique_mcp_server_names(servers: Sequence[HarborMcpServer]) -> None:
    """Refuse two servers with one name: Harbor keeps only the last, silently."""
    counts = Counter(server.name for server in servers)
    repeated = sorted(name for name, count in counts.items() if count > 1)
    if repeated:
        raise ValueError(f"MCP server names must be unique; repeated: {', '.join(repeated)}")
