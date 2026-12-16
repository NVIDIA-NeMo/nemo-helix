# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Entity-backed community registry and local Docker data plane."""

import asyncio
import json
import logging
import os
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException
from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.client.errors import NemoClientError, NotFoundError
from nemo_helix_plugin.community_plugins.assets import MAX_BUNDLE_BYTES, AssetStore
from nemo_helix_plugin.community_plugins.deployable import (
    BootSource,
    BuildSource,
    ComponentBundle,
    DeploymentManifest,
    EnvSetting,
    ImageSource,
    review_manifest,
)
from nemo_helix_plugin.community_plugins.invocation import SUPPORTED_CALLBACK_PERMISSIONS
from nemo_helix_plugin.community_plugins.registry import ExternalPlugin
from nemo_helix_plugin.community_plugins.types import (
    InstalledImagePlugin,
    InstalledPlugins,
    PluginManifest,
    PluginTaskRunRequest,
    PluginTaskRunResponse,
)
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nemo_helix_plugin.entities import EntityStoreError
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityConflictError, NemoEntityNotFoundError
from nemo_helix_plugin.iam.client import AsyncIAMClient
from nhx.common.auth.access_keys import access_key_jwks_uri, get_platform_signing_key
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import get_auth_config, get_platform_config
from nhx.platform_runner.community_plugins.build_source import resolve_build
from nhx.platform_runner.community_plugins.callback_bindings import sync_callback_bindings
from nhx.platform_runner.community_plugins.image_deployment import KubernetesPlacement, validate_components
from nhx.platform_runner.community_plugins.image_lifecycle import ComponentResources, ResourceCollision
from nhx.platform_runner.community_plugins.registration import (
    PluginInstallation,
    reconcile_registration,
    set_desired_state,
)
from nhx.platform_runner.community_plugins.task_runs import MAX_RETAINED_RUNS, TaskRun, deployment_name

logger = logging.getLogger(__name__)
Snapshot = PluginManifest | DeploymentManifest[EnvSetting]


@asynccontextmanager
async def registry_clients() -> AsyncGenerator[tuple[NemoEntitiesClient, AsyncDeploymentsClient]]:
    async with get_async_nemo_client(as_service="plugins", internal=True, retry=None) as client:
        try:
            yield (
                NemoEntitiesClient(AsyncEntitiesClient.from_client(client)),
                AsyncDeploymentsClient.from_client(client),
            )
        except (EntityStoreError, NemoClientError) as exc:
            raise HTTPException(503, "Plugin registry or deployments service is unavailable") from exc


def check_executor(executor: str | None = None) -> KubernetesPlacement | None:
    auth = get_auth_config()
    if auth.enabled:
        if (
            not auth.oidc.enabled
            or not auth.oidc.workload
            or auth.allow_unsigned_jwt
            or auth.policy_decision_point_provider != "embedded"
        ):
            raise HTTPException(
                501, "Authenticated plugin deployments require signed workload token exchange and the embedded PDP"
            )
        origin = urlsplit(get_platform_config().effective_advertised_base_url)
        if origin.scheme != "https" or origin.hostname in {"localhost", "127.0.0.1", "::1"}:
            raise HTTPException(
                501, "Authenticated plugin deployments require a workload-reachable HTTPS platform.advertised_base_url"
            )
    try:
        from nemo_deployments_plugin.config import DeploymentsConfig
    except ModuleNotFoundError as exc:
        raise HTTPException(501, "Image plugin installation requires the deployments plugin") from exc

    config = DeploymentsConfig.get()
    name = executor or config.default_executor
    entry = next((e for e in config.executors if e.name == name), None)
    if entry and entry.backend == "docker":
        return None
    if entry and entry.backend == "k8s" and auth.enabled:
        namespace = entry.config.get("default_namespace")
        if (
            not isinstance(namespace, str)
            or namespace in {"default", os.getenv("POD_NAMESPACE")}
            or namespace.startswith("kube-")
        ):
            raise HTTPException(501, "Configure a dedicated Kubernetes workload namespace on the plugin executor")
        return KubernetesPlacement(executor=entry.name, namespace=namespace)
    raise HTTPException(501, "Image plugin installation requires Docker or an authenticated Kubernetes executor")


