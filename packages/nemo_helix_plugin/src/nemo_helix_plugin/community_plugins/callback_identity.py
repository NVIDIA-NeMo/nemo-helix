# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Names shared by the registry, workload token issuer and authorization client."""

import re
from uuid import UUID

from nemo_helix_plugin.community_plugins.invocation import INVOCATION_KIND

PLUGIN_CALLBACK_URL_ENV = "NHX_PLUGIN_CALLBACK_URL"
REGISTRY_PRINCIPAL = "service:plugins"
PLUGIN_PRINCIPAL_PREFIX = "service:plugin-"
PLUGIN_WORKLOAD_KIND = "community-plugin"
CONTROLLER_KIND = "community-plugin-controller"
TASK_KIND = "community-plugin-task"
CREDENTIALLESS_COMPONENTS = {INVOCATION_KIND: "api", CONTROLLER_KIND: "controller", TASK_KIND: "task"}


def callback_role_name(principal: str, installation_id: str, workspace: str) -> str:
    return f"PluginCallback:{principal}:{installation_id}:{workspace}"


def canonical_installation_id(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        return value if str(UUID(value)) == value else None
    except ValueError:
        return None


def registry_component_name(workload_id: str | None, component: str) -> str | None:
    """Validate the physical name, never infer workload authority from it alone."""
    if not workload_id or component not in CREDENTIALLESS_COMPONENTS.values():
        return None
    match = re.fullmatch(rf"system/plugin-([a-z][a-z0-9]*(?:-[a-z0-9]+)*)-{component}", workload_id)
    return match[1] if match is not None and 2 <= len(match[1]) <= 80 else None


def api_callback_principal(workload_id: str | None) -> str | None:
    name = registry_component_name(workload_id, "api")
    return PLUGIN_PRINCIPAL_PREFIX + name if name else None
