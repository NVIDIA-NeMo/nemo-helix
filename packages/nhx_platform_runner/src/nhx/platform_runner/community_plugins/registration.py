# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Durable desired state for an installed plugin, separate from ephemeral workloads."""

import hmac
from collections.abc import Awaitable, Callable
from typing import Literal, Self
from uuid import UUID, uuid4

from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.community_plugins.deployable import (
    BuildSource,
    DeploymentManifest,
    EnvSetting,
    ImageSource,
    review_manifest,
)
from nemo_helix_plugin.community_plugins.types import PluginManifest
from nemo_helix_plugin.deployments.client import AsyncDeploymentsClient
from nemo_helix_plugin.entity import NemoEntity
from nemo_helix_plugin.entity_client import NemoEntitiesClient
from nhx.platform_runner.community_plugins.image_deployment import (
    KubernetesPlacement,
    plan_image_api,
    plan_image_controller,
)
from nhx.platform_runner.community_plugins.image_lifecycle import ComponentResources, reconcile_image_api
from nhx.platform_runner.community_plugins.task_runs import MAX_RETAINED_RUNS, TaskRun, task_plan
from pydantic import Field, model_validator


class PluginInstallation(NemoEntity, entity_type="plugins_installation"):
    """Private registry entity. Never serialize this directly to a gateway caller."""

    snapshot: PluginManifest | DeploymentManifest[EnvSetting]
    consent_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    resolved_image: ImageSource | None = None
    kubernetes: KubernetesPlacement | None = None
    approved_by: str = Field(min_length=1)
    authenticated_workload: bool = Field(default=False, strict=True)
    invocation_callbacks: bool = Field(default=False, strict=True)
    callback_bindings_provisioned: bool = False
    desired: Literal["enabled", "disabled", "removed"] = "enabled"
    resources: ComponentResources = Field(default_factory=lambda: ComponentResources(installation_id=uuid4()))
    controller_resources: ComponentResources | None = None
    task_runs: dict[UUID, TaskRun] = Field(default_factory=dict, max_length=MAX_RETAINED_RUNS)
    phase: Literal["pending", "deploying", "ready", "failed", "stopping", "disabled"] = "pending"

    @model_validator(mode="after")
    def check_snapshot(self) -> Self:
        if self.workspace != SYSTEM_WORKSPACE or self.snapshot.plugin.name != self.name:
            raise ValueError("Plugin installation must match its name in the system workspace")
        if self.invocation_callbacks and not self.authenticated_workload:
            raise ValueError("Invocation callbacks require an authenticated workload")
        if self.authenticated_workload and (
            self.approved_by == "local-operator" or not isinstance(self.snapshot, DeploymentManifest)
        ):
            raise ValueError("Authenticated workloads require authenticated consent to an image manifest")
        digest = (
            self.snapshot.plugin.manifest_sha256
            if isinstance(self.snapshot, PluginManifest)
            else review_manifest(self.snapshot)[1]
        )
        if not hmac.compare_digest(digest, self.consent_sha256):
            raise ValueError("Plugin snapshot does not match its consent digest")
        return self

    @property
    def legacy_sidecar(self) -> bool:
        return (
            self.authenticated_workload
            and not self.invocation_callbacks
            and isinstance(self.snapshot, DeploymentManifest)
            and self.snapshot.plugin.components.api is not None
        )

    @property
    def allows_traffic(self) -> bool:
        return self.desired == "enabled" and self.phase == "ready" and not self.legacy_sidecar


async def set_desired_state(
    entities_client: NemoEntitiesClient, name: str, desired: Literal["enabled", "disabled", "removed"]
) -> PluginInstallation:
    """Commit the routing decision before touching deployments. Removal is terminal."""
    record = await entities_client.get(PluginInstallation, name=name, workspace=SYSTEM_WORKSPACE)
    if desired == "enabled" and record.legacy_sidecar:
        raise ValueError("Legacy sidecar deployment requires uninstall and reinstall")
    if record.desired == desired:
        return record
    if record.desired == "removed":
        raise ValueError("Plugin is uninstalling")
    record.desired = desired
    if desired == "enabled":
        record.callback_bindings_provisioned = False
    else:
        # Persist cancellation with the disable intent. Rapid re-enable must not replay it.
        for run in record.task_runs.values():
            run.retiring = True
    record.phase = "pending" if desired == "enabled" else "stopping"
    return await entities_client.update(record)


