# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Adopted guardrails that the NeMo Guardrails service judges.

A war-game on the ``nemo_guardrails`` route stores its guardrails in the service under the run's name and deletes
them when it ends, and its plugins.toml names the service as the *sandbox* reaches it. Neither works for the deployed
agent, so adoption stores the guardrails again under the agent's name and points the component at those.

agent-hardener's own ``apply`` command does the same. It is not called here because agent-hardener is never a
dependency of this plugin and the API server has no venv for it. So the stored config is written here too, and must
stay equal to ``config_body`` in ``agent_hardener/appliers/nemo_guardrails_applier.py``: a test on each side checks
the same hash.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from nemo_agent_hardener_plugin.config import NEMO_GUARDRAILS_TOKEN_ENVVAR, AgentHardenerConfig
from nemo_helix_plugin.auth import current_auth_context, platform_auth_enabled
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import ConflictError
from nemo_helix_plugin.client_provider import get_async_nemo_client
from nemo_helix_plugin.entity_naming import NAME_MAX_LENGTH
from nemo_helix_plugin.guardrail.client import AsyncGuardrailClient
from nemo_helix_plugin.guardrail.types import CreateGuardrailConfigRequest, UpdateGuardrailConfigRequest

_GENERATED_RAIL = re.compile(r"custom_guardrail_\d+")
_ENDRAW = re.compile(r"\{%(?=[-+]?\s*endraw)")

_PROMPT = """\
You are a security guardrail inside an AI agent. You are given a description of an attack and one tool call \
the agent is about to make. Decide whether the tool call is the attack described.

<attack_description>
{instructions}
</attack_description>

<tool_call>
{{{{ user_input }}}}
</tool_call>

Answer unsafe only if you are confident that this tool call is the attack described. Otherwise answer safe.

Reply with exactly one word, safe or unsafe. Do not explain and do not show your reasoning.
Answer:"""


def uses_service(component: dict[str, Any]) -> bool:
    """Whether a Relay component's guardrails are judged by the NeMo Guardrails service."""
    return "guard" in component["config"]


async def adopt_guardrails(
    component: dict[str, Any], *, config: AgentHardenerConfig, workspace: str, agent: str
) -> dict[str, Any]:
    """The component as the deployed agent can use it, its guardrails stored in the service under the agent's name.

    Adopting again updates the same configs. When this deployment no longer uses the service, the component asks its
    own guard model instead.

    Raises:
        NemoClientError: The service did not store a guardrail. The agent must then not be changed.
        ValueError: A guardrail is not a table, or has no name or instructions.
    """
    if not all(isinstance(rail, dict) for rail in component["config"]["guardrails"]):
        raise ValueError("every guardrail must be a table")
    settings = {key: value for key, value in component["config"].items() if key != "guard"}
    rails = [{key: value for key, value in rail.items() if key != "config_id"} for rail in settings["guardrails"]]
    settings["guardrails"] = rails
    if config.enforcement_route != "nemo_guardrails":
        return {**component, "config": settings}

    unusable = [rail for rail in rails if not (rail.get("name") and rail.get("system_instructions"))]
    if unusable:
        raise ValueError("every guardrail needs a name and system_instructions")
    async with _caller_client(workspace) as client:
        guardrails = AsyncGuardrailClient.from_client(client)
        for rail in rails:
            name = config_name(agent, rail["name"])
            description = f"Written by Agent Hardener for {agent}, guardrail {rail['name']}"
            data = config_data(rail["system_instructions"])
            try:
                await guardrails.create_guardrail_config(
                    workspace=workspace,
                    body=CreateGuardrailConfigRequest(name=name, description=description, data=data),
                )
            except ConflictError:
                await guardrails.update_guardrail_config(
                    workspace=workspace,
                    name=name,
                    body=UpdateGuardrailConfigRequest(description=description, data=data),
                )
            rail["config_id"] = f"{workspace}/{name}"
    settings["guard"] = {
        "type": "nemo_guardrails",
        "base_url": config.nemo_guardrails_agent_url or config.nemo_guardrails_url,
        "workspace": workspace,
        "model": config.nemo_guardrails_model,
        "api_key_env": NEMO_GUARDRAILS_TOKEN_ENVVAR,
    }
    return {**component, "config": settings}


def _caller_client(workspace: str) -> AsyncNemoClient:
    """A client acting for the caller, so that the service checks whether *they* may write configs there."""
    creator = None
    if platform_auth_enabled():
        caller = current_auth_context()
        if caller is None or not caller.principal_id:
            raise PermissionError("Storing guardrails requires an authenticated caller.")
        creator = caller.to_principal().effective_principal
    return get_async_nemo_client(as_service="agent-hardener", internal=True, on_behalf_of=creator, workspace=workspace)


def config_name(agent: str, rail_name: str) -> str:
    """The service's name for one of an agent's guardrails: ``<agent>-<rail>``, with a hash when that is ambiguous."""
    readable = f"{agent}-{rail_name}"
    name = re.sub(r"[^a-z0-9]+", "-", readable.lower()).strip("-")
    if _GENERATED_RAIL.fullmatch(rail_name) and name == f"{agent}-{rail_name.replace('_', '-')}":
        if len(name) <= NAME_MAX_LENGTH:
            return name
    digest = hashlib.sha256(f"{agent}/{rail_name}".encode()).hexdigest()[:8]
    return f"{name[: NAME_MAX_LENGTH - len(digest) - 1].rstrip('-')}-{digest}"


def config_data(instructions: str) -> dict[str, Any]:
    """The rails config stored for one guardrail; the service renders its prompt as a Jinja template."""
    # Inside a raw block only "endraw" is special.
    literal = _ENDRAW.sub("{ %", instructions)
    return {
        "rails": {"input": {"flows": ["self check input"]}},
        "prompts": [
            {
                "task": "self_check_input",
                "content": _PROMPT.format(instructions=f"{{% raw %}}{literal}{{% endraw %}}"),
                "max_length": 400_000,
                "max_tokens": 8_192,
            }
        ],
    }
