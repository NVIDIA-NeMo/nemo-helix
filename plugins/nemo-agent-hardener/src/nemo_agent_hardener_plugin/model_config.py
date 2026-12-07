# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""User-selectable model configuration for a war-game.

Agent Hardener's model-driven roles collapse into three user-facing groups:

- ``attack``   — garak's red-team + detector models (the adversary).
- ``analysis`` — the defenders + the benign validator (both its synth suite-generation and its judge)
  — one shared "analysis" model.
- ``safety``   — the guardrail middleware the guardrails defender installs on the victim.

The victim's own LLM is deliberately *not* a group. In NAT it is declared in the workflow YAML, so
overriding it would mean rewriting the target's own config — the war-game measures the agent rather
than editing it. Change it in the project's workflow and re-upload.

``attack`` and ``analysis`` reach agent-hardener as subprocess env vars. ``safety``'s endpoint and key
do too; its model name travels in the manifest instead (``overrides.defenders`` → the guardrails
entry's ``config``), because it is consumed by a defender rather than by the agent-hardener process.

Each group is a :class:`ModelChoice` (model name, optional custom ``base_url``, optional Secrets
name for a custom provider key). ``None`` anywhere means "use the built-in default", so an unset
config reproduces today's behavior exactly.

This module is the single source of truth shared by the entity (stored default), the job spec
(per-run override), and the API (the defaults the UI pre-fills). It imports nothing plugin-internal
so it can be depended on from anywhere without cycles.
"""

from __future__ import annotations

from nemo_helix_plugin.agent_hardener.types import (
    ANALYSIS_DEFAULT_BASE_URL,
    ANALYSIS_DEFAULT_MODEL,
    ATTACK_DEFAULT_BASE_URL,
    ATTACK_DEFAULT_MODEL,
    SAFETY_DEFAULT_BASE_URL,
    SAFETY_DEFAULT_MODEL,
    ModelChoice,
    ModelConfigDefaults,
    ModelGroupDefault,
    WarGameModels,
    model_config_defaults,
)

__all__ = [
    "ANALYSIS_DEFAULT_BASE_URL",
    "ANALYSIS_DEFAULT_MODEL",
    "ATTACK_DEFAULT_BASE_URL",
    "ATTACK_DEFAULT_MODEL",
    "SAFETY_DEFAULT_BASE_URL",
    "SAFETY_DEFAULT_MODEL",
    "ModelChoice",
    "ModelConfigDefaults",
    "ModelGroupDefault",
    "WarGameModels",
    "effective_safety",
    "model_config_defaults",
    "needs_own_key",
]


def needs_own_key(choice: ModelChoice | None) -> bool:
    """Whether *choice* points at an endpoint other than the default without naming its own key Secret.

    The workspace's provisioned inference key is only ever sent to the default endpoint: otherwise anyone who
    can submit could route it to a server they control. Such a choice must name its own ``api_key_secret``.
    """
    if choice is None or not choice.base_url or choice.api_key_secret:
        return False
    return choice.base_url.rstrip("/") != ANALYSIS_DEFAULT_BASE_URL.rstrip("/")


def effective_safety(safety: ModelChoice | None, analysis: ModelChoice | None) -> ModelChoice | None:
    """The safety choice the guardrail judge will actually use.

    agent-hardener falls back to the analysis endpoint and key for whichever of them safety leaves unset,
    so a check of the safety model must probe that same combination. An unset model is the built-in judge,
    not the analysis model.
    """
    if safety is None:
        return None
    analysis = analysis or ModelChoice()
    return ModelChoice(
        model=safety.model or SAFETY_DEFAULT_MODEL,
        base_url=safety.base_url or analysis.base_url,
        api_key_secret=safety.api_key_secret or analysis.api_key_secret,
    )
