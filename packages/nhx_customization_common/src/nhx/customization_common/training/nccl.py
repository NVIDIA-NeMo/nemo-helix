# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""NCCL and HybridEP environment helpers shared by customization training backends."""

import logging
import os
import re
from pathlib import Path

logger = logging.getLogger(__name__)

_IB_SYSFS = Path("/sys/class/infiniband")
_PCI_SYSFS = Path("/sys/bus/pci/devices")
_NVIDIA_GPUS_PROCFS = Path("/proc/driver/nvidia/gpus")
_DEV = Path("/dev")
_DEVICE_MINOR = re.compile(r"^Device Minor:\s*(\d+)", re.MULTILINE)


def get_nccl_ib_env() -> dict[str, str]:
    """Return NCCL and HybridEP overrides when Mellanox HCAs lack network devices.

    A pod with SR-IOV interfaces sees every HCA on the host but can use only those with a
    network device in its namespace. NCCL gets the usable ones through ``NCCL_IB_HCA``.
    HybridEP picks each GPU's NIC from all of them and ignores ``NCCL_IB_HCA``, so it also
    gets an explicit GPU-to-NIC mapping.
    """
    if os.environ.get("NCCL_IB_DISABLE") or not _IB_SYSFS.is_dir():
        return {}

    usable: list[str] = []
    phantom: list[str] = []
    try:
        hcas = sorted(path for path in _IB_SYSFS.iterdir() if path.is_dir())
    except OSError:
        return {}

    for hca in hcas:
        if not hca.name.startswith("mlx"):
            continue
        try:
            has_netdev = any((hca / "device" / "net").iterdir())
        except OSError:
            has_netdev = False
        if has_netdev:
            usable.append(hca.name)
        else:
            phantom.append(hca.name)

    if not phantom:
        return {}

    env: dict[str, str] = {}
    if not os.environ.get("NCCL_IB_HCA"):
        if not usable:
            logger.info("Disabling NCCL IB because all detected Mellanox HCAs lack network devices")
            return {"NCCL_IB_DISABLE": "1"}
        hca_filter = ",".join(f"={hca}" for hca in usable)
        logger.info("Setting NCCL_IB_HCA=%s (excluded phantom HCAs: %s)", hca_filter, ",".join(phantom))
        env["NCCL_IB_HCA"] = hca_filter

    if usable and not os.environ.get("HYBRID_EP_NIC_MAPPING"):
        if mapping := _hybrid_ep_nic_mapping(usable):
            logger.info("Setting HYBRID_EP_NIC_MAPPING=%s", mapping)
            env["HYBRID_EP_ENABLE_MANUAL_NIC_MAPPING"] = "1"
            env["HYBRID_EP_NIC_MAPPING"] = mapping
    return env


def _hybrid_ep_nic_mapping(usable: list[str]) -> str | None:
    """``<cuda_index>:<hca>`` for each visible GPU, using the closest usable HCA on the PCIe tree.

    HybridEP looks the HCA name up exactly, so the entries carry no port. Equally close HCAs
    are spread across GPUs. Returns None when the visible GPUs cannot be determined.
    """
    gpus = _visible_gpu_bus_ids()
    if not gpus:
        return None
    hca_paths = {hca: Path(os.path.realpath(_IB_SYSFS / hca / "device")).parts for hca in usable}
    uses = dict.fromkeys(usable, 0)
    entries = []
    for index, bus_id in enumerate(gpus):
        gpu_path = Path(os.path.realpath(_PCI_SYSFS / bus_id)).parts
        hca = max(usable, key=lambda name: (_shared_depth(gpu_path, hca_paths[name]), -uses[name]))
        uses[hca] += 1
        entries.append(f"{index}:{hca}")
    return ",".join(entries)


def _visible_gpu_bus_ids() -> list[str] | None:
    """PCI addresses of this container's GPUs in CUDA order, or None.

    ``/proc/driver/nvidia/gpus`` lists every GPU on the host; the container's own are the ones
    whose ``/dev/nvidia<minor>`` node exists. CUDA orders identical GPUs by PCI address.
    """
    try:
        minors = {int(node.name.removeprefix("nvidia")) for node in _DEV.glob("nvidia[0-9]*")}
        bus_ids = sorted(
            gpu.name.lower()
            for gpu in _NVIDIA_GPUS_PROCFS.iterdir()
            if (match := _DEVICE_MINOR.search((gpu / "information").read_text())) and int(match.group(1)) in minors
        )
    except (OSError, ValueError):
        return None
    visible = os.environ.get("CUDA_VISIBLE_DEVICES")
    if visible is None:
        return bus_ids or None
    indices = [part.strip() for part in visible.split(",") if part.strip()]
    if not all(part.isdigit() and int(part) < len(bus_ids) for part in indices):
        return None
    return [bus_ids[int(part)] for part in indices] or None


def _shared_depth(a: tuple[str, ...], b: tuple[str, ...]) -> int:
    depth = 0
    for left, right in zip(a, b):
        if left != right:
            break
        depth += 1
    return depth
