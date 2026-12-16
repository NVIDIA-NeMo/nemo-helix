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

    # The mapping is keyed by CUDA ordinal and built in PCI order, so it pins CUDA to PCI order.
    # A different order the caller chose would map GPUs to another GPU's NICs.
    device_order = os.environ.get("CUDA_DEVICE_ORDER", "PCI_BUS_ID")
    if usable and not os.environ.get("HYBRID_EP_NIC_MAPPING") and device_order == "PCI_BUS_ID":
        if mapping := _hybrid_ep_nic_mapping(usable):
            logger.info("Setting HYBRID_EP_NIC_MAPPING=%s", mapping)
            env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
            env["HYBRID_EP_ENABLE_MANUAL_NIC_MAPPING"] = "1"
            env["HYBRID_EP_NIC_MAPPING"] = mapping
    return env


def _hybrid_ep_nic_mapping(usable: list[str]) -> str | None:
    """``<cuda_index>:<hca>`` for each visible GPU, using the closest usable HCA on the PCIe tree.

    HybridEP looks the HCA name up exactly, so the entries carry no port. GPUs with an HCA nearby
    choose first, so a GPU with none cannot take a nearby GPU's HCA; equally close HCAs are spread
    across GPUs. Returns None when the visible GPUs cannot be determined.
    """
    gpus = _visible_gpu_bus_ids()
    if not gpus:
        return None
    hca_paths = {hca: Path(os.path.realpath(_IB_SYSFS / hca / "device")).parts for hca in usable}
    gpu_paths = [Path(os.path.realpath(_PCI_SYSFS / bus_id)).parts for bus_id in gpus]
    closest = [max(_shared_depth(path, hca_paths[hca]) for hca in usable) for path in gpu_paths]
    uses = dict.fromkeys(usable, 0)
    chosen: dict[int, str] = {}
    for index in sorted(range(len(gpus)), key=lambda i: -closest[i]):
        hca = max(usable, key=lambda name: (_shared_depth(gpu_paths[index], hca_paths[name]), -uses[name]))
        uses[hca] += 1
        chosen[index] = hca
    return ",".join(f"{index}:{chosen[index]}" for index in range(len(gpus)))


def _visible_gpu_bus_ids() -> list[str] | None:
    """PCI addresses of this container's GPUs in ``CUDA_DEVICE_ORDER=PCI_BUS_ID`` order, or None.

    ``/proc/driver/nvidia/gpus`` lists every GPU on the host; the container's own are the ones
    whose ``/dev/nvidia<minor>`` node exists. Returns None unless every such node has a record,
    so a partial inventory never shifts the ordinals.
    """
    try:
        minors = {int(node.name.removeprefix("nvidia")) for node in _DEV.glob("nvidia[0-9]*")}
        records: dict[int, str] = {}
        for gpu in _NVIDIA_GPUS_PROCFS.iterdir():
            if match := _DEVICE_MINOR.search((gpu / "information").read_text()):
                records[int(match.group(1))] = gpu.name.lower()
    except (OSError, ValueError):
        return None
    if not minors or not minors <= records.keys():
        return None
    bus_ids = sorted(records[minor] for minor in minors)
    visible = os.environ.get("CUDA_VISIBLE_DEVICES")
    if visible is None:
        return bus_ids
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
