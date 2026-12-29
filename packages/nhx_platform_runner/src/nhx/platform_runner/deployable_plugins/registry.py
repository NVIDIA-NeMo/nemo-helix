# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Private, metadata-only registry. No artifact downloads, execution or platform grants.

The management layer must authenticate a human admin, re-fetch the document and
pass their identity separately from publisher input. Its Entities client acts as
service:plugins directly, never on behalf of the admin.
"""

import logging
from typing import Self

from fastapi import HTTPException
from nemo_helix_plugin.client.errors import NemoClientError, NotFoundError
from nemo_helix_plugin.deployable_plugins.deployable import DeploymentManifest, EnvSetting
from nemo_helix_plugin.deployable_plugins.management import InstallationView
from nemo_helix_plugin.deployable_plugins.manifest import parse_manifest, review_manifest
from nemo_helix_plugin.deployable_plugins.workload import api_name
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nemo_helix_plugin.entities import EntityStoreError
from nemo_helix_plugin.entity import NemoEntity
from nemo_helix_plugin.entity_client import NemoEntitiesClient
from nhx.common.entities.constants import PLUGIN_INSTALLATION_ENTITY_TYPE, SYSTEM_WORKSPACE
from nhx.platform_runner.deployable_plugins.docker_api import (
    Rollout,
    approve_rollout,
    config_request,
    ready_origin,
    reconcile,
    verify_config,
)
from pydantic import ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)


class ConsentMismatch(ValueError):
    """The fetched document is not the snapshot the operator reviewed."""


class _Installation(NemoEntity, entity_type=PLUGIN_INSTALLATION_ENTITY_TYPE):
    model_config = ConfigDict(hide_input_in_errors=True)

    snapshot: DeploymentManifest[EnvSetting] = Field(repr=False)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    approved_by: str = Field(min_length=1)
    enabled: bool = Field(strict=True)
    rollout: Rollout | None = None
    removing: bool = False
    stop_requested: bool = False

    @model_validator(mode="after")
    def check_snapshot(self) -> Self:
        if self.workspace != SYSTEM_WORKSPACE or self.name != self.snapshot.plugin.name:
            raise ValueError("Installation must match its manifest name in the system workspace")
        if self.manifest_sha256 != review_manifest(self.snapshot)[1]:
            raise ValueError("Installation does not match the approved manifest digest")
        return self

    @property
    def revision(self) -> str:
        return f"{self.id}:{self.db_version}"

    def require_revision(self, expected: str) -> None:
        if expected != self.revision:
            raise ConsentMismatch("Installation changed; inspect the current revision")

    def view(self) -> InstallationView:
        preview, digest = review_manifest(self.snapshot)
        return InstallationView(
            revision=self.revision,
            manifest=preview,
            manifest_sha256=digest,
            enabled=self.enabled,
            workload_status=self.rollout.phase if self.rollout and self.rollout.phase != "removed" else "registered",
        )


class InstallationRegistry:
    def __init__(
        self, entities_client: NemoEntitiesClient, deployments_client: AsyncDeploymentsClient | None = None
    ) -> None:
        self._client = entities_client
        self._deployments = deployments_client

    async def register(
        self, document: bytes, *, approved_sha256: str, approved_by: str, deploy: bool = False
    ) -> InstallationView:
        try:
            manifest = parse_manifest(document)
        except ValueError:
            # A Pydantic error can include publisher-supplied literal env values.
            raise ValueError("Invalid deployable plugin manifest") from None
        if approved_sha256 != review_manifest(manifest)[1]:
            raise ConsentMismatch("Manifest digest changed since review")
        if manifest.plugin.bundle or manifest.plugin.navigation:
            raise ValueError("Installing a plugin with a UI is not supported yet")
        record = _Installation(
            name=manifest.plugin.name,
            workspace=SYSTEM_WORKSPACE,
            snapshot=manifest,
            manifest_sha256=approved_sha256,
            approved_by=approved_by,
            enabled=True,
            rollout=await approve_rollout(manifest) if deploy else None,
        )
        # Create, not upsert: replacing code or changing consent requires a fresh installation.
        return (await self._client.create(record)).view()

    async def _get(self, name: str) -> _Installation:
        if "/" in name:  # EntityClient otherwise interprets this as a workspace-qualified lookup.
            raise ValueError("Expected an unqualified plugin name")
        return await self._client.get(_Installation, name=name, workspace=SYSTEM_WORKSPACE)

    async def get(self, name: str) -> InstallationView:
        return (await self._get(name)).view()

    async def set_enabled(self, name: str, enabled: bool, if_revision: str) -> InstallationView:
        record = await self._get(name)
        record.require_revision(if_revision)
        if record.removing:
            raise ConsentMismatch("Installation is being removed")
        if record.enabled != enabled:
            record.enabled = enabled
            if record.rollout:
                record.stop_requested |= not enabled
                record.rollout = record.rollout.model_copy(update={"phase": "pending" if enabled else "stopping"})
            record = await self._client.update(record)  # compares the fetched db_version
        return record.view()

    async def remove(self, name: str, if_revision: str) -> None:
        record = await self._get(name)
        record.require_revision(if_revision)
        if record.rollout:
            record.enabled = False
            record.removing = True
            record.rollout = record.rollout.model_copy(update={"phase": "stopping"})
            await self._client.update(record)
        else:
            await self._client.delete_by_id(_Installation, record.id, expected_db_version=record.db_version)

    async def route(self, name: str) -> tuple[DeploymentManifest[EnvSetting], str]:
        record = await self._get(name)
        state = record.rollout
        if not record.enabled or record.removing or state is None:
            raise HTTPException(404, "Plugin API not enabled")
        if state.phase != "ready" or self._deployments is None:
            raise HTTPException(503, "Plugin API is not ready")
        try:
            cfg = (
                await self._deployments.get_deployment_config(
                    workspace=SYSTEM_WORKSPACE, name=api_name(state.installation_id)
                )
            ).data()
            verify_config(cfg, config_request(record.snapshot, state), state)
            dep = (
                await self._deployments.get_deployment(workspace=SYSTEM_WORKSPACE, name=api_name(state.installation_id))
            ).data()
            return record.snapshot, ready_origin(dep, state)
        except (NotFoundError, ValueError) as exc:
            raise HTTPException(503, "Plugin API is not ready") from exc

    async def reconcile_all(self) -> None:
        assert self._deployments is not None
        page = 1
        while True:
            result = await self._client.list(
                _Installation, workspace=SYSTEM_WORKSPACE, sort="name", page=page, page_size=100
            )
            for record in result.data:
                if record.rollout is None:
                    continue
                try:
                    try:
                        observed = await reconcile(
                            self._deployments,
                            record.snapshot,
                            record.rollout,
                            enabled=record.enabled and not record.stop_requested,
                            removing=record.removing,
                        )
                    except ValueError:
                        logger.warning("Refusing invalid plugin workload %s", record.name)
                        observed = record.rollout.model_copy(update={"phase": "failed"})
                    if observed.phase == "removed":
                        await self._client.delete_by_id(_Installation, record.id, expected_db_version=record.db_version)
                    elif observed != record.rollout or (record.stop_requested and observed.phase == "disabled"):
                        record.rollout = observed
                        if observed.phase == "disabled":
                            record.stop_requested = False
                        await self._client.update(record)
                except (EntityStoreError, NemoClientError):
                    logger.warning("Plugin workload reconciliation deferred for %s", record.name)
            if page >= result.pagination.total_pages:
                return
            page += 1
