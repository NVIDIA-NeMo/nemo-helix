# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import sys
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
import yaml
from nemo_helix_plugin.config import NemoHelixConfig, Runtime
from nhx.common.config import AuthConfig, Configuration
from nhx.common.config.base import (
    OIDCConfidentialClientConfig,
    OIDCConfig,
    OIDCPublicClientConfig,
    OIDCServerSessionsConfig,
    OIDCWorkloadConfig,
)
from pydantic import BaseModel, ValidationError


def test_oidc_profiles_are_independently_optional() -> None:
    config = OIDCConfig()

    assert config.public_client is None
    assert config.confidential_client is None
    assert config.server_sessions is None
    assert config.workload is None


def test_oidc_public_client_accepts_provider_overrides() -> None:
    config = OIDCConfig(
        public_client=OIDCPublicClientConfig(
            client_id="nhx-public",
            bearer_token_source="access_token",
            device_authorization_requires_device_id=True,
            device_authorization_display_name="NeMo Helix CLI",
            device_token_request_includes_scope=False,
        )
    )

    assert config.public_client is not None
    assert config.public_client.client_id == "nhx-public"
    assert config.public_client.bearer_token_source == "access_token"
    assert config.public_client.device_authorization_requires_device_id is True
    assert config.public_client.device_authorization_display_name == "NeMo Helix CLI"
    assert config.public_client.device_token_request_includes_scope is False
    assert config.public_client.refresh_token_includes_scope is False


def test_oidc_clients_accept_refresh_token_includes_scope_opt_in() -> None:
    config = OIDCConfig(
        public_client=OIDCPublicClientConfig(
            client_id="nhx-public",
            server_side_sessions=True,
            refresh_token_includes_scope=True,
        ),
        confidential_client=OIDCConfidentialClientConfig(
            client_id="nhx-confidential",
            client_secret_env_var="NHX_OIDC_CLIENT_SECRET",
            login_redirect_uri="https://gateway.example/apis/auth/v2/login/callback",
            refresh_token_includes_scope=True,
        ),
        server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
    )

    assert config.public_client is not None
    assert config.public_client.refresh_token_includes_scope is True
    assert config.confidential_client is not None
    assert config.confidential_client.refresh_token_includes_scope is True


def test_oidc_confidential_client_defaults_refresh_token_includes_scope_false() -> None:
    client = OIDCConfidentialClientConfig(
        client_id="nhx-confidential",
        client_secret_env_var="NHX_OIDC_CLIENT_SECRET",
        login_redirect_uri="https://gateway.example/apis/auth/v2/login/callback",
    )

    assert client.refresh_token_includes_scope is False


def test_oidc_confidential_client_requires_secret_references_and_redirect() -> None:
    with pytest.raises(ValidationError, match="client_secret_env_var"):
        OIDCConfidentialClientConfig.model_validate(
            {
                "client_id": "nemo-helix-user",
                "login_redirect_uri": "https://gateway.example/apis/auth/v2/login/callback",
            }
        )


def test_oidc_interactive_clients_must_have_distinct_ids() -> None:
    with pytest.raises(ValidationError, match="different client_id"):
        OIDCConfig(
            public_client=OIDCPublicClientConfig(client_id="same"),
            confidential_client=OIDCConfidentialClientConfig(
                client_id="same",
                client_secret_env_var="NHX_OIDC_CLIENT_SECRET",
                login_redirect_uri="https://gateway.example/apis/auth/v2/login/callback",
            ),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
        )


def test_oidc_interactive_clients_share_validation_scope_prefix() -> None:
    with pytest.raises(ValidationError, match="same scope_prefix"):
        OIDCConfig(
            public_client=OIDCPublicClientConfig(client_id="public", scope_prefix="public/"),
            confidential_client=OIDCConfidentialClientConfig(
                client_id="confidential",
                client_secret_env_var="NHX_OIDC_CLIENT_SECRET",
                login_redirect_uri="https://gateway.example/apis/auth/v2/login/callback",
                scope_prefix="confidential/",
            ),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
        )


def test_oidc_public_client_defaults_to_direct_sessions() -> None:
    config = OIDCConfig(public_client=OIDCPublicClientConfig(client_id="public"))

    assert config.public_client is not None
    assert config.public_client.server_side_sessions is False
    assert config.server_sessions is None


