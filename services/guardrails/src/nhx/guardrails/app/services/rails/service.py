# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
from typing import List, Union

from nhx.guardrails.app.handlers.utils import get_main_model_from_rails_config, to_internal_rails_config
from nhx.guardrails.app.services.configs.registry import ConfigRegistry
from nhx.guardrails.app.services.rails.engine import RailsEngine, create_rails_engine
from nhx.guardrails.app.services.rails.registry import RailsRegistry
from nhx.guardrails.app.services.rails.tool_rails import create_tool_rails_engine
from nhx.guardrails.app.utils.config_utils import configure_rails_config
from nhx.guardrails.app.utils.context_utils import set_main_model_into_context
from nhx.guardrails.entities.values._private import Model, RailsConfig

logger = logging.getLogger(__name__)

TOOL_RAILS_ENGINE_SUFFIX = ":tool-rails"
"""Marks the registry entry of a config's tool-rails engine, so it never replaces the main one."""


class RailsService:
    def __init__(self, rails_registry: RailsRegistry, config_registry: ConfigRegistry):
        self._rails_registry = rails_registry
        self._config_registry = config_registry

    async def get_config(self, config_ids: Union[str, List[str]]) -> RailsConfig:
        """Returns the rails instance for the given config id."""
        return await self._config_registry.get(config_ids=config_ids)

    async def get_rails(
        self,
        config_ids: List[str],
        model: Model,
        req_headers_cache_key: str | None = None,
        *,
        tool_rails: bool = False,
    ) -> RailsEngine:
        """Returns the rails instance for the given config id.

        With ``tool_rails``, returns the IORails engine that runs only the config's tool-call and
        tool-result rails (see :mod:`~nhx.guardrails.app.services.rails.tool_rails`). It is cached
        apart from the engine for the config's other rails.
        """

        engine = model.engine or "nim"
        if tool_rails:
            engine = f"{engine}{TOOL_RAILS_ENGINE_SUFFIX}"
        model_name = model.model or "main"

        # Fetch the configs on every request, as the caller. This is the access check: a cached engine
        # must never go to someone who can't read its config. It's one entity lookup per config, which
        # is much cheaper than building an engine.
        entities = await self._config_registry.fetch_entities(config_ids)
        config_versions = tuple((entities[cid].id, entities[cid].db_version) for cid in config_ids)

        # Only reuse the engine if it was built from these exact config versions. Comparing versions
        # instead of timestamps also picks up updates made on other replicas.
        if (
            cached_rails_entry := self._rails_registry.get_cache_entry(
                config_ids, engine, model_name, req_headers_cache_key
            )
        ) and cached_rails_entry.config_versions == config_versions:
            logger.debug(
                f"Found cached rails entry for config_ids {config_ids}, engine {engine}, model_name {model_name}, req_headers_cache_key {req_headers_cache_key}"
            )
            return cached_rails_entry.llm_rails

        base_config = self._config_registry.build_config(config_ids, entities)
        rails_config = configure_rails_config(base_config, model)

        # Set the main model into context, so we can extract relevant information (ex. base URL) at inference time
        main_model = get_main_model_from_rails_config(rails_config)
        set_main_model_into_context(main_model)

        try:
            # Run LLMRails init in a thread to avoid blocking the event loop.
            # LLMRails.__init__ has blocking file I/O and a blocking thread.join() for KB init.
            build = create_tool_rails_engine if tool_rails else create_rails_engine
            llm_rails = await asyncio.to_thread(build, to_internal_rails_config(rails_config))
        except Exception as e:
            logger.error(f"Failed to instantiate LLMRails instance for config {config_ids} and model {model_name}")
            raise e

        self._rails_registry.add(
            config_ids, engine, model_name, req_headers_cache_key, llm_rails, config_versions=config_versions
        )

        return llm_rails
