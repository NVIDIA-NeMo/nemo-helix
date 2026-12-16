# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Invocation-local callback broker. No principal headers, service identity or arbitrary URL forwarding."""

import asyncio
import hashlib
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from nemo_helix_plugin.authz import AuthzScope, CallerKind, PermissionSet, path_rule, perm
from nemo_helix_plugin.client.auth import StaticToken
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NemoClientError, NemoHTTPError
from nemo_helix_plugin.community_plugins.deployable import DeploymentManifest
from nemo_helix_plugin.community_plugins.invocation import CAPABILITY_PREFIX, INTAKE_CALLBACK_PERMISSIONS
from nemo_helix_plugin.community_plugins.token_contract import PLUGIN_TOKEN_TTL
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.intake.types import DirectSpansIngestRequest, ListSpanGroupsQueryParams, ListSpansQueryParams
from nhx.common.platform_endpoint import require_authorization_header_endpoint, resolve_platform_endpoint
from nhx.platform_runner.community_plugins.callback_relay import CallbackRelay, capability
from nhx.platform_runner.community_plugins.runtime import CommunityRuntime
from pydantic import ValidationError
from starlette.responses import Response

scope = AuthzScope("plugins")


class InvocationPerms(PermissionSet, namespace="plugins.invocations"):
    CALLBACK = perm("Redeem a live invocation capability; the downstream service authorizes the original user")


@dataclass(frozen=True)
class Invocation:
    plugin: str
    generation: UUID
    digest: str
    workspace: str
    subject: str
    access: Literal["read", "write"]
    bearer: str = field(repr=False)


@dataclass
class _Ticket:
    context: Invocation
    expires: float
    remaining: int = 32


