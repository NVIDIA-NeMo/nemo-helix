# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from helpers import make_deployment_config, make_volume
from nemo_deployments_plugin.entities import Container, DockerVolumeConfig, Volume, VolumeBackendConfig, VolumeMount
from nemo_deployments_plugin.reconciler.volume_mounts import collect_volume_mount_names, volume_mounts_ready


def test_collect_volume_mount_names_from_config_and_containers() -> None:
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name="data", mountPath="/data")]
    cfg.containers = [
        Container(
            name="main",
            image="nginx",
            volumeMounts=[VolumeMount(name="cache", mountPath="/cache")],
        )
    ]
    assert collect_volume_mount_names(cfg) == {"cache", "data"}


def test_volume_mounts_ready_when_all_bound() -> None:
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name="data", mountPath="/data")]
    vol = make_volume("data")
    vol.status = "BOUND"
    result = volume_mounts_ready(cfg, "default", {("default", "data"): vol})
    assert result.ready is True


def test_volume_mounts_ready_when_pending() -> None:
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name="data", mountPath="/data")]
    vol = make_volume("data")
    result = volume_mounts_ready(cfg, "default", {("default", "data"): vol})
    assert result.ready is True


def _pending_init_chmod_volume() -> Volume:
    vol = make_volume("data")
    vol.backend_config = VolumeBackendConfig(docker=DockerVolumeConfig(initChmod="0777"))
    return vol


def test_pending_volume_needing_init_blocks_when_backend_requires_initialized_volumes() -> None:
    # Docker creates a missing named volume on mount, which would skip the init chmod.
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name="data", mountPath="/data")]
    result = volume_mounts_ready(
        cfg, "default", {("default", "data"): _pending_init_chmod_volume()}, require_initialized=True
    )
    assert result.ready is False
    assert result.blocking_volume == "data"
    assert "initialized" in result.reason


def test_pending_volume_needing_init_stays_mountable_without_requirement() -> None:
    # k8s WaitForFirstConsumer: the deployment is the first consumer that binds the PVC.
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name="data", mountPath="/data")]
    result = volume_mounts_ready(cfg, "default", {("default", "data"): _pending_init_chmod_volume()})
    assert result.ready is True


def test_pending_volume_without_init_stays_mountable_when_backend_requires_initialized_volumes() -> None:
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name="data", mountPath="/data")]
    vol = make_volume("data")
    result = volume_mounts_ready(cfg, "default", {("default", "data"): vol}, require_initialized=True)
    assert result.ready is True


def test_bound_volume_needing_init_is_ready_when_backend_requires_initialized_volumes() -> None:
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name="data", mountPath="/data")]
    vol = _pending_init_chmod_volume()
    vol.status = "BOUND"
    result = volume_mounts_ready(cfg, "default", {("default", "data"): vol}, require_initialized=True)
    assert result.ready is True


def test_volume_mounts_failed_blocks() -> None:
    cfg = make_deployment_config()
    cfg.volume_mounts = [VolumeMount(name="data", mountPath="/data")]
    vol = make_volume("data")
    vol.status = "FAILED"
    result = volume_mounts_ready(cfg, "default", {("default", "data"): vol})
    assert result.ready is False
    assert "failed" in result.reason.lower()
