# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the NGC API key secret helpers."""

from typing import cast

import pytest
from fastapi import HTTPException
from nhx.common.auth import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.config import HelixConfig
from nhx.common.entities.client import EntityClient
from nhx.core.secrets.api.v2.secrets.endpoints import access_secret
from nhx.core.secrets.api.v2.secrets.ngc_api_key import (
    get_default_ngc_api_key,
    is_default_ngc_api_key,
    is_default_ngc_api_key_configured,
)
from nhx.core.secrets.entities import HelixSecret


@pytest.fixture
def platform_config() -> HelixConfig:
    """Default HelixConfig for NGC API key secret (system workspace, ngc-api-key name)."""
    return HelixConfig(  # type: ignore[abstract]
        ngc_api_key_secret="system/ngc-api-key",
        ngc_api_key_env_var="NGC_API_KEY",
    )


class TestIsDefaultNgcApiKey:
    """Tests for is_default_ngc_api_key."""

    def test_returns_true_when_workspace_and_name_match_config(self, platform_config: HelixConfig) -> None:
        assert is_default_ngc_api_key(platform_config, "system", "ngc-api-key") is True

    def test_returns_false_when_workspace_mismatch(self, platform_config: HelixConfig) -> None:
        assert is_default_ngc_api_key(platform_config, "default", "ngc-api-key") is False

    def test_returns_false_when_name_mismatch(self, platform_config: HelixConfig) -> None:
        assert is_default_ngc_api_key(platform_config, "system", "other-secret") is False

    def test_returns_false_when_both_mismatch(self, platform_config: HelixConfig) -> None:
        assert is_default_ngc_api_key(platform_config, "default", "other-secret") is False


class TestIsDefaultNgcApiKeyConfigured:
    """Tests for is_default_ngc_api_key_configured."""

    def test_returns_true_when_env_var_set(self, platform_config: HelixConfig, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NGC_API_KEY", "test-ngc-key-value")
        assert is_default_ngc_api_key_configured(platform_config) is True

    def test_returns_false_when_env_var_unset(
        self, platform_config: HelixConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NGC_API_KEY", raising=False)
        assert is_default_ngc_api_key_configured(platform_config) is False

    def test_returns_false_when_env_var_empty(
        self, platform_config: HelixConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NGC_API_KEY", "")
        assert is_default_ngc_api_key_configured(platform_config) is False

    def test_uses_config_env_var_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NGC_API_KEY", raising=False)
        monkeypatch.setenv("CUSTOM_NGC_KEY", "custom-key")
        config = HelixConfig(  # type: ignore[abstract]
            ngc_api_key_secret="system/ngc-api-key",
            ngc_api_key_env_var="CUSTOM_NGC_KEY",
        )
        assert is_default_ngc_api_key_configured(config) is True


class TestGetDefaultNgcApiKey:
    """Tests for get_default_ngc_api_key."""

    def test_returns_secret_with_env_value(self, platform_config: HelixConfig, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NGC_API_KEY", "test-ngc-key-value")
        secret = get_default_ngc_api_key(platform_config)
        assert isinstance(secret, HelixSecret)
        assert secret.name == "ngc-api-key"
        assert secret.workspace == "system"
        assert secret.description == "Default NGC API key secret for the platform"
        assert secret._data == "test-ngc-key-value"

    def test_raises_value_error_when_env_var_unset(
        self, platform_config: HelixConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NGC_API_KEY", raising=False)
        with pytest.raises(ValueError, match="NGC API key not found in environment variable NGC_API_KEY"):
            get_default_ngc_api_key(platform_config)

    def test_uses_config_env_var_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CUSTOM_NGC_KEY", "custom-key")
        config = HelixConfig(  # type: ignore[abstract]
            ngc_api_key_secret="system/ngc-api-key",
            ngc_api_key_env_var="CUSTOM_NGC_KEY",
        )
        secret = get_default_ngc_api_key(config)
        assert secret._data == "custom-key"


class _UndeclaredJobAuth:
    """A Job's workload token whose step declared no Secrets."""

    principal = Principal(id="docker-runtime", verified_workload_delegation=True)

    def workload_service_attributes(self, service: str) -> dict[str, object]:
        return {}


class TestDefaultNgcApiKeyForUndeclaredJob:
    """A Job reading the default key it did not declare: missing is 404, present is 403."""

    async def test_unconfigured_key_is_not_found(
        self, platform_config: HelixConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NGC_API_KEY", raising=False)
        with pytest.raises(HTTPException) as exc:
            await access_secret(
                name="ngc-api-key",
                workspace="system",
                entity_store=cast(EntityClient, None),
                auth_client=cast(AuthClient, _UndeclaredJobAuth()),
                platform_config=platform_config,
            )
        assert exc.value.status_code == 404

    async def test_configured_key_is_forbidden(
        self, platform_config: HelixConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NGC_API_KEY", "test-ngc-key-value")
        with pytest.raises(HTTPException) as exc:
            await access_secret(
                name="ngc-api-key",
                workspace="system",
                entity_store=cast(EntityClient, None),
                auth_client=cast(AuthClient, _UndeclaredJobAuth()),
                platform_config=platform_config,
            )
        assert exc.value.status_code == 403
