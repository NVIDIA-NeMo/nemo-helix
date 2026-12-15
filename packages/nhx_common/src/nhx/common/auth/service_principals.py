# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Service principal names that belong to NeMo Helix itself."""

from __future__ import annotations

from nemo_helix_plugin.discovery import discover_entry_points
from nhx.common.controller.registry import BUILT_IN_CONTROLLERS
from nhx.common.service.registry import BUILT_IN_SERVICES

# These callers authenticate under names that are not service or controller registration keys.
_ADDITIONAL_SERVICE_NAMES = frozenset(
    {"customizer", "jobs-controller", "models-controller", "platform", "platform-seed", "rl", "unsloth"}
)


def helix_service_names() -> set[str]:
    """Return Helix-owned service names, excluding operator-configured principals."""
    names = set(BUILT_IN_SERVICES)
    names.update(_ADDITIONAL_SERVICE_NAMES)
    names.update(name for name, registration in BUILT_IN_CONTROLLERS.items() if registration.service_identity)
    names.update(discover_entry_points("nemo.services"))
    # The inference gateway authenticates each middleware as service:<entry-point name>.
    names.update(discover_entry_points("nemo.inference_middleware"))
    return names
