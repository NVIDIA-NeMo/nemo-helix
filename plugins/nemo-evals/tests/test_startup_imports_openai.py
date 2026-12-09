# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from importlib.metadata import EntryPoint, distribution

import pytest
from nhx.testing.import_probe import ProbeOutcome, entry_point_id, entry_point_probe, probe_imports

CLIENT_SIDE_GROUPS = {"nemo.cli", "nemo.sdk"}

PLATFORM_ENTRY_POINTS = [
    entry_point
    for entry_point in distribution("nemo-evals-plugin").entry_points
    if entry_point.group.startswith("nemo.") and entry_point.group not in CLIENT_SIDE_GROUPS
]

SERVICE_ROUTERS = "EvaluatorPluginService().get_routers()"


@pytest.fixture(scope="module")
def openai_probes() -> dict[str, ProbeOutcome]:
    """Whether each entry point, and the service's routers, import openai in a fresh interpreter."""
    probes = {entry_point_id(entry_point): entry_point_probe(entry_point) for entry_point in PLATFORM_ENTRY_POINTS}
    probes[SERVICE_ROUTERS] = (
        "from nemo_evals.service import EvaluatorPluginService\nEvaluatorPluginService().get_routers()\n"
    )
    return probe_imports(probes, ["openai"])


@pytest.mark.parametrize("entry_point", PLATFORM_ENTRY_POINTS, ids=entry_point_id)
def test_loading_entry_point_skips_openai(entry_point: EntryPoint, openai_probes: dict[str, ProbeOutcome]) -> None:
    outcome = openai_probes[entry_point_id(entry_point)]
    assert outcome.ok, outcome.report()


def test_service_routers_skip_openai(openai_probes: dict[str, ProbeOutcome]) -> None:
    outcome = openai_probes[SERVICE_ROUTERS]
    assert outcome.ok, outcome.report()
