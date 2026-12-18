# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypedDict

from fastapi import Depends, Request, params
from fastapi.routing import APIRoute, iter_route_contexts
from starlette.routing import BaseRoute, Match
from starlette.types import Scope

from .dependencies import auth_client_context


class AuthorizationTarget(TypedDict):
    service: str
    entity_type: str


class AuthorizationTargetRoute(APIRoute, ABC):
    @abstractmethod
    def pdp_target(self, path_params: Mapping[str, object]) -> AuthorizationTarget | None:
        """Build the PDP input from the bound route parameters."""


def _match_route(request: Request, scope: Scope) -> tuple[BaseRoute, Scope] | None:
    for context in iter_route_contexts(request.app.routes):
        match, bound_scope = context.matches(scope)
        if match == Match.FULL:
            return context.original_route, bound_scope
    return None


def match_authorization_target(request: Request) -> AuthorizationTarget | None:
    """Read authorization metadata from the first fully matched route."""
    matched = _match_route(request, request.scope)
    if matched is None:
        return None
    route, scope = matched
    return route.pdp_target(scope["path_params"]) if isinstance(route, AuthorizationTargetRoute) else None


@dataclass(frozen=True)
class _WorkspaceScopedAccess:
    workspace_parameter: str

    async def __call__(self) -> None:
        client = auth_client_context.get()
        if client is not None:
            client.scoped_workspace_id()


def workspace_scoped_access(*, workspace_parameter: str = "workspace") -> params.Depends:
    """Allow workspace-restricted access keys on this operation."""
    return Depends(_WorkspaceScopedAccess(workspace_parameter))


def match_workspace_scoped_route(request: Request) -> str | None:
    """Read the opted-in operation's workspace from FastAPI's bound route parameters."""
    matched = _match_route(request, request.scope)
    path = request.scope["path"]
    if matched is None and path.endswith("/") and request.app.router.redirect_slashes:
        # FastAPI redirects this spelling to the registered operation.
        matched = _match_route(request, {**request.scope, "path": path[:-1]})
    if matched is None:
        return None
    route, scope = matched
    if not isinstance(route, APIRoute):
        return None
    access = next(
        (
            dependency.dependency
            for dependency in route.dependencies
            if isinstance(dependency.dependency, _WorkspaceScopedAccess)
        ),
        None,
    )
    if access is None:
        return None
    params = scope["path_params"]
    workspace = params.get(access.workspace_parameter)
    if not isinstance(workspace, str) or workspace in {"", "-", ".", ".."} or "" in params.values():
        return None
    return workspace
