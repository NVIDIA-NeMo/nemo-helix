# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-call platform clients for the authenticated MCP caller."""

from __future__ import annotations

import logging

from fastmcp.server.dependencies import get_access_token
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.workspaces.client import AsyncWorkspacesClient
from nhx.common.mcp.caller_client import as_caller
from nhx.core.entities.mcp.server import WorkspacesClientProvider

logger = logging.getLogger(__name__)


class CallerNotAuthenticatedError(RuntimeError):
    """A tool ran without an authenticated caller; it never falls back to the server's identity."""


def workspaces_client_for_caller(platform_client: AsyncNemoClient) -> WorkspacesClientProvider:
    """Build a provider whose client forwards the calling user's credential to the platform."""

    def provider(tool_name: str) -> AsyncWorkspacesClient:
        access_token = get_access_token()
        if access_token is None:
            raise CallerNotAuthenticatedError("This tool call has no authenticated caller")
        logger.info("MCP tool %s called by %s", tool_name, access_token.subject)
        return AsyncWorkspacesClient.from_client(as_caller(platform_client, access_token.token))

    return provider