def test_oidc_brokered_public_client_requires_server_session_key() -> None:
    with pytest.raises(ValidationError, match="server_sessions.encryption_key_env_var"):
        OIDCConfig(public_client=OIDCPublicClientConfig(client_id="public", server_side_sessions=True))


@pytest.mark.parametrize("token_endpoint", ["http://idp.example/token", "//idp.example/token", "https:///token"])
def test_only_brokered_public_clients_require_https_token_endpoint(token_endpoint: str) -> None:
    direct_client = OIDCPublicClientConfig(client_id="public", token_endpoint=token_endpoint)
    assert direct_client.token_endpoint == token_endpoint

    with pytest.raises(ValidationError, match="Brokered public OIDC token_endpoint must be an HTTPS URL"):
        OIDCPublicClientConfig(client_id="public", server_side_sessions=True, token_endpoint=token_endpoint)


def test_oidc_confidential_client_requires_server_session_key() -> None:
    confidential = OIDCConfidentialClientConfig(
        client_id="confidential",
        client_secret_env_var="NHX_OIDC_CLIENT_SECRET",
        login_redirect_uri="https://gateway.example/apis/auth/v2/login/callback",
    )

    with pytest.raises(ValidationError, match="server_sessions.encryption_key_env_var"):
        OIDCConfig(confidential_client=confidential)


def test_oidc_confidential_client_rejects_legacy_session_key_location() -> None:
    with pytest.raises(ValidationError, match="server_sessions.encryption_key_env_var"):
        OIDCConfidentialClientConfig.model_validate(
            {
                "client_id": "confidential",
                "client_secret_env_var": "NHX_OIDC_CLIENT_SECRET",
                "session_encryption_key_env_var": "NHX_AUTH_SESSION_ENCRYPTION_KEY",
                "login_redirect_uri": "https://gateway.example/apis/auth/v2/login/callback",
            }
        )


@pytest.mark.parametrize("token_endpoint", ["http://idp.example/token", "//idp.example/token", "https:///token"])
def test_oidc_confidential_client_requires_https_token_endpoint(token_endpoint: str) -> None:
    with pytest.raises(ValidationError, match="Confidential OIDC token_endpoint must be an HTTPS URL"):
        OIDCConfidentialClientConfig(
            client_id="confidential",
            client_secret_env_var="NHX_OIDC_CLIENT_SECRET",
            login_redirect_uri="https://gateway.example/apis/auth/v2/login/callback",
            token_endpoint=token_endpoint,
        )


def test_oidc_server_sessions_do_not_enable_public_broker_by_presence() -> None:
    config = OIDCConfig(
        public_client=OIDCPublicClientConfig(client_id="public"),
        server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
    )

    assert config.public_client is not None
    assert config.public_client.server_side_sessions is False


def test_oidc_workload_profile_presence_enables_workload_configuration() -> None:
    config = OIDCConfig(workload=OIDCWorkloadConfig(client_id="nemo-workload", audience="nemo-helix"))

    assert config.workload is not None
    assert config.workload.client_id == "nemo-workload"
    assert config.workload.audience == "nemo-helix"


def test_oidc_workload_accepts_mapping_without_platform_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "nhx.platform_runner.registry", None)
    config = OIDCWorkloadConfig(
        client_id="nemo-workload",
        kubernetes_service_accounts={"system:serviceaccount:aire-dev:openshell": "openshell-credential-driver"},
    )

    assert config.kubernetes_service_accounts == {
        "system:serviceaccount:aire-dev:openshell": "openshell-credential-driver"
    }
    assert OIDCWorkloadConfig(client_id="nemo-workload").kubernetes_service_accounts == {}


def test_kubernetes_service_accounts_can_share_a_service_identity() -> None:
    accounts = {
        "system:serviceaccount:blue:gateway": "openshell-credential-driver",
        "system:serviceaccount:green:gateway": "openshell-credential-driver",
    }
    config = OIDCWorkloadConfig(client_id="nemo-workload", kubernetes_service_accounts=accounts)
    assert config.kubernetes_service_accounts == accounts


