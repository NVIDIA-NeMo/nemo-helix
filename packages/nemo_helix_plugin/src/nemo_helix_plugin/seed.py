# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Plugin seed interface — what plugin authors implement for platform seeding.

Plugin authors subclass :class:`NemoSeedJob` and register the class under the
``nemo.seed`` entry-point group. The platform calls :meth:`run` when services
start up. This is useful to automatically create entities that should always
exist in the system.

An async platform SDK handle (``sdk``, see
:class:`~nemo_helix_plugin.client.adapter.AsyncHelixClient`) and a `NemoEntitiesClient`
instance are available as attributes on every `NemoSeedJob` instance. Any services called with these objects
must be running and responding to requests; to indicate these services are
required, add them to the `dependencies` ClassVar.

Seed jobs are executed every time the services are restarted, so job implementations
MUST be idempotent.

Example::

    # my_plugin/seed.py
    from my_plugin.entities import MyPluginItem
    from nemo_helix_plugin.entity_client import NemoEntityConflictError
    from nemo_helix_plugin.seed import NemoSeedJob

    _SEEDED_ITEM_NAME = "foo"

    class MySeedJob(NemoSeedJob):
        name = "my-plugin"
        dependencies = ["entities"]
        seeded_entities = (MyPluginItem,)

        async def run(self) -> None:
            item = MyPluginItem(name=_SEEDED_ITEM_NAME, workspace="system")
            try:
                await self.entities_client.create(item)
                logger.info("Created example seed entity %r", _SEEDED_ITEM_NAME)
            except NemoEntityConflictError:
                logger.debug("Example seed entity %r already exists", _SEEDED_ITEM_NAME)


    # pyproject.toml:
    # [project.entry-points."nemo.seed"]
    # my-plugin = "my_plugin.seed:MySeedJob"
"""

from __future__ import annotations

import os
import re
from abc import abstractmethod
from typing import ClassVar

from nemo_helix_plugin._base import _NamedPlugin
from nemo_helix_plugin.client.adapter import AsyncHelixClient
from nemo_helix_plugin.entity import NemoEntity
from nemo_helix_plugin.entity_client import NemoEntitiesClient
from pydantic import TypeAdapter

_BOOL_ENV_PARSER = TypeAdapter(bool)


def plugin_seed_enabled_env_var(plugin_name: str) -> str:
    normalized_name = re.sub(r"[^A-Za-z0-9]+", "_", plugin_name).strip("_")
    return f"NHX_PLATFORM_SEED_{normalized_name.upper()}_ENABLED"


def is_plugin_seed_enabled(plugin_name: str) -> bool:
    """Read the same per-job toggle in the seed runner and the auth service."""
    return _BOOL_ENV_PARSER.validate_python(os.getenv(plugin_seed_enabled_env_var(plugin_name), "true"))


class NemoSeedJob(_NamedPlugin):
    """Abstract base class for plugin-contributed seed jobs.

    The platform instantiates subclasses, injects ``sdk`` and ``entities_client``,
    then awaits :meth:`run`.

    Declare entity classes in ``seeded_entities`` to let the shared platform-seed
    identity create and read them by name in the system workspace. Prefix each
    entity type with the entry-point name in snake_case followed by an underscore.
    Install and enable the job in both the auth service and the seed runner.
    """

    name: ClassVar[str]
    description: ClassVar[str] = ""
    dependencies: ClassVar[list[str]] = []
    seeded_entities: ClassVar[tuple[type[NemoEntity], ...]] = ()

    sdk: AsyncHelixClient
    entities_client: NemoEntitiesClient

    @abstractmethod
    async def run(self) -> None:
        """Execute the seed job. Implementations must be idempotent."""
