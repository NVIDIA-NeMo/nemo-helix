# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Route declared workspace calls to a live, registry-owned API. No user credentials leave Helix."""

import asyncio
import re

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from nemo_helix_plugin.authz import AuthzScope, CallerKind, PermissionSet, path_rule, perm
from nemo_helix_plugin.deployable_plugins.declarations import PluginName
from nemo_helix_plugin.deployable_plugins.deployable import ComponentMapping
from nhx.common.auth.dependencies import get_auth_client
from nhx.common.auth.plugin_tokens import mint_plugin_token
from nhx.common.auth.token_resolver import ResolvedTokenKind
from nhx.platform_runner.deployable_plugins.registry import InstallationRegistry
from pydantic import JsonValue

scope = AuthzScope("plugins")
_LIMIT = 4 * 1024 * 1024


class InvokePerms(PermissionSet, namespace="plugins.gateway"):
    READ = perm("Read declared managed plugin endpoints in this workspace")
    WRITE = perm("Call declared write endpoints in this workspace")


def match_target(route: ComponentMapping, path: str) -> str | None:
    template, actual = route.path.split("/"), path.split("/")
    if len(template) != len(actual):
        return None
    bindings = {}
    for part, value in zip(template, actual, strict=True):
        if part.startswith("{"):
            if not re.fullmatch(r"[a-zA-Z0-9@+_~.-]{1,255}", value) or value in {".", ".."}:
                return None
            bindings[part[1:-1]] = value
        elif part != value:
            return None
    return route.upstream.path.format_map(bindings)


async def invoke(
    request: Request, name: str, workspace: str, endpoint: str, registry: InstallationRegistry
) -> Response:
    auth = get_auth_client(request)
    if (
        not auth.auth_enabled
        or auth.config.allow_unsigned_jwt
        or auth.resolved_bearer_token is None
        or auth.resolved_bearer_token.token_kind
        not in {ResolvedTokenKind.OIDC_ACCESS_TOKEN, ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN}
        or not auth.principal.id
        or auth.principal.caller_kind != "principal"
        or auth.principal.on_behalf_of
    ):
        raise HTTPException(403, "A directly authenticated human caller is required")
    if workspace in {"-", "system"}:
        raise HTTPException(403, "A concrete user workspace is required")
    if len(request.scope.get("query_string", b"")) > 16384:
        raise HTTPException(400, "Plugin query too large")
    snapshot, origin = await registry.route(name)
    path = f"/v2/workspaces/{workspace}/{endpoint}"
    for route in snapshot.plugin.endpoints:
        if route.method == request.method and (target := match_target(route, path)) is not None:
            break
    else:
        raise HTTPException(404, "Undeclared plugin endpoint")
    try:
        token = await mint_plugin_token(
            auth.config, name=name, subject=auth.principal.id, workspace=workspace, access=route.access
        )
    except (RuntimeError, ValueError, OSError) as exc:
        raise HTTPException(503, "Plugin signer unavailable") from exc
    headers = {"authorization": "Bearer " + token, "accept": "application/json", "accept-encoding": "identity"}
    try:
        async with asyncio.timeout(30):
            body = bytearray()
            if request.method == "POST":
                if request.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
                    raise HTTPException(415, "Only JSON request bodies are supported")
                async for chunk in request.stream():
                    if len(body) + len(chunk) > _LIMIT:
                        raise HTTPException(413, "Plugin request too large")
                    body.extend(chunk)
                headers["content-type"] = "application/json"
            url = httpx.URL(origin + target).copy_with(query=request.scope["query_string"] or None)
            async with (
                httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=20) as client,
                client.stream(request.method, url, headers=headers, content=bytes(body)) as response,
            ):
                if not response.is_success:
                    raise HTTPException(
                        response.status_code if 400 <= response.status_code < 600 else 502, "Plugin refused the call"
                    )
                if response.status_code == 204:
                    return Response(status_code=204)
                if (
                    response.headers.get("content-type", "").partition(";")[0].lower() != "application/json"
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                ):
                    raise HTTPException(502, "Expected uncompressed JSON from the plugin")
                data = bytearray()
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > _LIMIT:
                        raise HTTPException(502, "Plugin response too large")
                    data.extend(chunk)
                return Response(
                    bytes(data),
                    status_code=response.status_code,
                    media_type="application/json",
                    headers={
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                        "Content-Security-Policy": "default-src 'none'; sandbox",
                    },
                )
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise HTTPException(504, "Plugin call timed out") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Plugin unavailable") from exc


def invocation_router(get_registry) -> APIRouter:
    router = APIRouter()
    path = "/workspaces/{workspace}/calls/{name}/{endpoint:path}"

    @router.get(path, response_model=JsonValue)
    @scope.read
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InvokePerms.READ])
    async def read_plugin(
        request: Request,
        workspace: str,
        name: PluginName,
        endpoint: str,
        registry: InstallationRegistry = Depends(get_registry),
    ) -> Response:
        return await invoke(request, name, workspace, endpoint, registry)

    @router.post(
        path,
        response_model=JsonValue,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"type": "object", "additionalProperties": True}}},
            }
        },
    )
    @scope.write
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InvokePerms.WRITE])
    async def write_plugin(
        request: Request,
        workspace: str,
        name: PluginName,
        endpoint: str,
        registry: InstallationRegistry = Depends(get_registry),
    ) -> Response:
        return await invoke(request, name, workspace, endpoint, registry)

    return router