class InvocationBroker:
    def __init__(self, relay: CallbackRelay | None = None) -> None:
        self.relay = relay
        self._active: dict[bytes, _Ticket] = {}

    @contextmanager
    def open(self, invocation: Invocation) -> Generator[str]:
        if len(self._active) >= 1024:
            raise HTTPException(503, "Too many active plugin invocations")
        nonce = secrets.token_urlsafe(32)
        token = (
            self.relay.mint(nonce, invocation.plugin, invocation.workspace, invocation.access)
            if self.relay
            else CAPABILITY_PREFIX + nonce
        )
        key = hashlib.sha256(token.encode()).digest()
        self._active[key] = _Ticket(invocation, monotonic() + PLUGIN_TOKEN_TTL)
        try:
            yield token
        finally:
            self._active.pop(key, None)

    def resolve(self, request: Request, name: str, workspace: str, *, consume: bool = False) -> Invocation:
        entry = self._active.get(hashlib.sha256(capability(request).encode()).digest())
        if entry is None or monotonic() >= entry.expires:
            raise HTTPException(401, "A live plugin invocation is required")
        invocation = entry.context
        if (
            invocation.plugin != name
            or invocation.workspace != workspace
            or (request.method == "POST" and invocation.access != "write")
        ):
            raise HTTPException(403, "Callback is outside the invocation scope")
        if consume:
            if entry.remaining == 0:
                raise HTTPException(429, "Invocation callback limit reached")
            entry.remaining -= 1
        return invocation

    async def dispatch(
        self,
        runtime: CommunityRuntime,
        request: Request,
        name: str,
        workspace: str,
        operation: Literal["list", "groups", "ingest"],
    ) -> Response:
        if self.relay is not None:
            token = capability(request)
            owner = self.relay.owner(token, name, workspace, request.method)
            if owner != self.relay.config.worker_id:
                return await self.relay.forward(request, owner, token, name, workspace, operation)
        invocation = self.resolve(request, name, workspace, consume=True)
        ingest = None
        if operation == "ingest":
            if request.query_params:
                raise HTTPException(400, "Unexpected ingest parameters")
            body = bytearray()
            try:
                async with asyncio.timeout(PLUGIN_TOKEN_TTL):
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > 16 * 1024 * 1024:
                            raise HTTPException(413, "Callback payload too large")
                        body.extend(chunk)
                ingest = DirectSpansIngestRequest.model_validate_json(body)
            except TimeoutError as exc:
                raise HTTPException(408, "Callback payload timed out") from exc
            except ValidationError as exc:
                raise HTTPException(422, "Invalid callback payload") from exc
        record, _ = await runtime.lookup(name)
        if (
            not isinstance(record.snapshot, DeploymentManifest)
            or not record.allows_traffic
            or not record.invocation_callbacks
            or record.resources.installation_id != invocation.generation
            or record.consent_sha256 != invocation.digest
        ):
            raise HTTPException(403, "Plugin installation changed")
        plugin = record.snapshot.plugin
        permission = INTAKE_CALLBACK_PERMISSIONS[operation]
        if workspace not in plugin.callback_workspaces or not {permission, "workspaces.read"}.issubset(
            plugin.permissions
        ):
            raise HTTPException(403, "Callback not approved by the plugin manifest")
        # Use the original, authenticated bearer ONLY against the operator's
        # platform endpoints. Intake and its workspace check re-evaluate it on
        # every call (including its scopes and any intervening IAM revocation).
        endpoint = resolve_platform_endpoint()
        require_authorization_header_endpoint(endpoint, purpose="invocation callback")
        async with AsyncNemoClient(
            base_url=endpoint.connect_base_url,
            auth=StaticToken(invocation.bearer),
            http_client=endpoint.async_sdk_http_client(timeout=15, follow_redirects=False),
            owns_http_client=True,
            retry=None,
        ) as client:
            intake = AsyncIntakeClient.from_client(client)
            params = request.query_params
            try:
                if ingest is not None:
                    self.resolve(request, name, workspace)
                    result = await intake.create_spans(workspace=workspace, body=ingest)
                else:
                    if set(params) - (
                        {"page", "page_size", "sort", "filter"} | ({"by"} if operation == "groups" else set())
                    ):
                        raise HTTPException(400, "Unexpected callback query parameter")
                    page, size = int(params.get("page", "1")), int(params.get("page_size", "20"))
                    if page < 1 or not 1 <= size <= 1000:
                        raise ValueError("Invalid pagination")
                    query: ListSpansQueryParams = {"page": page, "page_size": size}
                    groups: ListSpanGroupsQueryParams = {
                        "page": page,
                        "page_size": size,
                        "by": params.get("by", "project"),
                    }
                    if "sort" in params:
                        query["sort"] = groups["sort"] = params["sort"]
                    if "filter" in params:
                        query["filter"] = groups["filter"] = params["filter"]
                    self.resolve(request, name, workspace)
                    if operation == "list":
                        result = await intake.list_spans(workspace=workspace, query_params=query)
                    else:
                        result = await intake.list_span_groups(workspace=workspace, query_params=groups)
            except (ValueError, ValidationError) as exc:
                raise HTTPException(422, "Invalid callback payload") from exc
            except NemoHTTPError as exc:
                raise HTTPException(
                    exc.status_code if 400 <= exc.status_code < 600 else 502, "Intake refused the callback"
                ) from exc
            except NemoClientError as exc:
                raise HTTPException(503, "Intake unavailable") from exc
        if not result.http_response.is_success:
            status = result.http_response.status_code
            raise HTTPException(status if 400 <= status < 600 else 502, "Intake refused the callback")
        if len(result.http_response.content) > 16 * 1024 * 1024:
            raise HTTPException(502, "Callback result is too large")
        return Response(
            result.http_response.content,
            status_code=result.http_response.status_code,
            media_type="application/json",
            headers={"cache-control": "no-store"},
        )


def callback_router(broker: InvocationBroker, runtime: CommunityRuntime) -> APIRouter:
    router = APIRouter(prefix="/-/callbacks/{name}/apis/intake/v2/workspaces/{workspace}")

    @router.get(
        "/spans",
        operation_id="plugin_invocation_list_spans",
        description="List spans using a live invocation capability. Accepts Intake page, page_size, sort and filter parameters; not a platform-bearer endpoint.",
    )
    @scope.read
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InvocationPerms.CALLBACK])
    async def list_spans(request: Request, name: str, workspace: str) -> Response:
        return await broker.dispatch(runtime, request, name, workspace, "list")

    @router.get(
        "/spans/groups",
        operation_id="plugin_invocation_list_span_groups",
        description="Group spans for the invoking user and workspace. Requires a live invocation capability and the manifest's intake.spans.read permission.",
    )
    @scope.read
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InvocationPerms.CALLBACK])
    async def groups(request: Request, name: str, workspace: str) -> Response:
        return await broker.dispatch(runtime, request, name, workspace, "groups")

    @router.post(
        "/ingest/spans",
        operation_id="plugin_invocation_ingest_spans",
        description="Ingest a DirectSpansIngestRequest for the invoking user. Requires a write invocation and the manifest's intake.ingest.create permission.",
    )
    @scope.write
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InvocationPerms.CALLBACK])
    async def ingest(request: Request, name: str, workspace: str) -> Response:
        return await broker.dispatch(runtime, request, name, workspace, "ingest")

    return router
