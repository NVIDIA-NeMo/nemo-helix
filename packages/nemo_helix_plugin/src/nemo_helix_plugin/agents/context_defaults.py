# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fill a run context's ``x-helix-default`` hints from the client's configuration.

A plugin-managed agent type can mark a context property with an
``x-helix-default`` hint, such as ``configured_default_model``. The server never
fills these in, so a run's context is always what its caller sent. Clients do,
from the active CLI context, for any hinted property the caller left out: the
same configuration that names the active workspace names the models chosen at
``nemo setup``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from nemo_helix_plugin.agents.plugin_managed_agents import (
    CONFIGURED_DEFAULT_MODEL,
    CONFIGURED_FAST_MODEL,
    HELIX_DEFAULT_SCHEMA_KEY,
)
from nemo_helix_plugin.client.config.config import get_context

logger = logging.getLogger(__name__)

_HINT_DESCRIPTIONS = {
    CONFIGURED_DEFAULT_MODEL: "the configured default model",
    CONFIGURED_FAST_MODEL: "the configured fast model",
}


@dataclass(frozen=True)
class ContextDefault:
    """A value filled into a run context for a hinted property the caller left out."""

    key: str
    hint: str
    value: str

    @property
    def notice(self) -> str:
        """One line telling the caller what was filled in, e.g. for the CLI's stderr."""
        return f"Using {_HINT_DESCRIPTIONS[self.hint]} for context.{self.key}: {self.value}"


def context_defaults(schema: Mapping[str, Any] | None, context: Mapping[str, Any]) -> list[ContextDefault]:
    """Return the values to add to *context* for hinted properties of *schema* it leaves out.

    A property *context* already has is never filled, so an explicit value
    always wins. A hint the configuration has no value for is skipped, leaving
    the server to report the missing property.
    """
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    if not isinstance(properties, Mapping):
        return []
    filled: list[ContextDefault] = []
    for key, prop in properties.items():
        hint = prop.get(HELIX_DEFAULT_SCHEMA_KEY) if isinstance(prop, Mapping) else None
        if key in context or not isinstance(hint, str):
            continue
        value = _hint_value(hint)
        if value is not None:
            filled.append(ContextDefault(key=key, hint=hint, value=value))
    return filled


def _hint_value(hint: str) -> str | None:
    """Resolve a hint from the active CLI context, or ``None`` when it has no value for it."""
    if hint not in _HINT_DESCRIPTIONS:
        return None
    try:
        context = get_context()
    except Exception:
        logger.debug("No CLI context to fill %s from.", hint, exc_info=True)
        return None
    if hint == CONFIGURED_DEFAULT_MODEL:
        return context.default_model or None
    return context.fast_model or context.default_model or None
