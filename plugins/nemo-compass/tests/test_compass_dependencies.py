# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compass dependency errors remain actionable even without Compass installed."""

import pytest
from nhx.testing.import_probe import ProbeOutcome, probe_imports

MISSING_DEPENDENCIES = ["compass", "trace_ingest", "unexpected_dependency"]

# Simulate a direct or transitive import failure without needing Compass installed. A failed import
# leaves nothing in sys.modules, so each scenario retries Compass's imports and fails afresh; the
# scenarios share one interpreter, and the guard on "compass" proves none was ever cached.
SETUP = """
import asyncio
import importlib.abc
import sys
from unittest.mock import AsyncMock

class BlockDependency(importlib.abc.MetaPathFinder):
    missing = None

    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] == "compass":
            raise ModuleNotFoundError(f"No module named '{self.missing}'", name=self.missing)

sys.meta_path.insert(0, BlockDependency())

async def check(missing):
    BlockDependency.missing = missing
    from nemo_compass_plugin import fabric_adapter
    from nemo_compass_plugin.analysis.run import run_compass

    client = AsyncMock()
    expected = ModuleNotFoundError if missing == "unexpected_dependency" else RuntimeError
    try:
        await run_compass(agent="agent", ethos=None, workspace="default", base_url=None, client=client)
    except expected as error:
        if missing == "unexpected_dependency":
            assert error.name == missing
        else:
            assert error.__cause__.name == missing
            message = str(error)
            for text in ("nemo-compass==0.2.0", "Python 3.12 or 3.13", "nemo-helix[all]"):
                assert text in message
    else:
        raise AssertionError("Missing dependency did not fail compass execution")
    client.close.assert_awaited_once()
"""


@pytest.fixture(scope="module")
def missing_dependency_runs() -> dict[str, ProbeOutcome]:
    """Run Compass with each dependency missing, in a fresh process without cached Compass modules."""
    probes = {missing: f"asyncio.run(check({missing!r}))\n" for missing in MISSING_DEPENDENCIES}
    return probe_imports(probes, ["compass"], setup=SETUP, timeout=60)


@pytest.mark.parametrize("missing_dependency", MISSING_DEPENDENCIES)
def test_missing_compass_dependencies(
    missing_dependency: str, missing_dependency_runs: dict[str, ProbeOutcome]
) -> None:
    outcome = missing_dependency_runs[missing_dependency]
    assert outcome.ok, outcome.report()
