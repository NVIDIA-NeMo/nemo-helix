# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A sandbox profile's ``egress_verification`` on its way from Helm values to the evals config.

Helm values are YAML 1.1: a bare ``off`` is the boolean false there, and that is what the chart then renders
into the platform config. Only the quoted string reaches the profile as ``off``.
"""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from nemo_evals.config import EvaluatorConfig
from nemo_helix_plugin.config import Configuration
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[3]
CHART = ROOT / "k8s" / "helm"
GUIDE = ROOT / "docs/set-up/helm/harbor-sandbox-profiles.mdx"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")

# The chart writes evals.runs.harbor only beside the sandbox cluster and the builder.
VALUES = """
sandboxClusterCapable: true
builder:
  enabled: true
platformConfig:
  evals:
    runs:
      harbor:
        sandbox_profiles:
          harbor-unenforced:
            egress_verification: {value}
"""


def _rendered_settings(tmp_path: Path, value: str) -> dict:
    """The platform config the chart renders for a profile whose values say ``egress_verification: <value>``."""
    values = tmp_path / "values.yaml"
    values.write_text(VALUES.format(value=value))
    command = ["helm", "template", "t", str(CHART), "--show-only", "templates/platform-configmap.yaml"]
    rendered = subprocess.run([*command, "-f", str(values)], check=True, capture_output=True, text=True).stdout
    return yaml.safe_load(yaml.safe_load(rendered)["data"]["config.yaml"])


def _profiles(settings: dict) -> dict:
    harbor = Configuration.global_settings_to_service_config(settings, EvaluatorConfig).runs.harbor
    assert harbor is not None
    return harbor.sandbox_profiles


def test_quoted_off_in_helm_values_turns_the_check_off(tmp_path: Path) -> None:
    profiles = _profiles(_rendered_settings(tmp_path, '"off"'))

    assert profiles["harbor-unenforced"].egress_verification == "off"
    assert profiles["harbor-standard"].egress_verification == "strict"


def test_bare_off_in_helm_values_is_refused_with_how_to_write_it(tmp_path: Path) -> None:
    settings = _rendered_settings(tmp_path, "off")

    assert settings["evals"]["runs"]["harbor"]["sandbox_profiles"]["harbor-unenforced"]["egress_verification"] is False
    with pytest.raises(ValidationError, match='write "off" in quotes'):
        _profiles(settings)


def test_the_guide_writes_off_the_way_helm_keeps_it() -> None:
    """Every ``egress_verification`` setting the guide shows survives YAML as the string."""
    shown = [line for line in GUIDE.read_text().splitlines() if "egress_verification:" in line]
    assert shown, "the guide no longer shows the setting"
    for line in shown:
        for snippet in line.split("`"):
            if snippet.startswith("egress_verification:"):
                assert yaml.safe_load(snippet) == {"egress_verification": "off"}, snippet
