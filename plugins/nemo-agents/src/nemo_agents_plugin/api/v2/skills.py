# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""CRUD routes for Skill, mounted at ``/apis/agents/v2/workspaces/{workspace}/skills``.

A Skill names where an agent skill's files live. It holds no content, so these routes never read the
source: whoever uses the skill checks the source when it copies the files.
"""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from nemo_agents_plugin.api.v2._perms import SkillPerms
from nemo_agents_plugin.api.v2.dependencies import get_entity_client
from nemo_agents_plugin.api.v2.environments import _create_entity, _delete_entity, _get_entity, _list_entities
from nemo_agents_plugin.authz import scope
from nemo_agents_plugin.entities import Skill
from nemo_agents_plugin.schema import CreateSkillRequest, SkillFilter, SkillPage
from nemo_helix_plugin.api.filters import make_filter_obj_dep
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.entities.base import ID_PATTERN
from nemo_helix_plugin.entity_client import NemoEntitiesClient
from nemo_helix_plugin.refs import ENTITY_REF_PATTERN

router = APIRouter()

_skill_filter_dep = make_filter_obj_dep(SkillFilter)


@router.post("/skills", response_model=Skill, status_code=201, tags=["Agent Skills"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SkillPerms.CREATE])
async def create_skill(
    workspace: Annotated[str, Path(pattern=ID_PATTERN)],
    body: CreateSkillRequest,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> Skill:
    """Create a Skill. A source FileSet named without a workspace is the skill's own workspace's."""
    # A run names a Skill as `workspace/name`, and a Skill names a FileSet the same way.
    if re.fullmatch(ENTITY_REF_PATTERN, f"{workspace}/{body.name}") is None:
        raise HTTPException(
            status_code=422,
            detail=f"a Skill reference can't name workspace {workspace!r}: a reference holds only letters, digits, "
            "`_`, `-` and `.`",
        )
    source = body.source.in_workspace(workspace)
    skill = Skill(name=body.name, workspace=workspace, description=body.description, source=source)
    return await _create_entity(entity_client, skill, kind="skill", name=body.name, workspace=workspace)


@router.get("/skills", response_model=SkillPage, tags=["Agent Skills"])
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SkillPerms.LIST])
async def list_skills(
    workspace: str,
    page_params: PageParams = Depends(make_page_dep(default_size=20, max_size=100)),
    sort: str = Query(default="-created_at"),
    filter: SkillFilter = Depends(_skill_filter_dep),
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> SkillPage:
    """List Skills in the workspace."""
    return await _list_entities(
        entity_client,
        Skill,
        SkillPage,
        workspace=workspace,
        page=page_params.page,
        page_size=page_params.page_size,
        sort=sort,
        filter=filter,
        kind="skills",
    )


@router.get("/skills/{name}", response_model=Skill, tags=["Agent Skills"])
@scope.read
# A service that submits a run with skills reads them with its own credentials, as it reads a registered agent.
@path_rule(callers=[CallerKind.PRINCIPAL, CallerKind.SERVICE_PRINCIPAL], permissions=[SkillPerms.READ])
async def get_skill(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> Skill:
    """Get a Skill by name."""
    return await _get_entity(entity_client, Skill, name=name, workspace=workspace, kind="skill")


@router.delete("/skills/{name}", status_code=204, tags=["Agent Skills"])
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[SkillPerms.DELETE])
async def delete_skill(
    workspace: str,
    name: str,
    entity_client: NemoEntitiesClient = Depends(get_entity_client),
) -> None:
    """Delete a Skill by name. The files its source names are left as they are."""
    await _delete_entity(entity_client, Skill, name=name, workspace=workspace, kind="skill")
