# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Identity labels on the agent images the platform builds; the image sweep acts only on these."""

from __future__ import annotations

from nemo_deployments_plugin.backends.labels import MANAGED_BY_KEY, RESOURCE_SCOPE_LABEL
from nemo_deployments_plugin.constants import MANAGED_BY_LABEL

#: Docker tags are daemon-global but the auth boundary is the workspace, so every
#: image is nested under ``{TAG_NAMESPACE}/{workspace}/``.
TAG_NAMESPACE = "nemo-agents"
IMAGE_WORKSPACE_LABEL = "nemo.nvidia.com/agent-workspace"
IMAGE_AGENT_LABEL = "nemo.nvidia.com/agent-name"
IMAGE_SPEC_REVISION_LABEL = "nemo.nvidia.com/agent-spec-revision"


def build_labels(*, workspace: str, agent: str, resource_scope: str, spec_revision: str = "") -> dict[str, str]:
    labels = {
        MANAGED_BY_KEY: MANAGED_BY_LABEL,
        IMAGE_WORKSPACE_LABEL: workspace,
        IMAGE_AGENT_LABEL: agent,
        RESOURCE_SCOPE_LABEL: resource_scope,
    }
    if spec_revision:
        labels[IMAGE_SPEC_REVISION_LABEL] = spec_revision
    return labels