async def reconcile_registration(
    entities_client: NemoEntitiesClient,
    deployments_client: AsyncDeploymentsClient,
    name: str,
    *,
    resolve_source: Callable[[PluginInstallation, BuildSource], Awaitable[ImageSource | None]] | None = None,
    verify_ready: Callable[[PluginInstallation], Awaitable[None]] | None = None,
    sync_bindings: Callable[[PluginInstallation], Awaitable[None]] | None = None,
) -> PluginInstallation | None:
    """One pass against persisted intent; retry conflicts by re-reading, never by writing stale state."""
    record = await entities_client.get(PluginInstallation, name=name, workspace=SYSTEM_WORKSPACE)
    if isinstance(record.snapshot, PluginManifest):
        if record.desired == "removed":
            await entities_client.delete_by_id(PluginInstallation, record.id, expected_db_version=record.db_version)
            return None
        external_phase = "ready" if record.desired == "enabled" else "disabled"
        if record.phase == external_phase:
            return record
        record.phase = external_phase
        return await entities_client.update(record)
    api = record.snapshot.plugin.components.api
    if api and isinstance(api.source, BuildSource) and not record.resolved_image:
        # No deployment or config is created until the output digest is durable.
        if record.desired == "removed":
            await entities_client.delete_by_id(PluginInstallation, record.id, expected_db_version=record.db_version)
            return None
        if record.desired == "disabled":
            if record.phase != "disabled":
                record.phase = "disabled"
                return await entities_client.update(record)
            return record
        if resolve_source is None:
            raise ValueError("Plugin build requires a configured builder")
        resolved = await resolve_source(record, api.source)
        if resolved is None:
            return record
        record.resolved_image = resolved
        return await entities_client.update(record)
    provisioned = record.callback_bindings_provisioned
    if record.legacy_sidecar and record.desired == "enabled":
        raise ValueError("Legacy sidecar deployment requires uninstall and reinstall")
    # Legacy registrations can only tear down bindings; invocation mode never
    # creates a plugin IAM grant, including across restart and re-enable.
    if (
        not record.invocation_callbacks
        and record.snapshot.plugin.permissions
        and (record.desired == "removed" or (record.desired == "disabled" and record.phase != "disabled"))
    ):
        if sync_bindings is None:
            raise ValueError("Cannot reconcile callback permissions without IAM")
        await sync_bindings(record)
        record.callback_bindings_provisioned = False
    # A task definition has no always-on workload to wait for. Only an explicit run creates one.
    phase: Literal["ready", "disabled", "removed", "deploying", "failed", "stopping"] = (
        "ready" if record.desired == "enabled" else "disabled" if record.desired == "disabled" else "removed"
    )
    api_resources = record.resources
    if api:
        plan = plan_image_api(
            record.snapshot,
            installation_id=record.resources.installation_id if record.authenticated_workload else None,
            resolved_image=record.resolved_image,
            placement=record.kubernetes,
        )
        observation = await reconcile_image_api(deployments_client, plan, record.desired, api_resources)
        phase, api_resources = observation.phase, observation.resources
    controller_resources = record.controller_resources
    if record.snapshot.plugin.components.controller:
        controller = await reconcile_image_api(
            deployments_client,
            plan_image_controller(
                record.snapshot,
                installation_id=record.resources.installation_id if record.authenticated_workload else None,
            ),
            record.desired,
            controller_resources or ComponentResources(installation_id=record.resources.installation_id),
        )
        controller_resources = controller.resources
        if not api:
            phase = controller.phase
        elif controller.phase != phase:
            if record.desired != "enabled" or "stopping" in (controller.phase, phase):
                phase = "stopping"
            elif "failed" in (controller.phase, phase):
                phase = "failed"
            else:
                phase = "deploying"
    active_runs = dict(record.task_runs)
    if active_runs:
        declarations = {task.name: task for task in record.snapshot.plugin.components.tasks}
        for run_id, run in record.task_runs.items():
            retire = run.retiring or record.desired != "enabled"
            if run.resources.deployment_id and not retire:
                # Leave terminal status in Deployments. Never recreate a completed or missing run.
                continue
            run_plan = task_plan(
                record.name,
                declarations[run.task],
                record.resources.installation_id,
                run_id,
                record.authenticated_workload,
            )
            observed = await reconcile_image_api(
                deployments_client, run_plan, "removed" if retire else "enabled", run.resources
            )
            if observed.phase == "removed":
                del active_runs[run_id]
            else:
                active_runs[run_id] = run.model_copy(update={"resources": observed.resources})
        if active_runs and phase in ("disabled", "removed"):
            phase = "stopping"
    if phase == "removed":
        await entities_client.delete_by_id(PluginInstallation, record.id, expected_db_version=record.db_version)
        return None
    unchanged = (
        record.resources == api_resources
        and record.task_runs == active_runs
        and record.controller_resources == controller_resources
        and record.phase == phase
        and record.callback_bindings_provisioned == provisioned
    )
    record.resources = api_resources
    record.controller_resources = controller_resources
    record.task_runs = active_runs
    if phase == "ready" and verify_ready is not None:
        await verify_ready(record)
    if unchanged:
        return record
    record.phase = phase
    return await entities_client.update(record)
