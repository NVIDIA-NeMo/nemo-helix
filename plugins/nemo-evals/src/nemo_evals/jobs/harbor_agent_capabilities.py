# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a built-in Harbor agent can be given, from the capabilities it declares."""

from __future__ import annotations

from functools import cache

from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.factory import AgentFactory
from harbor.agents.installed.acp_registry import is_acp_registry_shorthand
from harbor.models.agent.name import AgentName


@cache
def harbor_agent_capabilities(name: str) -> AgentCapabilities | None:
    """The capabilities the built-in Harbor agent ``name`` declares, or None when Harbor has no such agent.

    Harbor fails every trial of an agent given MCP servers or skills it doesn't support, after building the
    trial's environment. Reading the capabilities at submit refuses the run instead.
    """
    try:
        return AgentFactory.get_agent_class(AgentName(name)).capabilities
    except ValueError:
        return None


def harbor_agent_forbids_option(name: str | None, import_path: str | None, option: str) -> bool:
    """Only a built-in with a strict options model can rule out a key before the worker runs."""
    if is_acp_registry_shorthand(name):
        agent = AgentName.ACP
    elif name is not None and name in AgentName.values():
        agent = AgentName(name)
    else:
        # Harbor 0.24 accepts module:Class in either field. Match its registry without importing user code.
        path = import_path or name
        agent = next((key for key, value in AgentFactory._AGENT_MAP.items() if value == path), None)
        if agent is None:
            return False
    try:
        options = AgentFactory.get_agent_class(agent).options_model
    except (ValueError, ImportError):
        # Don't assume a worker-only agent's contract.
        return False
    return options is not None and options.model_config.get("extra") == "forbid" and option not in options.model_fields