@pytest.mark.parametrize(
    "service_name", ["jobs", "auth", "model-metadata", "platform-seed", "plugin-service", "plugin-middleware"]
)
def test_oidc_workload_rejects_reserved_name(service_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from nhx.common.auth import service_principals

    def discover(group: str) -> dict[str, EntryPoint]:
        name = {"nemo.services": "plugin-service", "nemo.inference_middleware": "plugin-middleware"}[group]
        return {name: EntryPoint(name=name, value="not_imported:Plugin", group=group)}

    monkeypatch.setattr(service_principals, "discover_entry_points", discover)
    with pytest.raises(ValidationError, match=f"NeMo Helix itself uses cannot be mapped: {service_name}"):
        OIDCWorkloadConfig(
            client_id="nemo-workload",
            kubernetes_service_accounts={"system:serviceaccount:aire-dev:openshell": service_name},
        )


def test_oidc_workload_mapping_fails_closed_on_discovery_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from nhx.common.auth import service_principals

    def unavailable(group: str) -> None:
        raise ImportError(f"cannot discover {group}")

    monkeypatch.setattr(service_principals, "discover_entry_points", unavailable)

    with pytest.raises(ValidationError, match="cannot discover NeMo Helix service names"):
        OIDCWorkloadConfig(
            client_id="nemo-workload",
            kubernetes_service_accounts={"system:serviceaccount:aire-dev:openshell": "openshell-credential-driver"},
        )


@pytest.mark.parametrize(
    ("username", "service_name", "message"),
    [
        ("openshell", "openshell-credential-driver", "not a Kubernetes service account username"),
        ("system:serviceaccount:aire-dev", "openshell-credential-driver", "not a Kubernetes service account username"),
        ("system:serviceaccount:aire-dev:openshell:x", "openshell-credential-driver", "not a Kubernetes service"),
        ("system:node:worker-1", "openshell-credential-driver", "not a Kubernetes service account username"),
        ("system:serviceaccount:aire-dev:openshell", "service:openshell-credential-driver", "not a service name"),
        ("system:serviceaccount:aire-dev:openshell", " openshell-credential-driver", "not a service name"),
        ("system:serviceaccount:aire-dev:openshell", "", "not a service name"),
        ("system:serviceaccount:aire-dev:default", "openshell-credential-driver", "default service account"),
    ],
)
def test_oidc_workload_refuses_malformed_service_account_mappings(
    username: str, service_name: str, message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        OIDCWorkloadConfig(client_id="nemo-workload", kubernetes_service_accounts={username: service_name})


@pytest.mark.parametrize("enabled", [True, False])
def test_oidc_workload_accepts_deprecated_token_review_toggle(enabled: bool) -> None:
    with pytest.warns(FutureWarning, match="deprecated and ignored"):
        config = OIDCWorkloadConfig.model_validate(
            {"client_id": "nemo-workload", "kubernetes_token_review_enabled": enabled}
        )
    assert config.client_id == "nemo-workload"
    assert "kubernetes_token_review_enabled" not in config.model_dump()
    assert "kubernetes_token_review_enabled" not in config.model_json_schema()["properties"]


@pytest.mark.parametrize("enabled", [None, True, False])
def test_retained_helm_workload_config_loads_from_platform_yaml(tmp_path: Path, enabled: bool | None) -> None:
    workload: dict[str, object] = {
        "client_id": "nemo-workload",
        "token_private_key_file": str(tmp_path / "workload.pem"),
    }
    if enabled is not None:
        workload["kubernetes_token_review_enabled"] = enabled
    helm_values = {"platformConfig": {"auth": {"enabled": True, "oidc": {"workload": workload}}}}
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(helm_values["platformConfig"]))
    settings = Configuration.get_global_settings_from_file(str(config_path))
    if enabled is None:
        config = Configuration.global_settings_to_service_config(settings, AuthConfig)
    else:
        with pytest.warns(FutureWarning, match="deprecated and ignored"):
            config = Configuration.global_settings_to_service_config(settings, AuthConfig)
    assert config.enabled is True
    assert config.oidc.workload is not None
    assert config.oidc.workload.client_id == "nemo-workload"
    assert "kubernetes_token_review_enabled" not in config.oidc.workload.model_dump()


def test_oidc_workload_still_rejects_unknown_settings() -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        OIDCWorkloadConfig.model_validate({"client_id": "nemo-workload", "unknown_setting": True})


@pytest.mark.parametrize(
    ("removed_field", "replacement"),
    [
        ("client_id", "public_client.client_id or confidential_client.client_id"),
        ("client_authentication", "public_client or confidential_client"),
        ("session_encryption_key_env_var", "server_sessions.encryption_key_env_var"),
        ("workload_client_id", "workload.client_id"),
        ("workload_kubernetes_token_review_enabled", "workload"),
    ],
)
def test_oidc_removed_flat_fields_have_exact_migration_error(removed_field: str, replacement: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        OIDCConfig.model_validate({removed_field: "removed"})

    assert f"{removed_field} -> {replacement}" in str(exc_info.value)
    assert "Removed auth.oidc fields must use explicit client profiles" in str(exc_info.value)


def test_oidc_bearer_token_source_rejects_unknown_values() -> None:
    with pytest.raises(ValidationError, match="bearer_token_source"):
        OIDCPublicClientConfig.model_validate({"client_id": "public", "bearer_token_source": "refresh_token"})


def test_advertised_base_url_defaults_to_connection_base_url() -> None:
    config = NemoHelixConfig(runtime=Runtime.NONE, base_url="http://nemo-api:8080")

    assert config.effective_advertised_base_url == "http://nemo-api:8080"


def test_advertised_base_url_can_override_connection_base_url() -> None:
    config = NemoHelixConfig(
        runtime=Runtime.NONE,
        base_url="http://nemo-api:8080",
        advertised_base_url="https://127.0.0.1:18082",
    )

    assert config.effective_advertised_base_url == "https://127.0.0.1:18082"


def test_unix_connection_base_url_requires_an_advertised_http_url_for_client_discovery() -> None:
    config = NemoHelixConfig(runtime=Runtime.NONE, base_url="unix:///tmp/nemo-helix.sock")

    with pytest.raises(ValueError, match="advertised_base_url must be configured"):
        _ = config.effective_advertised_base_url

    advertised_config = NemoHelixConfig(
        runtime=Runtime.NONE,
        base_url="unix:///tmp/nemo-helix.sock",
        advertised_base_url="https://gateway.example",
    )
    assert advertised_config.effective_advertised_base_url == "https://gateway.example"


def test_platform_base_urls_are_normalized_and_preserve_path_prefixes() -> None:
    config = NemoHelixConfig(
        runtime=Runtime.NONE,
        base_url="http://nemo-api:8080/platform/",
        advertised_base_url="https://gateway.example/helix/",
    )

    assert config.base_url == "http://nemo-api:8080/platform"
    assert config.effective_advertised_base_url == "https://gateway.example/helix"


@pytest.mark.parametrize(
    "url",
    [
        "gateway.example",
        "ftp://gateway.example",
        "https://gateway.example?from=test",
        "https://gateway.example#fragment",
    ],
)
def test_platform_base_urls_reject_invalid_origins(url: str) -> None:
    with pytest.raises(ValidationError, match="absolute HTTP|query string"):
        NemoHelixConfig(runtime=Runtime.NONE, advertised_base_url=url)


def test_oidc_profiles_load_from_nested_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NHX_AUTH_OIDC__PUBLIC_CLIENT__CLIENT_ID", "public-from-env")
    monkeypatch.setenv("NHX_AUTH_OIDC__SERVER_SESSIONS__ENCRYPTION_KEY_ENV_VAR", "SESSION_KEY")
    monkeypatch.setenv("NHX_AUTH_OIDC__WORKLOAD__CLIENT_ID", "workload-from-env")
    monkeypatch.setenv("NHX_AUTH_OIDC__WORKLOAD__TOKEN_PRIVATE_KEY_FILE", "/tmp/workload.pem")

    config = AuthConfig()

    assert config.oidc.public_client is not None
    assert config.oidc.public_client.client_id == "public-from-env"
    assert config.oidc.server_sessions is not None
    assert config.oidc.server_sessions.encryption_key_env_var == "SESSION_KEY"
    assert config.oidc.workload is not None
    assert config.oidc.workload.client_id == "workload-from-env"


@pytest.mark.parametrize("settings", [{}, {"token_exchange": False}, {"token_exchange": True}])
def test_oidc_external_exchange_is_public_client_opt_in(settings: dict[str, bool]) -> None:
    config = OIDCConfig.model_validate(
        {
            "enabled": True,
            "issuer": "https://idp.example.com",
            "audience": "helix-api",
            "public_client": {"client_id": "public", **settings},
        }
    )
    assert config.token_exchange_client_id == ("public" if settings.get("token_exchange") else None)


# Bare names every nested auth profile declares a field for: none of them may reach AuthConfig.
_UNPREFIXED_AUTH_ENV = {
    "ENABLED": "true",
    "ISSUER": "https://unprefixed.example.com",
    "AUDIENCE": "unprefixed-audience",
    "ADDITIONAL_AUDIENCES": '["unprefixed-audience"]',
    "CLIENT_ID": "unprefixed-client",
    "DEFAULT_SCOPES": "unprefixed",
    "TOKEN_ENDPOINT": "https://unprefixed.example.com/token",
    "PRIVATE_KEY_FILE": "/unprefixed/key.pem",
    "KEY_ID": "unprefixed-key",
    "ENCRYPTION_KEY_ENV_VAR": "UNPREFIXED_KEY",
    "ACCEPTED_FORMATS": "jwt",
}


def test_auth_profiles_ignore_unprefixed_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in _UNPREFIXED_AUTH_ENV.items():
        monkeypatch.setenv(name, value)

    config = AuthConfig()

    assert config.oidc == OIDCConfig.model_validate({})
    assert config.oidc.enabled is False
    assert config.oidc.audience is None
    assert config.token_signing.private_key_file is None
    assert config.token_signing.key_id == "nemo-helix-signing"
    assert config.access_keys.enabled is False


@pytest.mark.parametrize(
    "profile",
    [
        OIDCPublicClientConfig,
        OIDCConfidentialClientConfig,
        OIDCServerSessionsConfig,
        OIDCWorkloadConfig,
    ],
)
def test_oidc_client_profiles_require_their_fields_explicitly(
    monkeypatch: pytest.MonkeyPatch, profile: type[BaseModel]
) -> None:
    for name, value in _UNPREFIXED_AUTH_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CLIENT_SECRET_ENV_VAR", "UNPREFIXED_SECRET")
    monkeypatch.setenv("LOGIN_REDIRECT_URI", "https://unprefixed.example.com/callback")

    with pytest.raises(ValidationError):
        profile.model_validate({})


def test_auth_profiles_still_load_from_prefixed_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NHX_AUTH_OIDC__ENABLED", "true")
    monkeypatch.setenv("NHX_AUTH_OIDC__ISSUER", "https://idp.example.com")
    monkeypatch.setenv("NHX_AUTH_OIDC__AUDIENCE", "s:helix")
    monkeypatch.setenv("NHX_AUTH_OIDC__PUBLIC_CLIENT", '{"client_id": "helix-cli", "bearer_token_source": "id_token"}')
    monkeypatch.setenv("NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE", "/etc/nhx/key.pem")
    monkeypatch.setenv("NHX_AUTH_ACCESS_KEYS__ENABLED", "true")
    monkeypatch.setenv("NHX_AUTH_ACCESS_KEYS__ACCEPTED_FORMATS", "jwt")

    config = AuthConfig()

    assert config.oidc.audience == "s:helix"
    assert config.oidc.public_client is not None
    assert config.oidc.public_client.client_id == "helix-cli"
    assert config.token_signing.private_key_file == "/etc/nhx/key.pem"
    assert config.access_keys.enabled is True
    assert config.access_keys.accepted_formats == ["jwt"]


@pytest.mark.parametrize(
    "settings",
    [
        {"oidc": {"unknown": 1}},
        {"oidc": {"public_client": {"client_id": "helix-cli", "unknown": 1}}},
        {"token_signing": {"unknown": 1}},
        {"access_keys": {"unknown": 1}},
    ],
)
def test_auth_profiles_still_reject_unknown_keys(settings: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AuthConfig.model_validate(settings)
