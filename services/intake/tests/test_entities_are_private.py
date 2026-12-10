# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Guard: Intake's stored entities are private to the Intake service.

``nhx.intake.entities`` describes the entity-store rows Intake persists. Its names and table layout can
change (the stored ``Experiment``/``ExperimentGroup`` names are being swapped to match the API), so
nothing outside ``services/intake`` may import it. Plugins and other services use the typed client in
``nemo_helix_plugin.intake``, which speaks the API's names over HTTP.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_PRIVATE_MODULE = "nhx.intake.entities"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCANNED_ROOTS = ("services", "plugins", "packages")
_INTAKE_SERVICE = _REPO_ROOT / "services" / "intake"
_SKIPPED_DIRS = {".venv", "node_modules", "__pycache__", "site-packages", "dist", "build"}


def _imports_private_entities(source: str) -> list[int]:
    """Line numbers of imports that reach ``nhx.intake.entities`` or one of its submodules."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(
                alias.name == _PRIVATE_MODULE or alias.name.startswith(f"{_PRIVATE_MODULE}.") for alias in node.names
            ):
                lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
            if node.module == _PRIVATE_MODULE or node.module.startswith(f"{_PRIVATE_MODULE}."):
                lines.append(node.lineno)
            elif node.module == "nhx.intake" and any(alias.name == "entities" for alias in node.names):
                lines.append(node.lineno)
    return lines


@pytest.mark.parametrize(
    "source",
    [
        "from nhx.intake.entities.experiments import ExperimentGroup",
        "from nhx.intake.entities import experiments",
        "from nhx.intake import entities",
        "import nhx.intake.entities.experiments",
        "def f():\n    from nhx.intake.entities.experiments import Experiment\n",
    ],
)
def test_matcher_detects_private_entity_imports(source: str) -> None:
    assert _imports_private_entities(source)


@pytest.mark.parametrize(
    "source",
    [
        "from nemo_helix_plugin.intake.client import AsyncIntakeClient",
        "from nhx.intake.spans.api.dependencies import SpansServiceDep",
        "from nhx.intake import spans",
        "import nhx.intake.entity_helpers",
    ],
)
def test_matcher_ignores_other_imports(source: str) -> None:
    assert not _imports_private_entities(source)


def test_nothing_outside_intake_imports_its_stored_entities() -> None:
    offenders: list[str] = []
    for root in _SCANNED_ROOTS:
        for path in (_REPO_ROOT / root).rglob("*.py"):
            relative_parts = path.relative_to(_REPO_ROOT).parts
            if _SKIPPED_DIRS.intersection(relative_parts) or _INTAKE_SERVICE in path.parents:
                continue
            source = path.read_text(encoding="utf-8", errors="ignore")
            if _PRIVATE_MODULE not in source and "nhx.intake" not in source:
                continue
            offenders.extend(f"{path.relative_to(_REPO_ROOT)}:{line}" for line in _imports_private_entities(source))

    assert not offenders, (
        f"{_PRIVATE_MODULE} is private to services/intake. Import the typed client from "
        f"nemo_helix_plugin.intake instead, which uses the API's names. Found: {sorted(offenders)}"
    )
