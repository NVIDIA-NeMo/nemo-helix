# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Names for a registry-owned, credentialless Docker API workload."""

from uuid import UUID

REGISTRY_PRINCIPAL = "service:plugins"
API_WORKLOAD_KIND = "deployable-plugin-api"


def api_name(installation: UUID) -> str:
    return f"plugin-{installation.hex}-api"


def matches_api(workspace: str, name: str, workload_id: str | None) -> bool:
    if workspace != "system" or not workload_id:
        return False
    try:
        installation = UUID(workload_id)
    except ValueError:
        return False
    return str(installation) == workload_id and api_name(installation) == name
