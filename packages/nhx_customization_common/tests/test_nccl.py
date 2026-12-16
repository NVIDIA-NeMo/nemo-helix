# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import os
from pathlib import Path

import pytest
from nhx.customization_common.training import nccl as nccl_module
from nhx.customization_common.training.nccl import get_nccl_ib_env


def _make_hca(ib_root: Path, name: str, with_netdev: bool = False) -> None:
    net = ib_root / name / "device" / "net"
    net.mkdir(parents=True)
    if with_netdev:
        (net / "eth0").mkdir()


@pytest.fixture
def ib_sysfs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ib = tmp_path / "infiniband"
    ib.mkdir()
    for name in ("pci", "nvidia_gpus", "dev"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(nccl_module, "_IB_SYSFS", ib)
    monkeypatch.setattr(nccl_module, "_PCI_SYSFS", tmp_path / "pci")
    monkeypatch.setattr(nccl_module, "_NVIDIA_GPUS_PROCFS", tmp_path / "nvidia_gpus")
    monkeypatch.setattr(nccl_module, "_DEV", tmp_path / "dev")
    for name in (
        "NCCL_IB_HCA",
        "NCCL_IB_DISABLE",
        "HYBRID_EP_NIC_MAPPING",
        "CUDA_VISIBLE_DEVICES",
        "CUDA_DEVICE_ORDER",
    ):
        monkeypatch.delenv(name, raising=False)
    return ib


def test_returns_exact_usable_hcas_when_phantoms_exist(ib_sysfs: Path) -> None:
    _make_hca(ib_sysfs, "mlx5_1", with_netdev=True)
    _make_hca(ib_sysfs, "mlx5_10", with_netdev=True)
    _make_hca(ib_sysfs, "mlx5_2")

    assert get_nccl_ib_env() == {"NCCL_IB_HCA": "=mlx5_1,=mlx5_10"}
    assert "NCCL_IB_HCA" not in os.environ


def test_disables_ib_when_all_hcas_are_phantom(ib_sysfs: Path) -> None:
    _make_hca(ib_sysfs, "mlx5_0")
    _make_hca(ib_sysfs, "mlx5_1")

    assert get_nccl_ib_env() == {"NCCL_IB_DISABLE": "1"}


def test_returns_no_overrides_without_phantoms(ib_sysfs: Path) -> None:
    _make_hca(ib_sysfs, "mlx5_0", with_netdev=True)

    assert get_nccl_ib_env() == {}


def test_respects_existing_nccl_configuration(ib_sysfs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_hca(ib_sysfs, "mlx5_0")
    monkeypatch.setenv("NCCL_IB_HCA", "mlx5_custom")

    assert get_nccl_ib_env() == {}


def test_maps_each_gpu_to_its_closest_usable_hca(ib_sysfs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each switch holds a GPU, a phantom PF and its SR-IOV VFs; HybridEP must get a VF, never the PF."""
    root = ib_sysfs.parent
    devices = root / "devices"
    for switch, gpu, pf, vfs, minor in (
        ("sw0", "0000:0f:00.0", "mlx5_0", ("mlx5_21", "mlx5_30"), 0),
        ("sw1", "0000:2d:00.0", "mlx5_3", ("mlx5_19",), 1),
        ("sw2", "0000:44:00.0", "mlx5_5", ("mlx5_18",), 2),
    ):
        gpu_dir = devices / switch / gpu
        gpu_dir.mkdir(parents=True)
        (root / "pci" / gpu).symlink_to(gpu_dir)
        (root / "nvidia_gpus" / gpu.upper()).mkdir()
        (root / "nvidia_gpus" / gpu.upper() / "information").write_text(f"Model: H200\nDevice Minor: {minor}\n")
        for hca in (pf, *vfs):
            (devices / switch / hca).mkdir()
            _make_hca(ib_sysfs, hca, with_netdev=hca != pf)
            (ib_sysfs / hca / "device" / "net").rename(devices / switch / hca / "net")
            (ib_sysfs / hca / "device").rmdir()
            (ib_sysfs / hca / "device").symlink_to(devices / switch / hca)
    # The container was given GPUs 0 and 2; GPU 1 belongs to another pod.
    (root / "dev" / "nvidia0").touch()
    (root / "dev" / "nvidia2").touch()
    (root / "dev" / "nvidiactl").touch()

    env = get_nccl_ib_env()

    assert env["HYBRID_EP_ENABLE_MANUAL_NIC_MAPPING"] == "1"
    assert env["HYBRID_EP_NIC_MAPPING"] == "0:mlx5_21,1:mlx5_18"
    assert env["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
    assert env["NCCL_IB_HCA"] == "=mlx5_18,=mlx5_19,=mlx5_21,=mlx5_30"

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")
    assert get_nccl_ib_env()["HYBRID_EP_NIC_MAPPING"] == "0:mlx5_18"

    monkeypatch.setenv("HYBRID_EP_NIC_MAPPING", "0:mlx5_custom")
    assert "HYBRID_EP_NIC_MAPPING" not in get_nccl_ib_env()
    monkeypatch.delenv("HYBRID_EP_NIC_MAPPING")

    # CUDA ordinals would not follow PCI order, so no mapping is safe.
    monkeypatch.setenv("CUDA_DEVICE_ORDER", "FASTEST_FIRST")
    assert "HYBRID_EP_NIC_MAPPING" not in get_nccl_ib_env()
    monkeypatch.delenv("CUDA_DEVICE_ORDER")

    # A device node without a /proc record would shift every later ordinal.
    (root / "dev" / "nvidia7").touch()
    assert "HYBRID_EP_NIC_MAPPING" not in get_nccl_ib_env()


def test_a_gpu_without_a_nearby_hca_does_not_take_another_gpus_hca(ib_sysfs: Path) -> None:
    """GPU 0 has no HCA on its switch; it must not take GPU 1's only local HCA and leave a spare idle."""
    root = ib_sysfs.parent
    devices = root / "devices"
    for minor, (switch, gpu) in enumerate((("sw0", "0000:0f:00.0"), ("sw1", "0000:2d:00.0"))):
        (devices / switch / gpu).mkdir(parents=True)
        (root / "pci" / gpu).symlink_to(devices / switch / gpu)
        (root / "nvidia_gpus" / gpu.upper()).mkdir()
        (root / "nvidia_gpus" / gpu.upper() / "information").write_text(f"Device Minor: {minor}\n")
        (root / "dev" / f"nvidia{minor}").touch()
    for switch, hca, has_netdev in (("sw1", "mlx5_19", True), ("sw2", "mlx5_40", True), ("sw2", "mlx5_5", False)):
        net = devices / switch / hca / "net"
        net.mkdir(parents=True)
        if has_netdev:
            (net / "eth0").mkdir()
        (ib_sysfs / hca).mkdir()
        (ib_sysfs / hca / "device").symlink_to(devices / switch / hca)

    assert get_nccl_ib_env()["HYBRID_EP_NIC_MAPPING"] == "0:mlx5_40,1:mlx5_19"
