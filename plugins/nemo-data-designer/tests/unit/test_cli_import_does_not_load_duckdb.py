# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Building the ``nemo data-designer`` CLI must not import DuckDB.

``import duckdb`` opens DuckDB's default in-memory connection (the package
builds SQL types at import time). In some sandboxes that connection aborts the
process natively, which took down ``nemo data-designer --help`` even though no
CLI command opens DuckDB locally: the work runs on the platform. Data Designer
imports every seed-reader plugin when ``data_designer.interface`` loads, so
our readers must keep the import inside ``create_duckdb_connection``.

The checks run in a fresh interpreter, which they share (see
``nhx.testing.import_probe``), so modules loaded by other tests in the same
pytest process cannot hide or fake an import.
"""

from __future__ import annotations

import textwrap

import pytest
from nhx.testing.import_probe import ProbeOutcome, probe_imports

DUCKDB_MODULES = ["duckdb", "_duckdb"]

READER_MODULES = [
    "data_designer_nemo.fileset_file_seed_reader",
    "data_designer_nemo.person_reader",
    "data_designer_nemo.context.check_models",
    # Loads every registered seed-reader plugin, including ours.
    "data_designer.interface.data_designer",
]

CLI_HELP = "nemo data-designer --help"


@pytest.fixture(scope="module")
def duckdb_probes(tmp_path_factory: pytest.TempPathFactory) -> dict[str, ProbeOutcome]:
    """Whether importing each reader module, and building the CLI's help, imports DuckDB."""
    probes = {module: f"import {module}\n" for module in READER_MODULES}
    probes[CLI_HELP] = textwrap.dedent(
        """
        from nemo_data_designer_plugin.cli.main import DataDesignerCLI
        from typer.testing import CliRunner

        result = CliRunner().invoke(DataDesignerCLI().get_cli(), ["--help"])
        assert result.exit_code == 0, result.output
        assert "validate" in result.output, result.output
        """
    )
    # get_cli() seeds default model settings under DATA_DESIGNER_HOME; keep that off the user's home.
    home = tmp_path_factory.mktemp("data-designer-home")
    return probe_imports(probes, DUCKDB_MODULES, extra_env={"DATA_DESIGNER_HOME": str(home)}, timeout=120)


@pytest.mark.parametrize("module", READER_MODULES)
def test_importing_reader_modules_does_not_load_duckdb(module: str, duckdb_probes: dict[str, ProbeOutcome]) -> None:
    outcome = duckdb_probes[module]
    assert outcome.ok, outcome.report()


def test_building_cli_help_does_not_load_duckdb(duckdb_probes: dict[str, ProbeOutcome]) -> None:
    outcome = duckdb_probes[CLI_HELP]
    assert outcome.ok, outcome.report()
