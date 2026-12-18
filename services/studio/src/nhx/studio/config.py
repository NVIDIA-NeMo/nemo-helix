# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Studio service configuration."""

import logging
import os
from fnmatch import fnmatchcase
from functools import cached_property
from pathlib import Path
from typing import Any, Literal

from nhx.common.config import AuthConfig, Configuration, create_service_config_class
from nhx.common.config.base import (
    OIDCClientProfile,
    OIDCConfidentialClientConfig,
    OIDCPublicClientConfig,
    OIDCTokenSource,
)
from nhx.studio.env_mappings import ENV_MAPPINGS
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class StudioOtelConfig(BaseModel):
    """OpenTelemetry configuration for Studio UI browser telemetry."""

    collector_url: str = Field(
        default="",
        description="Internal OTLP/HTTP collector base URL used by the Studio telemetry proxy.",
    )
    service_name: str = Field(
        default="nemo-studio-ui",
        description="OpenTelemetry service.name resource attribute for Studio UI telemetry.",
    )
    allowed_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost",
            "http://localhost:*",
        ],
        description=(
            "Browser origins allowed to post telemetry through the Studio telemetry proxy. "
            "Entries use shell-style '*' wildcards."
        ),
    )

    def is_origin_allowed(self, origin: str, same_origin: str | None = None) -> bool:
        """Return whether the given browser Origin is allowed."""
        if not origin:
            return False
        if same_origin and origin == same_origin:
            return True
        return any(fnmatchcase(origin, allowed_origin) for allowed_origin in self.allowed_origins)


