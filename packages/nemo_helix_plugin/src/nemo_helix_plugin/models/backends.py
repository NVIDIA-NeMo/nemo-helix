# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire configuration and legacy resolution for model provider backends."""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def _preserve_nullable_fields(schema: dict[str, Any]) -> None:
    properties = schema.get("properties", {})
    for name in (
        "host_url",
        "api_key_secret_name",
        "auth_header_format",
        "backend_config",
    ):
        field = properties.get(name, {})
        # The platform strips nullable anyOf branches. Keep null in a disjoint oneOf.
        if "anyOf" in field and {"type": "null"} in field["anyOf"]:
            alternatives = [item for item in field.pop("anyOf") if item != {"type": "null"}]
            field["oneOf"] = [
                alternatives[0] if len(alternatives) == 1 else {"anyOf": alternatives},
                {"type": "null"},
            ]


def _require_connection(schema: dict[str, Any]) -> None:
    schema["anyOf"] = [
        {"required": ["host_url"], "properties": {"host_url": {"type": "string", "minLength": 1}}},
        {
            "required": ["backend_config"],
            "properties": {
                "backend_config": {
                    "type": "object",
                    "required": ["host_url"],
                    "properties": {"host_url": {"type": "string", "minLength": 1}},
                }
            },
        },
    ]


def _require_host_for_legacy_fields(schema: dict[str, Any]) -> None:
    schema.setdefault("allOf", []).append(
        {
            "if": {
                "anyOf": [
                    {"required": [name], "properties": {name: {"type": "string"}}}
                    for name in ("api_key_secret_name", "auth_header_format")
                ]
            },
            "then": {"required": ["host_url"], "properties": {"host_url": {"type": "string"}}},
        }
    )


def _reject_duplicate_connection_forms(schema: dict[str, Any]) -> None:
    schema["not"] = {
        "required": ["backend_config"],
        "properties": {"backend_config": {"type": "object"}},
        "anyOf": [
            {"required": [name], "properties": {name: {"type": "string"}}}
            for name in ("host_url", "api_key_secret_name", "auth_header_format")
        ],
    }


def connection_schema(schema: dict[str, Any]) -> None:
    _preserve_nullable_fields(schema)


def create_connection_schema(schema: dict[str, Any]) -> None:
    _preserve_nullable_fields(schema)
    _require_connection(schema)
    _reject_duplicate_connection_forms(schema)


def update_connection_schema(schema: dict[str, Any]) -> None:
    _preserve_nullable_fields(schema)
    _require_connection(schema)
    _require_host_for_legacy_fields(schema)


class ModelProviderBackendType(StrEnum):
    GENERIC_HTTP = "generic_http"


class GenericHTTPBackendConfig(BaseModel):
    """Connection settings for a generic HTTP inference endpoint."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=connection_schema)

    host_url: str = Field(description="Upstream HTTP endpoint URL.", max_length=2048)
    api_key_secret_name: str | None = Field(
        default=None, description="Name of a Secrets service secret containing the upstream API key.", max_length=255
    )
    auth_header_format: str | None = Field(
        default=None,
        description="Literal header format containing <auth_secret>. Defaults to 'Authorization: Bearer <auth_secret>'.",
        max_length=1024,
    )


class ModelProviderConnection(BaseModel):
    """Preserve the wire representation while resolving legacy HTTP settings internally."""

    model_config = ConfigDict(json_schema_extra=connection_schema)

    backend_type: ModelProviderBackendType = Field(
        default=ModelProviderBackendType.GENERIC_HTTP, description="Upstream backend integration."
    )
    backend_config: GenericHTTPBackendConfig | None = Field(
        default=None,
        description="Canonical backend connection settings. Reads also expose legacy HTTP mirrors; POST accepts one representation and PUT accepts equal mirrors.",
    )
    host_url: str | None = Field(default=None, description="Legacy upstream endpoint URL.", max_length=2048)
    api_key_secret_name: str | None = Field(default=None, max_length=255)
    auth_header_format: str | None = Field(default=None, max_length=1024)

    @property
    def http_config(self) -> GenericHTTPBackendConfig:
        """Effective HTTP settings; does not migrate or revalidate persisted legacy values."""
        if self.backend_config is not None:
            return self.backend_config
        return GenericHTTPBackendConfig.model_construct(
            host_url=self.host_url or "",
            api_key_secret_name=self.api_key_secret_name,
            auth_header_format=self.auth_header_format,
        )

    def validate_connection(self, *, allow_mirrors: bool = False) -> None:
        """Require a connection; only updates may submit populated compatibility mirrors."""
        if self.backend_config is not None:
            if not allow_mirrors and self.has_legacy_connection:
                raise ValueError(
                    "backend_config cannot be combined with host_url, api_key_secret_name, or auth_header_format; "
                    "use either nested configuration or legacy fields"
                )
        elif self.host_url is None:
            raise ValueError("Provide backend_config or the legacy host_url")

    @property
    def has_legacy_connection(self) -> bool:
        return any(value is not None for value in (self.host_url, self.api_key_secret_name, self.auth_header_format))

    def resolve_update_connection(self) -> GenericHTTPBackendConfig:
        """Resolve one complete PUT connection without consulting storage or inheriting omitted values."""
        nested = self.backend_config
        if nested is None:
            return self.http_config
        if not self.has_legacy_connection:
            return nested
        if self.host_url is None:
            raise ValueError("A populated legacy connection must include host_url")
        legacy = GenericHTTPBackendConfig(
            host_url=self.host_url,
            api_key_secret_name=self.api_key_secret_name,
            auth_header_format=self.auth_header_format,
        )
        if legacy == nested:
            return nested
        raise ValueError("Conflicting connection configurations: submit either backend_config or legacy fields")
