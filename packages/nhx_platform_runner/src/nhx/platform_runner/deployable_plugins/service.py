# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Platform-wide, direct-human-admin management routes. Registration does not start a deployment."""

from collections.abc import AsyncIterator
from typing import ClassVar

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from nemo_helix_plugin.authz import AuthzScope, CallerKind, PermissionSet, path_rule, perm
from nemo_helix_plugin.client.errors import NemoClientError
from nemo_helix_plugin.deployable_plugins.declarations import PluginName
from nemo_helix_plugin.deployable_plugins.management import (
    EnableRequest,
    InstallationView,
    InstallRequest,
    ManifestReview,
    ManifestSource,
)
from nemo_helix_plugin.deployable_plugins.manifest import parse_manifest, review_manifest
from nemo_helix_plugin.entities import EntityStoreError
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityConflictError, NemoEntityNotFoundError
from nemo_helix_plugin.service import NemoService, RouterSpec
from nhx.common.auth.dependencies import get_auth_client
from nhx.common.auth.token_resolver import ResolvedTokenKind
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.entities.constants import SYSTEM_WORKSPACE
from nhx.platform_runner.deployable_plugins.publisher import fetch_manifest
from nhx.platform_runner.deployable_plugins.registry import ConsentMismatch, InstallationRegistry

scope = AuthzScope("plugins")


class InstallationPerms(PermissionSet, namespace="plugins.installations"):
    ADMIN = perm("Review and manage platform-wide deployable plugin registrations")


async def require_admin(request: Request) -> str:
    client = get_auth_client(request)
    token = client.resolved_bearer_token
    origin = request.headers.get("origin")
    if origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Plugin administration requires a same-origin request")
    if (
        client.auth_enabled
        and not client.config.allow_unsigned_jwt
        and client.config.oidc.workload is not None
        and token is not None
        and token.token_kind in {ResolvedTokenKind.OIDC_ACCESS_TOKEN, ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN}
        and token.claims.actor is None
        and client.principal.caller_kind == "principal"
        and not client.principal.on_behalf_of
        and await client.has_role(SYSTEM_WORKSPACE, "HelixAdmin")
    ):
        return client.principal.id
    raise HTTPException(403, "A directly authenticated human HelixAdmin and workload authentication are required")


async def get_registry() -> AsyncIterator[InstallationRegistry]:
    # Do not forward the human's token or delegate their authority to the raw store.
    async with get_async_nemo_client(as_service="plugins", internal=True, retry=None) as client:
        try:
            yield InstallationRegistry(NemoEntitiesClient(AsyncEntitiesClient.from_client(client)))
        except NemoEntityNotFoundError as exc:
            raise HTTPException(404, "Plugin is not registered") from exc
        except NemoEntityConflictError as exc:
            raise HTTPException(409, "Registration or manifest changed; review before retrying") from exc
        except (EntityStoreError, NemoClientError) as exc:
            raise HTTPException(503, "Plugin registry unavailable") from exc


router = APIRouter(dependencies=[Depends(require_admin)])


@router.post("/preview", response_model=ManifestReview)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InstallationPerms.ADMIN])
async def preview_manifest(body: ManifestSource) -> ManifestReview:
    document = await fetch_manifest(body)
    try:
        preview, digest = review_manifest(parse_manifest(document))
    except ValueError:
        raise HTTPException(422, "Invalid deployable plugin manifest") from None
    return ManifestReview(manifest=preview, manifest_sha256=digest)


@router.post("/installations", response_model=InstallationView, status_code=201)
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InstallationPerms.ADMIN])
async def install_plugin(
    body: InstallRequest, admin: str = Depends(require_admin), registry: InstallationRegistry = Depends(get_registry)
) -> InstallationView:
    if not body.consent:
        raise HTTPException(422, "Explicit consent is required")
    document = await fetch_manifest(body)
    try:
        return await registry.register(document, approved_sha256=body.manifest_sha256, approved_by=admin)
    except ConsentMismatch as exc:
        raise HTTPException(409, "Manifest changed since preview; review again") from exc
    except ValueError:
        raise HTTPException(422, "Invalid or unsupported installation (UI deployment is not supported)") from None


@router.get("/installations/{name}", response_model=InstallationView)
@scope.read
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InstallationPerms.ADMIN])
async def get_installation(
    name: PluginName, registry: InstallationRegistry = Depends(get_registry)
) -> InstallationView:
    return await registry.get(name)


@router.patch("/installations/{name}", response_model=InstallationView)
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InstallationPerms.ADMIN])
async def set_plugin_enabled(
    name: PluginName, body: EnableRequest, registry: InstallationRegistry = Depends(get_registry)
) -> InstallationView:
    try:
        return await registry.set_enabled(name, body.enabled, body.if_revision)
    except ConsentMismatch as exc:
        raise HTTPException(409, str(exc)) from exc


@router.delete("/installations/{name}", status_code=204)
@scope.write
@path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InstallationPerms.ADMIN])
async def uninstall_plugin(
    name: PluginName, if_revision: str, registry: InstallationRegistry = Depends(get_registry)
) -> Response:
    try:
        await registry.remove(name, if_revision)
    except ConsentMismatch as exc:
        raise HTTPException(409, str(exc)) from exc
    return Response(status_code=204)


class PluginsService(NemoService):
    name: ClassVar[str] = "plugins"
    dependencies: ClassVar[list[str]] = ["entities", "auth"]

    def get_routers(self) -> list[RouterSpec]:
        return [
            RouterSpec(
                router,
                tag="Plugin Installations",
                prefix="/v2",
                description="Review and manage deployable plugin metadata; no workloads are launched.",
            )
        ]