class StudioConfig(create_service_config_class("studio")):  # type: ignore[misc]  # ty: ignore[unsupported-base]
    """Configuration for the Studio service.

    This configuration is loaded from the 'studio' section of the
    global config file or from environment variables with the prefix
    NHX_STUDIO_.

    StudioConfig also provides access to global settings needed for
    runtime environment variable injection into the UI bundle.
    """

    static_files_path: Path | None = Field(
        default=None,
        description=(
            "Path to the directory containing the built static UI assets. "
            "When unset, Studio looks for the `static/` directory bundled alongside the "
            "`nhx.studio` package (populated by the wheel build), then `/static/studio` "
            "(where NeMo Helix container images place the bundle), then "
            "`web/packages/studio/dist` in a source checkout."
        ),
    )
    platform_base_url: str = Field(
        default="",
        description="Base URL of the platform. This is used by the Studio UI to make API calls.",
    )
    oidc_client_id: str | None = Field(
        default=None,
        description="Override Studio’s login client. Defaults to the client advertised as the discovery default.",
    )
    telemetry_enabled: bool = Field(
        default=False,
        description="Enable Studio UI browser telemetry export.",
    )
    default_model: str = Field(
        default_factory=lambda: os.environ.get("NEMO_DEFAULT_MODEL", ""),
        description=(
            "Model Studio preselects when a registered agent config uses ${NEMO_DEFAULT_MODEL}, "
            "as a `workspace/name` model reference. Defaults to the NEMO_DEFAULT_MODEL environment variable."
        ),
    )
    otel: StudioOtelConfig = Field(
        default_factory=StudioOtelConfig,
        description="Studio UI OpenTelemetry settings.",
    )

    @cached_property
    def global_settings(self) -> dict[str, Any]:
        """Get the full global settings dict (all YAML sections).

        Returns:
            Dict containing all global configuration sections (platform, entities, etc.)
        """
        try:
            return Configuration.get_global_settings_from_env()
        except Exception as e:
            logger.warning(f"Failed to get global settings: {e}")
            return {}

    def _resolve_config_path(self, path: str) -> str | None:
        """Resolve a dot-notation path on the global settings.

        Args:
            path: Dot-notation path (e.g., 'platform.base_url' or 'entities.backend')

        Returns:
            The resolved value as a string, or None if not found
        """
        try:
            value: Any = self.global_settings
            for part in path.split("."):
                if isinstance(value, dict):
                    value = value.get(part)
                else:
                    value = getattr(value, part, None)
                if value is None:
                    return None
            return str(value) if value is not None else None
        except (AttributeError, KeyError, TypeError):
            return None

    def _resolve_field_path(self, path: str) -> str | None:
        """Resolve a dot-notation path on this StudioConfig instance."""
        try:
            value: Any = self
            for part in path.split("."):
                value = getattr(value, part, None)
                if value is None:
                    return None
            if value == "":
                return None
            if isinstance(value, bool):
                return str(value).lower()
            return str(value)
        except (AttributeError, TypeError):
            return None

    @property
    def browser_runtime_config(self) -> dict[str, str]:
        """The runtime settings the UI reads, which the service writes into index.html.

        Leaves out settings only the service uses (`EnvMapping.browser` is False), since
        every visitor can read the page.
        """
        settings = self.runtime_config
        return {m.key: settings[m.key] for m in ENV_MAPPINGS if m.browser and m.key in settings}

    @cached_property
    def auth_config(self) -> AuthConfig:
        return Configuration.global_settings_to_service_config(self.global_settings, AuthConfig)

    @cached_property
    def oidc_login(self) -> tuple[str, OIDCClientProfile] | None:
        clients = self.auth_config.oidc.login_clients
        override = self.oidc_client_id or os.environ.get("VITE_AUTH_CLIENT_ID")
        if not override:
            selected = next(iter(clients.items()), None)
        else:
            issuer_override = os.environ.get("VITE_AUTH_AUTHORITY")
            matches = [
                (pair, client)
                for pair, client in clients.items()
                if pair[1] == override and (not issuer_override or pair[0] == issuer_override)
            ]
            if len(matches) != 1:
                raise ValueError(
                    "studio.oidc_client_id must match one configured OIDC client. "
                    "Set VITE_AUTH_AUTHORITY if the client ID is used by more than one issuer."
                )
            selected = matches[0]
        if selected is None:
            return None
        (issuer, _), client = selected
        return issuer, client

    @property
    def oidc_client(self) -> OIDCClientProfile | None:
        return self.oidc_login[1] if self.oidc_login is not None else None

    @property
    def oidc_authority(self) -> str:
        return self.oidc_login[0] if self.oidc_login is not None else self.auth_config.oidc.issuer

    @property
    def oidc_auth_mode(self) -> Literal["disabled", "direct", "public", "confidential"] | None:
        if not self.auth_config.enabled:
            return "disabled" if "auth" in self.global_settings else None
        client = self.oidc_client if self.auth_config.oidc.enabled else None
        if isinstance(client, OIDCConfidentialClientConfig):
            return "confidential"
        if isinstance(client, OIDCPublicClientConfig) and client.server_side_sessions:
            return "public"
        return "direct"

    @property
    def oidc_scopes(self) -> str | None:
        client = self.oidc_client
        if client is not None and "default_scopes" in client.model_fields_set:
            return client.default_scopes
        return None

    @property
    def oidc_bearer_token_source(self) -> OIDCTokenSource:
        client = self.oidc_client
        if isinstance(client, OIDCPublicClientConfig) and not client.server_side_sessions:
            return client.bearer_token_source
        return "access_token"

    @cached_property
    def runtime_config(self) -> dict[str, str]:
        """Runtime settings for the UI, keyed by Vite env var name (cached).

        Uses ENV_MAPPINGS to resolve each setting from config, a StudioConfig
        field, or the process env. See env_mappings.py for the mapping definitions.

        The config_path in ENV_MAPPINGS uses dot notation to access any section:
        - "platform.base_url" -> config['platform']['base_url']
        - "entities.backend" -> config['entities']['backend']

        Returns:
            Dict mapping setting names (e.g. VITE_PLATFORM_BASE_URL) to their values
        """
        settings: dict[str, str] = {}

        for mapping in ENV_MAPPINGS:
            value = self._resolve_config_path(mapping.config_path) if mapping.config_path else None

            if mapping.env_var:
                value = os.environ.get(mapping.env_var, "").strip() or None
            elif mapping.field_path:
                value = self._resolve_field_path(mapping.field_path)
            elif mapping.config_path == "studio.platform_base_url":
                # studio.platform_base_url is browser-facing. An explicit empty string
                # means "same origin" and must not fall back to the in-cluster
                # platform.base_url, which browsers outside Kubernetes cannot resolve.
                field_value = self._resolve_field_path("platform_base_url")
                if field_value not in (None, ""):
                    value = field_value
                elif value is None:
                    value = ""
            else:
                if value == "":
                    value = None
                # Fall back to own pydantic-settings fields for paths under "studio.*"
                # (env vars like NHX_STUDIO_PLATFORM_BASE_URL set pydantic fields but
                # aren't reflected in the YAML-backed global_settings dict).
                if value is None and mapping.config_path.startswith("studio."):
                    value = self._resolve_field_path(mapping.config_path.removeprefix("studio."))
                if value == "":
                    value = None

            if value is not None:
                settings[mapping.key] = value
                logger.debug(f"Resolved {mapping.key} -> {value}")
            elif mapping.default is not None:
                settings[mapping.key] = mapping.default
                logger.debug(f"Using default for {mapping.key} -> {mapping.default}")
            else:
                logger.debug(f"Could not resolve config path '{mapping.config_path}' for {mapping.key}")

        logger.info(f"Studio UI runtime config resolved: {len(settings)} settings")
        return settings
