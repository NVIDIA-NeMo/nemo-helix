# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for auth service configuration."""

from pathlib import Path

import pytest
from nhx.common.config import AuthConfig, Configuration
from nhx.core.auth.config import AuthServiceConfig
from pydantic import ValidationError

RETIRED_SETTINGS = {
    "embedded_pdp_auto_build_wasm": False,
    "embedded_pdp_cpu_limit": 50,
    "embedded_pdp_memory_limit_mb": 32,
}


def test_auth_config_defaults():
    """Test default auth config."""

    cfg = AuthServiceConfig()

    # Shared config defaults
    assert cfg.enabled is False
    assert cfg.policy_decision_point_base_url == "http://localhost:8080"

    # Auth service specific defaults
    assert cfg.policy_decision_point_provider == "embedded"
    assert cfg.policy_decision_point_request_timeout_seconds == 5
    assert cfg.policy_data_refresh_on_request is False
    assert cfg.admin_email is None
    assert cfg.default_workspace == "default"


@pytest.mark.parametrize(
    "relative_path",
    [
        "packages/nhx_platform/config/local.yaml",
        "packages/nhx_platform_runner/src/nhx/platform_runner/config/local.yaml",
    ],
    ids=["source-platform", "bundled-runner"],
)
def test_local_bootstrap_profiles_load_with_current_auth_settings(repo_root: Path, relative_path: str):
    settings = Configuration.get_global_settings_from_file(str(repo_root / relative_path))
    config = AuthServiceConfig.model_validate(settings["auth"])
    assert config.policy_decision_point_provider == "embedded"
    assert config.policy_data_refresh_on_request is False


def test_default_workspace_custom():
    """Test custom default workspace."""

    cfg = AuthServiceConfig(default_workspace="my-workspace")

    assert cfg.default_workspace == "my-workspace"


@pytest.mark.parametrize("model", [AuthConfig, AuthServiceConfig])
def test_retired_settings_are_absent_from_schema(model):
    assert (RETIRED_SETTINGS.keys() | {"bundle_cache_seconds"}).isdisjoint(model.model_json_schema()["properties"])


@pytest.mark.parametrize("model", [AuthConfig, AuthServiceConfig])
@pytest.mark.parametrize(
    "name,value", [*RETIRED_SETTINGS.items(), ("bundle_cache_seconds", 0), ("bundle_cache_seconds", 5)]
)
@pytest.mark.parametrize("source", ["document", "environment", "lowercase-environment", "dotenv"])
def test_retired_settings_are_not_silently_ignored(monkeypatch, tmp_path, model, name, value, source):
    key = f"NHX_AUTH_{name.upper()}"
    data = {}
    env_file = tmp_path / ".env"
    if source == "document":
        data[name] = value
    elif source == "dotenv":
        env_file.write_text(f"{key.lower()}={value}\n")
    else:
        monkeypatch.setenv(key.lower() if source == "lowercase-environment" else key, str(value))
    guidance = (
        "policy_data_refresh_on_request"
        if name == "bundle_cache_seconds"
        else "use service/container CPU and memory limits"
    )
    with pytest.raises(ValidationError, match=guidance) as error:
        if source == "dotenv":
            model(_env_file=env_file)
        else:
            model.model_validate(data)
    assert name in str(error.value)
