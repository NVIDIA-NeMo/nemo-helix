# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""HTTP error translation for routes backed by the Entity Store."""

from fastapi import HTTPException, status
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.entities import is_workspace_not_found
from nemo_helix_plugin.entities.types import WORKSPACE_NOT_FOUND_CODE


def raise_for_workspace_not_found(error: Exception, workspace: str) -> None:
    """Convert a coded missing-workspace error from an entity read or write to 404."""
    if is_workspace_not_found(error) or (
        isinstance(error, NotFoundError)
        and isinstance(error.body, dict)
        and error.body.get("code") == WORKSPACE_NOT_FOUND_CODE
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Workspace '{workspace}' not found"
        ) from error
