# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Entities service MCP server implementation.

This module provides MCP tools for the entities service, including workspace
discovery and management operations.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from fastmcp import FastMCP
from nemo_helix_plugin.workspaces.client import AsyncWorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceRequest, ListWorkspacesQueryParams
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.mcp import format_error_response

logger = logging.getLogger(__name__)

# Called once per tool call with the tool's name; returns the client that call uses
WorkspacesClientProvider = Callable[[str], AsyncWorkspacesClient]


def _shared_client_provider(base_url: str | None) -> WorkspacesClientProvider:
    """Every tool call uses one client that acts as the server."""
    shared_client = AsyncWorkspacesClient.from_client(get_async_nemo_client(base_url=base_url))
    return lambda _tool_name: shared_client


def create_server(
    base_url: str | None = None,
    enable_destructive_tools: bool = False,
    workspaces_client_for: WorkspacesClientProvider | None = None,
) -> FastMCP:
    """
    Create and configure the entities service MCP server.

    This server provides tools for workspace discovery and entity management
    operations exposed by the entities service.

    Args:
        base_url: Optional NeMo Helix base URL
        enable_destructive_tools: Also register tools that delete resources
            (``delete_workspace``). Off by default because an LLM client can be
            steered into calling them.
        workspaces_client_for: Picks the platform client for each tool call, for
            example one that acts as the calling user. Defaults to one shared
            client that acts as the server.

    Returns:
        Configured FastMCP server instance with entities tools registered
    """
    # Initialize FastMCP server for entities service
    server = FastMCP("NeMo Entities Service")

    client_for = workspaces_client_for or _shared_client_provider(base_url)

    # === WORKSPACE TOOLS ===

    @server.tool(description="List workspaces in the NeMo Helix")
    async def list_workspaces(
        page: int = 1,
        page_size: int = 50,
        search_by_like: str | None = None,
    ) -> dict[str, Any]:
        """
        List all workspaces available in the NeMo Helix.

        This is a read-only operation that retrieves workspace information including
        IDs, descriptions, and metadata.

        Args:
            page: Page number to retrieve (default: 1)
            page_size: Number of items per page (default: 50)
            search_by_like: Optional search filter using SQL LIKE syntax (e.g., "%prod%")

        Returns:
            Dictionary containing:
            - success: Boolean indicating if the operation succeeded
            - workspaces: List of workspace objects with id, description, etc.
            - total: Total number of workspaces matching the filter
            - page: Current page number
            - page_size: Items per page
        """
        try:
            workspaces_client = client_for("list_workspaces")
            # Call the SDK to list workspaces with pagination and filtering
            query_params: ListWorkspacesQueryParams = {"page": page, "page_size": page_size}
            if search_by_like is not None:
                query_params["filter"] = search_by_like
            response = await workspaces_client.list_workspaces(query_params=query_params)

            # Extract workspace data from the paginated response
            workspaces = []
            async for workspace in response.items():
                workspaces.append(
                    {
                        "id": workspace.id,
                        "name": workspace.name,
                        "description": workspace.description,
                        "created_at": str(workspace.created_at) if hasattr(workspace, "created_at") else None,
                    }
                )

            # Get total count from pagination if available, otherwise use length
            page_result = response.page()
            total = page_result.metadata.get("total_results", len(workspaces))

            return {
                "success": True,
                "workspaces": workspaces,
                "total": total,
                "page": page,
                "page_size": page_size,
            }
        except Exception as e:
            return format_error_response(e)

    @server.tool(description="Create a new workspace in the NeMo Helix")
    async def create_workspace(
        name: str,
        description: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a new workspace in the NeMo Helix.

        Workspaces are the fundamental organizational boundary. All resources
        (models, datasets, jobs, etc.) must belong to a workspace.

        Args:
            name: Unique workspace name. Must follow RFC 1035 DNS label rules:
                  lowercase alphanumeric and hyphens, starting with a letter,
                  max 63 characters. Cannot be changed after creation.
            description: Optional free-form text describing the workspace's purpose.

        Returns:
            Dictionary containing:
            - success: Boolean indicating if the operation succeeded
            - workspace: Created workspace object with id, name, description
            - message: Human-readable success message
        """
        try:
            workspaces_client = client_for("create_workspace")
            # Call the SDK to create the workspace
            workspace = (
                await workspaces_client.create_workspace(
                    body=CreateWorkspaceRequest(name=name, description=description)
                )
            ).data()

            return {
                "success": True,
                "workspace": {
                    "id": workspace.id,
                    "name": workspace.name,
                    "description": workspace.description,
                    "created_at": str(workspace.created_at) if hasattr(workspace, "created_at") else None,
                },
                "message": f"Workspace '{name}' created successfully",
            }
        except Exception as e:
            return format_error_response(e)

    async def delete_workspace(
        name: str,
    ) -> dict[str, Any]:
        """
        Delete a workspace from the NeMo Helix.

        WARNING: This is a destructive operation. Deleting a workspace will also
        delete all resources contained within it (models, datasets, jobs, etc.).

        Args:
            name: Name of the workspace to delete.

        Returns:
            Dictionary containing:
            - success: Boolean indicating if the operation succeeded
            - message: Human-readable success/error message
        """
        try:
            workspaces_client = client_for("delete_workspace")
            # Call the SDK to delete the workspace
            (await workspaces_client.delete_workspace(name=name)).data()

            return {
                "success": True,
                "message": f"Workspace '{name}' deleted successfully",
            }
        except Exception as e:
            return format_error_response(e)

    if enable_destructive_tools:
        server.tool(description="Delete a workspace from the NeMo Helix")(delete_workspace)

    return server
