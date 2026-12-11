# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Names shared by the registry, workload token issuer and authorization client."""

import re
from uuid import UUID

PLUGIN_CALLBACK_URL_ENV = "NHX_PLUGIN_CALLBACK_URL"
REGISTRY_PRINCIPAL = "service:plugins"
PLUGIN_PRINCIPAL_PREFIX = "service:plugin-"
PLUGIN_WORKLOAD_KIND = "community-plugin"
PLUGIN_INSTALLATION_CLAIM = "nhx_plugin_installation_id"
PLUGIN_INSTALLATION_POLICY_FIELD = "verified_plugin_installation_id"


def callback_role_name(principal: str, installation_id: str, workspace: str) -> str:
    return f"PluginCallback:{principal}:{installation_id}:{workspace}"


def canonical_installation_id(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        return value if str(UUID(value)) == value else None
    except ValueError:
        return None


def api_callback_principal(workload_id: str | None) -> str | None:
    """Only the registry's v2 system API deployment has this physical name."""
    if not workload_id:
        return None
    match = re.fullmatch(r"system/plugin-([a-z][a-z0-9]*(?:-[a-z0-9]+)*)-api", workload_id)
    if match is None or not 2 <= len(match[1]) <= 80:
        return None
    return PLUGIN_PRINCIPAL_PREFIX + match[1]
