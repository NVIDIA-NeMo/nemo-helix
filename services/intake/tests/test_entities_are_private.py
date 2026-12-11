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
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

_PRIVATE_MODULE = "nhx.intake.entities"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_INTAKE_SERVICE = _REPO_ROOT / "services" / "intake"
_VENDORED_DIRS = {".git", ".venv", "node_modules", "__pycache__", "site-packages"}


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


def _python_files() -> Iterator[Path]:
    """Every Python file in the repo: the tracked ones when git is available, else a filesystem walk."""
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"], cwd=_REPO_ROOT, capture_output=True, check=True
        ).stdout.decode()
        yield from (_REPO_ROOT / name for name in listed.split("\0") if name)
    except (OSError, subprocess.CalledProcessError):
        yield from (
            path
            for path in _REPO_ROOT.rglob("*.py")
            if not _VENDORED_DIRS.intersection(path.relative_to(_REPO_ROOT).parts)
        )


def test_nothing_outside_intake_imports_its_stored_entities() -> None:
    offenders: list[str] = []
    for path in _python_files():
        if _INTAKE_SERVICE in path.parents or not path.is_file():
            continue
        source = path.read_text(encoding="utf-8", errors="ignore")
        if "nhx.intake" not in source:
            continue
        offenders.extend(f"{path.relative_to(_REPO_ROOT)}:{line}" for line in _imports_private_entities(source))

    assert not offenders, (
        f"{_PRIVATE_MODULE} is private to services/intake. Import the typed client from "
        f"nemo_helix_plugin.intake instead, which uses the API's names. Found: {sorted(offenders)}"
    )