async def live_base(record: PluginInstallation, deployments_client: AsyncDeploymentsClient) -> str:
    from nemo_deployments_plugin.endpoint_transport import endpoint_transport

    name = f"plugin-{record.name}-api"
    try:
        dep = (await deployments_client.get_deployment(name=name, workspace=SYSTEM_WORKSPACE)).data()
    except NotFoundError as exc:
        raise HTTPException(503, "Plugin API deployment is not ready") from exc
    if (
        not record.resources.deployment_id
        or dep.id != record.resources.deployment_id
        or dep.deployment_config != name
        or dep.status != "READY"
        or dep.desired_state != "READY"
        or len(dep.endpoints) != 1
    ):
        raise HTTPException(503, "Plugin API deployment is not ready")
    if record.authenticated_workload != get_auth_config().enabled:
        raise HTTPException(503, "Plugin authentication mode changed; reinstall under the intended mode")
    if record.kubernetes and dep.executor != record.kubernetes.executor:
        raise HTTPException(503, "Plugin deployment moved executors")
    if check_executor(dep.executor) != record.kubernetes:
        raise HTTPException(503, "Plugin executor placement changed; reinstall the plugin")
    endpoint = dep.endpoints[0]
    if record.kubernetes:
        from nemo_deployments_plugin.backends.labels import k8s_deployment_resource_name

        api = record.snapshot.plugin.components.api if isinstance(record.snapshot, DeploymentManifest) else None
        if not api:
            raise HTTPException(503, "Missing plugin API")
        service = k8s_deployment_resource_name(SYSTEM_WORKSPACE, name)
        expected = f"http://{service}.{record.kubernetes.namespace}.svc.cluster.local:{api.port}"
        if endpoint.protocol != "http" or endpoint.url != expected:
            raise HTTPException(503, "Unexpected Kubernetes plugin Service endpoint")
        return expected
    parsed = urlsplit(endpoint.url)
    # The local Docker executor publishes one loopback host port. A manifest
    # cannot supply this origin. Other transports require their own validation.
    if (
        endpoint.protocol != "http"
        or parsed.scheme != "http"
        or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
        or not parsed.port
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise HTTPException(503, "Unexpected Docker plugin endpoint")
    base, headers = endpoint_transport(dep.executor).target(endpoint.url)
    if headers or base != endpoint.url:
        raise HTTPException(503, "Unsupported local plugin endpoint transport")
    return base.rstrip("/")


def public_registration(record: PluginInstallation) -> ExternalPlugin | InstalledImagePlugin:
    if isinstance(record.snapshot, PluginManifest):
        return record.snapshot.plugin.model_copy(update={"enabled": record.allows_traffic})
    manifest, _ = review_manifest(record.snapshot)
    plugin = manifest.plugin
    return InstalledImagePlugin(
        **plugin.model_dump(by_alias=True),
        enabled=record.desired == "enabled" and not record.legacy_sidecar,
        status="stopping" if record.legacy_sidecar and record.desired == "enabled" else record.phase,
        manifest_sha256=record.consent_sha256,
        bundle_url=f"/plugin-ui/{record.name}/{plugin.bundle.revision}/index.js"
        if record.allows_traffic and plugin.bundle
        else None,
    )


async def records(client: NemoEntitiesClient) -> AsyncIterator[PluginInstallation]:
    page = 1
    while True:
        result = await client.list(
            PluginInstallation, workspace=SYSTEM_WORKSPACE, page=page, page_size=100, sort="name"
        )
        for record in result.data:
            yield record
        if page >= result.pagination.total_pages:
            break
        page += 1


class CommunityRuntime:
    def __init__(self, assets: AssetStore, download: Callable[[str, int], Awaitable[bytes]]) -> None:
        self.assets = assets
        self.download = download
        self.wake = asyncio.Event()

    async def installed(self) -> InstalledPlugins:
        async with registry_clients() as (client, _):
            return InstalledPlugins(
                plugins=tuple([public_registration(r) async for r in records(client) if r.desired != "removed"])
            )

    async def lookup(self, name: str) -> tuple[PluginInstallation, str | None]:
        async with registry_clients() as (client, deployments_client):
            try:
                record = await client.get(PluginInstallation, workspace=SYSTEM_WORKSPACE, name=name)
            except NemoEntityNotFoundError as exc:
                raise HTTPException(404, "Plugin is not installed") from exc
            if isinstance(record.snapshot, DeploymentManifest) and record.snapshot.plugin.components.api is None:
                raise HTTPException(404, "Plugin does not expose an API")
            if record.legacy_sidecar:
                raise HTTPException(503, "Legacy sidecar installation requires uninstall and reinstall")
            if record.desired != "enabled":
                raise HTTPException(404, "Plugin is not enabled")
            if not record.allows_traffic:
                raise HTTPException(503, f"Plugin is not ready ({record.phase})")
            return record, None if isinstance(record.snapshot, PluginManifest) else await live_base(
                record, deployments_client
            )

    async def _check_plugin_signer(self) -> None:
        config = get_auth_config()
        try:
            signer = await get_platform_signing_key(config)
        except (RuntimeError, ValueError, OSError) as exc:
            raise HTTPException(
                503, "Image plugin deployment requires an RSA signing key at auth.token_signing.private_key_file"
            ) from exc
        # Avoid reporting a successful install when the Auth service isn't running,
        # has an empty JWKS, or is serving a different key under the same kid.
        try:
            document = json.loads(await self.download(access_key_jwks_uri(config), 65536))
        except (HTTPException, ValueError) as exc:
            raise HTTPException(
                503, "Plugin JWKS unavailable; start the Auth service with the platform signing key"
            ) from exc
        keys = document.get("keys") if isinstance(document, dict) else None
        matches = (
            [k for k in keys if isinstance(k, dict) and k.get("kid") == signer.kid] if isinstance(keys, list) else []
        )
        if len(matches) != 1 or any(
            matches[0].get(field) != signer.public_jwk[field] for field in ("kty", "alg", "use", "n", "e")
        ):
            raise HTTPException(503, "Auth JWKS does not advertise the gateway signing key")

    async def install(self, snapshot: Snapshot, digest: str, admin: str) -> None:
        authenticated = isinstance(snapshot, DeploymentManifest) and get_auth_config().enabled
        active = not isinstance(snapshot, PluginManifest) or snapshot.plugin.enabled
        record = PluginInstallation(
            name=snapshot.plugin.name,
            workspace=SYSTEM_WORKSPACE,
            snapshot=snapshot,
            approved_by=admin,
            consent_sha256=digest,
            authenticated_workload=authenticated,
            invocation_callbacks=authenticated
            and isinstance(snapshot, DeploymentManifest)
            and snapshot.plugin.components.api is not None,
            desired="enabled" if active else "disabled",
            phase=("ready" if active else "disabled") if isinstance(snapshot, PluginManifest) else "pending",
        )
        if isinstance(snapshot, DeploymentManifest):
            if set(snapshot.plugin.permissions) - SUPPORTED_CALLBACK_PERMISSIONS:
                raise HTTPException(
                    422, "The invocation broker currently supports only Intake spans and workspace reads"
                )
            record.kubernetes = check_executor()
            try:
                validate_components(
                    snapshot, record.resources.installation_id if authenticated else None, record.kubernetes
                )
                api = snapshot.plugin.components.api
                if api and isinstance(api.source, BootSource):
                    runtime_image = get_platform_config().plugin_wheel_runtime_image
                    if not runtime_image:
                        raise ValueError(
                            "Configure platform.plugin_wheel_runtime_image with a digest-pinned wheel runtime"
                        )
                    record.resolved_image = ImageSource(image=runtime_image)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            if api:
                await self._check_plugin_signer()
        elif snapshot.plugin.bundle is not None:
            bundle = snapshot.plugin.bundle
            data = await self.download(bundle.url, MAX_BUNDLE_BYTES)
            try:
                await asyncio.to_thread(self.assets.put_bundle, bundle, data)
            except ValueError as exc:
                raise HTTPException(422, "Plugin bundle failed hash verification") from exc
        async with registry_clients() as (client, _):
            try:
                await client.create(record)
            except NemoEntityConflictError as exc:
                raise HTTPException(409, "Plugin already installed; uninstall before replacing it") from exc
        self.wake.set()

    async def run_task(self, name: str, body: PluginTaskRunRequest, admin: str) -> PluginTaskRunResponse:
        task = body.task
        async with registry_clients() as (client, _):
            try:
                record = await client.get(PluginInstallation, name=name, workspace=SYSTEM_WORKSPACE)
            except NemoEntityNotFoundError as exc:
                raise HTTPException(404, "Plugin is not installed") from exc
            if not isinstance(record.snapshot, DeploymentManifest) or task not in {
                item.name for item in record.snapshot.plugin.components.tasks
            }:
                raise HTTPException(404, "Task is not registered")
            if (
                not record.allows_traffic
                or record.consent_sha256 != body.manifest_sha256
                or record.authenticated_workload != get_auth_config().enabled
            ):
                raise HTTPException(409, "Task requires the ready installation and its current consent digest")
            check_executor()
            installation = record.resources.installation_id
            existing = record.task_runs.get(body.run_id)
            if existing:
                if existing.task != task or existing.retiring:
                    raise HTTPException(409, "Run ID is already in use")
            else:
                if len(record.task_runs) >= MAX_RETAINED_RUNS:
                    raise HTTPException(409, "Run limit reached; disable the plugin to clear retained runs")
                record.task_runs[body.run_id] = TaskRun(
                    task=task, requested_by=admin, resources=ComponentResources(installation_id=installation)
                )
                try:
                    await client.update(record)
                except NemoEntityConflictError as exc:
                    raise HTTPException(409, "Installation changed; retry with the same run ID") from exc
            self.wake.set()
            return PluginTaskRunResponse(run_id=body.run_id, deployment=deployment_name(installation, body.run_id))

    async def change(self, name: str, desired: Literal["enabled", "disabled", "removed"]) -> None:
        async with registry_clients() as (client, deployments_client):
            try:
                # Commit intent first: a slow probe or artifact download must not hold routes open.
                record = await set_desired_state(client, name, desired)
                if isinstance(record.snapshot, PluginManifest):
                    try:
                        await reconcile_registration(client, deployments_client, name)
                    except NemoEntityNotFoundError:
                        if desired != "removed":
                            raise
            except NemoEntityNotFoundError as exc:
                raise HTTPException(404, "Plugin is not installed") from exc
            except (ValueError, NemoEntityConflictError) as exc:
                raise HTTPException(409, "Plugin state changed; refresh and retry") from exc
        self.wake.set()

    async def _advance(
        self, client: NemoEntitiesClient, deployments_client: AsyncDeploymentsClient, record: PluginInstallation
    ) -> None:
        async def resolve_source(current: PluginInstallation, source: BuildSource) -> ImageSource | None:
            async with get_async_nemo_client(
                as_service="plugins",
                internal=True,
                retry=None,
                on_behalf_of=current.approved_by if current.authenticated_workload else None,
            ) as builder_client:
                try:
                    return await resolve_build(builder_client, source, current.resources.installation_id, self.download)
                except NemoClientError as exc:
                    raise HTTPException(
                        503, "Plugin build requires a working builder and authorized build profiles"
                    ) from exc

        async def verify_bundle(current: PluginInstallation) -> None:
            bundle = current.snapshot.plugin.bundle
            if not bundle:
                return
            # Serving rehashes the bytes. Do not reread every ready bundle on every controller tick.
            if current.phase == "ready" and (self.assets.root / f"{bundle.sha256}.js").is_file():
                return
            try:
                await asyncio.to_thread(self.assets.read_bundle, bundle, "index.js")
                return
            except (FileNotFoundError, ValueError):
                pass
            url = (
                await live_base(current, deployments_client) + bundle.path
                if isinstance(bundle, ComponentBundle)
                else bundle.url
            )
            await asyncio.to_thread(self.assets.put_bundle, bundle, await self.download(url, MAX_BUNDLE_BYTES))

        try:
            if record.legacy_sidecar and record.desired == "enabled":
                await set_desired_state(client, record.name, "disabled")
            elif isinstance(record.snapshot, DeploymentManifest) and record.desired == "enabled":
                if record.authenticated_workload != get_auth_config().enabled:
                    raise ValueError("Plugin authentication mode changed; reinstall under the intended mode")
                placement = check_executor(record.kubernetes.executor) if record.kubernetes else check_executor()
                if placement != record.kubernetes:
                    raise ValueError("Plugin executor placement changed; reinstall the plugin")
            await reconcile_registration(
                client,
                deployments_client,
                record.name,
                resolve_source=resolve_source,
                verify_ready=verify_bundle,
                sync_bindings=lambda current: sync_callback_bindings(
                    AsyncIAMClient.from_client(deployments_client), current
                ),
            )
        except (ResourceCollision, ValueError, HTTPException):
            if record.phase != "failed":
                record.phase = "failed"
                await client.update(record)
            logger.warning("Could not reconcile plugin %s", record.name)

    async def run(self) -> None:
        while True:
            self.wake.clear()
            try:
                async with registry_clients() as (client, deployments_client):
                    async for record in records(client):
                        try:
                            await self._advance(client, deployments_client, record)
                        except (NemoEntityConflictError, NemoEntityNotFoundError):
                            continue
                        except (EntityStoreError, NemoClientError, OSError):
                            logger.warning("Plugin %s reconciliation deferred", record.name)
            except (EntityStoreError, NemoClientError, HTTPException, ValueError):
                logger.debug("Plugin reconciliation deferred; registry or deployments unavailable")
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=2)
            except TimeoutError:
                pass
