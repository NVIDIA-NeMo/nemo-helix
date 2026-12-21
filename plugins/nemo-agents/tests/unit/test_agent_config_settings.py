# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Guardrails for the harness settings shipped in example and template agent configs.

Harness adapters declare a closed set of settings and reject anything else at
startup, so a shipped config that sets an undeclared key is a config that cannot
start. The Hermes adapter, for example, declares ``max_tokens`` and
``reasoning_config`` as settings and rejects a model-block ``max_tokens`` being
moved under ``settings`` for a harness that does not declare it.

These tests read the installed adapter manifests, so they only run where the
Fabric adapters are installed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).parents[4]
ADAPTER_ROOT = REPO_ROOT / ".venv/share/nemo-fabric/adapters"
EXAMPLE_CONFIGS = sorted((REPO_ROOT / "plugins/nemo-agents/examples/nemo-agent-config").glob("*.yaml"))
TEMPLATE_CONFIG = (
    REPO_ROOT / "packages/nemo_helix_ext/src/nemo_helix_ext/skills/nemo-agent-config/references/templates/agent.yaml"
)

pytestmark = pytest.mark.skipif(
    not ADAPTER_ROOT.is_dir(),
    reason="Fabric adapter manifests are not installed",
)


def _declared_settings(kind: str) -> set[str]:
    manifest = ADAPTER_ROOT / kind / f"{kind}.fabric-adapter.json"
    if not manifest.is_file():
        pytest.skip(f"no adapter manifest for harness kind {kind!r}")
    schema = json.loads(manifest.read_text(encoding="utf-8")).get("settings_schema") or {}
    return set((schema.get("properties") or {}).keys())


def _settings_by_harness(path: Path) -> dict[str, list[str]]:
    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    found: dict[str, list[str]] = {}
    for harness in (document.get("harnesses") or {}).values():
        settings = harness.get("settings") or {}
        if settings:
            found[harness["kind"]] = sorted(settings)
    return found


@pytest.mark.parametrize("config_path", [*EXAMPLE_CONFIGS, TEMPLATE_CONFIG], ids=lambda path: path.name)
def test_shipped_settings_are_declared_by_the_adapter(config_path: Path) -> None:
    for kind, keys in _settings_by_harness(config_path).items():
        undeclared = sorted(set(keys) - _declared_settings(kind))
        assert not undeclared, f"{config_path.name}: {kind} does not declare settings {undeclared}"


@pytest.mark.parametrize("config_path", [*EXAMPLE_CONFIGS, TEMPLATE_CONFIG], ids=lambda path: path.name)
def test_shipped_configs_leave_a_reasoning_budget(config_path: Path) -> None:
    """A tool-using agent config must not cap reasoning models below the working floor.

    At 512 tokens a reasoning model spends the whole budget thinking and returns an
    empty or unstructured answer, and the Hermes adapter's own default for
    ``reasoning_config.effort`` is ``none``, which suppresses tool selection.
    """
    document = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    for name, harness in (document.get("harnesses") or {}).items():
        if harness.get("kind") != "hermes":
            continue
        settings = harness.get("settings") or {}
        max_tokens = settings.get("max_tokens") or (harness.get("model") or {}).get("max_tokens")
        if max_tokens is not None:
            assert max_tokens >= 1024, f"{config_path.name}: hermes {name} caps max_tokens at {max_tokens}"
        effort = (settings.get("reasoning_config") or {}).get("effort")
        if effort is not None:
            assert effort != "none", f"{config_path.name}: hermes {name} disables reasoning"
