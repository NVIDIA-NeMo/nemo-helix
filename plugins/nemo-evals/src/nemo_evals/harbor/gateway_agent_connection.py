# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read a built-in Harbor agent's model connection to see how it reaches an Inference Gateway model."""

from __future__ import annotations

from harbor.agents.factory import AgentFactory
from harbor.agents.model_connection import PROVIDERS
from harbor.models.agent.name import AgentName
from nemo_evals.jobs.gateway_agents import GatewayAgentEnv


def harbor_gateway_agent_env(name: str) -> GatewayAgentEnv | None:
    """How the built-in Harbor agent ``name`` calls a gateway model, or None when it can't.

    An agent qualifies when it declares a model connection whose provider the gateway speaks. One that takes its
    provider from the model name is sent ``openai/<name>``, the OpenAI-style route.
    """
    try:
        agent = AgentFactory.get_agent_class(AgentName(name))
    except ValueError:
        return None
    spec = agent.MODEL_CONNECTION
    if spec is None:
        return None
    provider = spec.default_provider or "openai"
    if provider != "openai" and provider != "anthropic":
        return None
    access = PROVIDERS[provider]
    base_url_envs = (*spec.base_url_envs, *access.base_url_envs)
    api_key_envs = (*spec.api_key_envs, *access.api_key_envs)
    if not base_url_envs or not api_key_envs:
        return None
    return GatewayAgentEnv(
        base_url_env=base_url_envs[0],
        api_key_env=api_key_envs[0],
        api_style=provider,
        model_prefix="" if spec.default_provider else f"{provider}/",
    )
