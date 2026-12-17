# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Docker volume lifecycle helpers."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from nemo_deployments_plugin.backends.base import VolumeStatusUpdate
from nemo_deployments_plugin.backends.labels import DEFAULT_RESOURCE_SCOPE, docker_volume_name, volume_identity_labels

import docker

logger = logging.getLogger(__name__)


class VolumeOwnershipError(RuntimeError):
    """An existing Docker volume with the expected name belongs to a different owner."""


async def create_volume(
    client: docker.DockerClient,
    *,
    workspace: str,
    name: str,
    driver: str = "local",
    init_chmod: str | None = None,
    init_image: str | None = None,
    resource_scope: str = DEFAULT_RESOURCE_SCOPE,
) -> VolumeStatusUpdate:
    vol_name = docker_volume_name(workspace, name)
    labels = volume_identity_labels(workspace, name, resource_scope=resource_scope)

    def _create() -> None:
        """Create the volume if missing; refuse to adopt one this platform scope does not own."""
        from docker.errors import NotFound

        try:
            existing = client.volumes.get(vol_name)
            existing.reload()
        except NotFound:
            client.volumes.create(name=vol_name, driver=driver, labels=labels)
            return
        if not init_chmod:
            return
        # The Docker volume name is derived from workspace and volume name only, so another
        # platform instance on the same daemon can hold a volume with this name. Only chmod an
        # existing volume whose identity labels, including the resource scope, match ours.
        existing_labels = (existing.attrs or {}).get("Labels") or {}
        mismatched = sorted(key for key, value in labels.items() if existing_labels.get(key) != value)
        if mismatched:
            raise VolumeOwnershipError(
                f"Docker volume {vol_name} exists but is not owned by this platform scope "
                f"(label mismatch: {', '.join(mismatched)})"
            )

    def _init_permissions() -> None:
        # Docker named volumes are created root-owned (0755). Run an init
        # container to relax the mode so a non-root workload (e.g. the HF
        # weight-puller running as the image's default user) can write to it.
        # This is the docker analogue of a k8s fsGroup.
        #
        # chmod (rather than chown to the puller's uid) is deliberate: it keeps
        # this backend uid-agnostic — the puller runs as whatever user its image
        # declares, so there is no fixed uid to chown to. World-writable is an
        # acceptable posture for the single-node docker dev/test runtime.
        #
        # Invoke chmod directly (no `sh -c`) so a mode value is never shell-
        # interpolated, keeping this safe even if a future caller supplies an
        # untrusted mode.
        image = init_image or "docker.io/library/busybox"
        client.containers.run(
            image,
            entrypoint=["chmod"],
            command=[init_chmod, "/vol"],
            volumes={vol_name: {"bind": "/vol", "mode": "rw"}},
            remove=True,
            detach=False,
        )

    try:
        await asyncio.to_thread(_create)
        # Also initialize a volume that already exists: the reconciler calls this only for
        # PENDING volumes (BOUND ones go through read_volume_status), so an existing one here
        # may be left over from a controller that stopped before the chmod finished. chmod is
        # idempotent, so re-running it is safe.
        if init_chmod:
            await asyncio.to_thread(_init_permissions)
        return VolumeStatusUpdate(status="BOUND", status_message=f"Volume {vol_name} is bound")
    except VolumeOwnershipError as exc:
        logger.error("Refusing to adopt volume %s: %s", vol_name, exc)
        return VolumeStatusUpdate(status="FAILED", status_message=str(exc))
    except Exception as exc:
        # FAILED is terminal (never re-listed) and fails every deployment that mounts the volume,
        # so a daemon blip or an init image pull error would need the volume recreated by hand.
        # Stay PENDING instead: the reconciler retries create, and the chmod is idempotent.
        logger.warning("Failed to create volume %s; will retry: %s", vol_name, exc)
        return VolumeStatusUpdate(status="PENDING", status_message=f"Volume setup failed, retrying: {exc}")


async def read_volume_status(client: docker.DockerClient, *, workspace: str, name: str) -> VolumeStatusUpdate:
    vol_name = docker_volume_name(workspace, name)

    def _get() -> Any:
        from docker.errors import NotFound

        try:
            return client.volumes.get(vol_name)
        except NotFound:
            raise

    try:
        volume = await asyncio.to_thread(_get)
        volume.reload()
        return VolumeStatusUpdate(status="BOUND", status_message=f"Volume {volume.name} is bound")
    except Exception as exc:
        from docker.errors import NotFound

        if isinstance(exc, NotFound):
            return VolumeStatusUpdate(status="FAILED", status_message=f"Volume {vol_name} not found")
        return VolumeStatusUpdate(status="FAILED", status_message=f"Failed to read volume: {exc}")


async def delete_volume(client: docker.DockerClient, *, workspace: str, name: str) -> VolumeStatusUpdate:
    vol_name = docker_volume_name(workspace, name)

    def _remove() -> None:
        from docker.errors import NotFound

        try:
            volume = client.volumes.get(vol_name)
            volume.remove(force=True)
        except NotFound:
            return

    try:
        await asyncio.to_thread(_remove)
        return VolumeStatusUpdate(status="RELEASED", status_message=f"Volume {vol_name} released")
    except Exception as exc:
        return VolumeStatusUpdate(status="FAILED", status_message=f"Failed to delete volume: {exc}")
