# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from importlib.metadata import EntryPoint, distribution

import pytest
from nhx.testing.import_probe import ProbeOutcome, entry_point_id, entry_point_probe, probe_imports

HEAVY_MODULES = ["data_designer.interface.data_designer", "data_designer_retrieval_sdg.chunking", "nltk"]

PLATFORM_ENTRY_POINTS = [
    entry_point
    for entry_point in distribution("nemo-data-designer-plugin").entry_points
    if entry_point.group.startswith("nemo.")
]

SERVICE_ROUTERS = "DataDesignerService().get_routers()"


@pytest.fixture(scope="module")
def heavy_import_probes() -> dict[str, ProbeOutcome]:
    """Which heavy modules each entry point, and the service's routers, import in a fresh interpreter."""
    probes = {entry_point_id(entry_point): entry_point_probe(entry_point) for entry_point in PLATFORM_ENTRY_POINTS}
    probes[SERVICE_ROUTERS] = (
        "from nemo_data_designer_plugin.service import DataDesignerService\nDataDesignerService().get_routers()\n"
    )
    return probe_imports(probes, HEAVY_MODULES)


def test_plugin_registers_platform_entry_points() -> None:
    assert {entry_point.group for entry_point in PLATFORM_ENTRY_POINTS} >= {
        "nemo.services",
        "nemo.jobs",
        "nemo.functions",
        "nemo.sdk",
    }


@pytest.mark.parametrize("entry_point", PLATFORM_ENTRY_POINTS, ids=entry_point_id)
def test_loading_entry_point_skips_heavy_imports(
    entry_point: EntryPoint, heavy_import_probes: dict[str, ProbeOutcome]
) -> None:
    outcome = heavy_import_probes[entry_point_id(entry_point)]
    assert outcome.ok, outcome.report()


def test_service_routers_skip_heavy_imports(heavy_import_probes: dict[str, ProbeOutcome]) -> None:
    outcome = heavy_import_probes[SERVICE_ROUTERS]
    assert outcome.ok, outcome.report()
