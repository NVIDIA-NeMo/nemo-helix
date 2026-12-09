# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from nemo_agents_plugin.entities import AgentRedeployLock
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityNotFoundError


async def require_redeploy_lock(client: NemoEntitiesClient, workspace: str, agent: str, lock_id: UUID | None) -> None:
    try:
        lock = await client.get(AgentRedeployLock, workspace=workspace, name=agent)
    except NemoEntityNotFoundError:
        owner = None
    else:
        owner = None if lock.expired(datetime.now(UTC)) else lock.lock_id

    if owner != lock_id:
        detail = (
            f"A redeploy is already in progress for '{workspace}/{agent}'."
            if lock_id is None
            else "The redeploy lock is no longer held."
        )
        raise HTTPException(status_code=409, detail=detail)
