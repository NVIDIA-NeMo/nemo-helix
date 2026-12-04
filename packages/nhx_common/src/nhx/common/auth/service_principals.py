# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Service principal names that belong to NeMo Helix itself."""

from __future__ import annotations

import logging

from nemo_helix_plugin.discovery import discover_entry_points
from nhx.common.controller.registry import BUILT_IN_CONTROLLERS

logger = logging.getLogger(__name__)

HELIX_BUILT_IN_SERVICE_NAMES = frozenset(
    {
        "auth",
        "customizer",
        "entities",
        "files",
        "guardrails",
        "hello-world",
        "inference-gateway",
        "intake",
        "jobs",
        "jobs-controller",
        "models",
        "models-controller",
        "platform",
        "platform-seed",
        "rl",
        "secrets",
        "studio",
        "unsloth",
    }
)


def helix_service_names(*, strict: bool = False) -> set[str]:
    """Return the names Helix services, built-in controllers, plugin services and inference middleware authenticate as.

    Each name ``x`` is the principal ``service:x``. Configured extra service principals are not included.
    With *strict*, a service registry that cannot be loaded raises instead of being skipped, so a
    caller that refuses these names never fails open.
    """
    names = set(HELIX_BUILT_IN_SERVICE_NAMES)
    names.update(name for name, registration in BUILT_IN_CONTROLLERS.items() if registration.service_identity)
    try:
        from nhx.platform_runner.registry import get_available_services

        names.update(get_available_services().keys())
    except Exception:
        if strict:
            raise
        logger.debug("Could not load Helix service registry for service principal names", exc_info=True)
    # The inference gateway authenticates each middleware it loads as service:<entry-point name>.
    names.update(discover_entry_points("nemo.inference_middleware").keys())
    return names
