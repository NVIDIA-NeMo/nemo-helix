# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nhx.testing.import_probe import ProbeOutcome, probe_imports

HEAVY_MODULES = ["anonymizer.interface.anonymizer", "anonymizer.notebooks", "nltk", "pandas", "litellm"]
STARTUP_MODULES = [
    "nemo_anonymizer_plugin.jobs.run",
    "nemo_anonymizer_plugin.jobs.evaluate",
    "nemo_anonymizer_plugin.functions.preview",
]


@pytest.fixture(scope="module")
def heavy_import_probes() -> dict[str, ProbeOutcome]:
    """Which heavy modules each startup module imports in a fresh interpreter."""
    return probe_imports({module: f"import {module}\n" for module in STARTUP_MODULES}, HEAVY_MODULES)


@pytest.mark.parametrize("module", STARTUP_MODULES)
def test_startup_module_skips_heavy_imports(module: str, heavy_import_probes: dict[str, ProbeOutcome]) -> None:
    outcome = heavy_import_probes[module]
    assert outcome.ok, outcome.report()
