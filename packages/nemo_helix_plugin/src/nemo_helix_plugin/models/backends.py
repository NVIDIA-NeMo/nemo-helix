# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire configuration and legacy resolution for model provider backends."""

from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from nemo_helix_plugin.models.request_path_rewrite import RequestPathRewriteRules
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StrictBool, TypeAdapter, ValidationInfo, field_validator


def _preserve_nullable_fields(schema: dict[str, Any]) -> None:
    properties = schema.get("properties", {})
    for name in (
        "host_url",
        "api_key_secret_name",
        "auth_header_format",
        "backend_config",
        "region",
        "endpoint_url",
        "request_path_rewrite_rules",
    ):
        field = properties.get(name, {})
        # The platform strips nullable anyOf branches. Keep null in a disjoint oneOf,
        # without making the overlapping AWS config shapes mutually exclusive.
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


def _scope_connection_requirements_to_http(schema: dict[str, Any]) -> None:
    # HTTP requires a URL; AWS derives its endpoint from SDK region configuration
    # and cannot use HTTP credentials or delegate the caller's Helix identity.
    http_constraints = {key: schema.pop(key) for key in ("anyOf", "allOf") if key in schema}
    schema["allOf"] = [
        {
            "if": {"properties": {"backend_type": {"const": "generic_http"}}},
            "then": http_constraints,
            "else": {
                "properties": {
                    **{name: {"type": "null"} for name in ("host_url", "api_key_secret_name", "auth_header_format")},
                    "calls_back_as_caller": {"enum": [False, None]},
                }
            },
        }
    ]


def _reject_duplicate_connection_forms(schema: dict[str, Any]) -> None:
    schema["not"] = {
        "required": ["backend_config"],
        "properties": {"backend_config": {"type": "object"}},
        "anyOf": [
            {"required": [name], "properties": {name: {"type": "string"}}}
            for name in ("host_url", "api_key_secret_name", "auth_header_format")
        ],
    }


def _enforce_backend_config_by_type(schema: dict[str, Any]) -> None:
    # Mostly for OpenAPI spec generation: the published schema then says which config each backend_type takes.
    # The server enforces the same pairing in ModelProviderConnection.parse_backend_config.
    properties = schema.get("properties", {})
    if "backend_type" not in properties:
        return
    alternatives = properties["backend_config"]["oneOf"][0]["anyOf"]
    for backend_type, config_name in (
        ("generic_http", "GenericHTTPBackendConfig"),
        ("aws_bedrock_runtime", "BedrockRuntimeBackendConfig"),
        ("aws_bedrock_mantle", "BedrockMantleBackendConfig"),
    ):
        config = [item for item in alternatives if config_name in item.get("$ref", "")]
        condition: dict[str, Any] = {"properties": {"backend_type": {"const": backend_type}}}
        if backend_type != "generic_http":
            condition["required"] = ["backend_type"]
        schema.setdefault("allOf", []).append(
            {
                "if": condition,
                "then": {"properties": {"backend_config": {"oneOf": [*config, {"type": "null"}]}}},
            }
        )


def connection_schema(schema: dict[str, Any]) -> None:
    _preserve_nullable_fields(schema)
    _enforce_backend_config_by_type(schema)


def create_connection_schema(schema: dict[str, Any]) -> None:
    _preserve_nullable_fields(schema)
    _require_connection(schema)
    _scope_connection_requirements_to_http(schema)
    _reject_duplicate_connection_forms(schema)
    _enforce_backend_config_by_type(schema)


def update_connection_schema(schema: dict[str, Any]) -> None:
    _preserve_nullable_fields(schema)
    _require_connection(schema)
    _require_host_for_legacy_fields(schema)
    _scope_connection_requirements_to_http(schema)
    _enforce_backend_config_by_type(schema)


class ModelProviderBackendType(StrEnum):
    GENERIC_HTTP = "generic_http"
    AWS_BEDROCK_RUNTIME = "aws_bedrock_runtime"
    AWS_BEDROCK_MANTLE = "aws_bedrock_mantle"


_AWS_BACKEND_TYPES = frozenset(
    {ModelProviderBackendType.AWS_BEDROCK_RUNTIME, ModelProviderBackendType.AWS_BEDROCK_MANTLE}
)


def is_aws_backend_type(backend_type: str | None) -> bool:
    """Whether a backend type, given as an enum member or its wire value, is an AWS backend."""
    return backend_type in _AWS_BACKEND_TYPES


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


class BedrockRuntimeModelDiscovery(BaseModel):
    """Catalog categories. Cross-region system profiles are opt-in."""

    model_config = ConfigDict(extra="forbid")

    direct_models: StrictBool = True
    geographic_profiles: StrictBool = False
    global_profiles: StrictBool = False


class _AWSBackendConfig(BaseModel):
    """AWS SDK configuration; credentials come from the gateway process credential chain."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=connection_schema)

    region: str | None = Field(default=None, min_length=1, max_length=255)
    endpoint_url: str | None = Field(
        default=None,
        max_length=2048,
        description="Optional HTTPS endpoint override.",
    )

    @field_validator("endpoint_url")
    @classmethod
    def validate_endpoint_url(cls, value: str | None) -> str | None:
        if value is not None:
            url = TypeAdapter(HttpUrl).validate_python(value)
            # HttpUrl repairs hostless forms such as "https:example.com"; the stored string would stay unrepaired.
            if (
                not urlsplit(value).netloc
                or url.scheme != "https"
                or url.username
                or url.password
                or url.query is not None
                or url.fragment is not None
            ):
                raise ValueError(
                    "endpoint_url must be an HTTPS URL with a host, without credentials, query parameters, or a fragment"
                )
        return value


class BedrockRuntimeBackendConfig(_AWSBackendConfig):
    """Bedrock Runtime configuration using the gateway's AWS SDK credential chain."""

    endpoint_url: str | None = Field(
        default=None,
        max_length=2048,
        description="Optional HTTPS inference endpoint. Discovery uses the normal regional Bedrock control plane.",
    )
    model_discovery: BedrockRuntimeModelDiscovery = Field(default_factory=BedrockRuntimeModelDiscovery)


class BedrockMantleBackendConfig(_AWSBackendConfig):
    """Bedrock Mantle configuration using the gateway's AWS SDK credential chain."""

    endpoint_url: str | None = Field(
        default=None,
        max_length=2048,
        description="Optional HTTPS inference endpoint. Discovery uses /v1/models on this endpoint's origin.",
    )


ModelProviderBackendConfig = GenericHTTPBackendConfig | BedrockRuntimeBackendConfig | BedrockMantleBackendConfig


class ModelProviderConnection(BaseModel):
    """Preserve the wire representation while resolving legacy HTTP settings internally."""

    model_config = ConfigDict(json_schema_extra=connection_schema)

    backend_type: ModelProviderBackendType = Field(
        default=ModelProviderBackendType.GENERIC_HTTP, description="Upstream backend integration."
    )
    backend_config: ModelProviderBackendConfig | None = Field(
        default=None,
        description="Connection settings for the provider's backend.",
    )
    request_path_rewrite_rules: RequestPathRewriteRules | None = Field(
        default=None,
        description=(
            "Rules for which path prefix to add to a request, based on its model. Some upstreams serve different "
            "models under different paths: Bedrock Mantle, for example, serves most models under /v1 but some under "
            "/openai/v1. You normally leave this empty for Bedrock, because the gateway already has a list of prefixes "
            "for Bedrock models. If you set it, your rules replace that list. For generic HTTP providers, no prefix is "
            "added unless you set it."
        ),
    )
    host_url: str | None = Field(default=None, description="Legacy upstream endpoint URL.", max_length=2048)
    api_key_secret_name: str | None = Field(default=None, max_length=255)
    auth_header_format: str | None = Field(default=None, max_length=1024)

    @field_validator("backend_config", mode="before")
    @classmethod
    def parse_backend_config(cls, value: Any, info: ValidationInfo) -> Any:
        if value is None:
            return None
        # The sibling discriminator is authoritative, not the overlapping config fields.
        config_type = {
            ModelProviderBackendType.GENERIC_HTTP: GenericHTTPBackendConfig,
            ModelProviderBackendType.AWS_BEDROCK_RUNTIME: BedrockRuntimeBackendConfig,
            ModelProviderBackendType.AWS_BEDROCK_MANTLE: BedrockMantleBackendConfig,
        }.get(info.data.get("backend_type"), GenericHTTPBackendConfig)
        return config_type.model_validate(value)

    @property
    def connection_config(self) -> ModelProviderBackendConfig:
        """Effective configuration, without migrating legacy storage or inferring AWS region."""
        if self.backend_type == ModelProviderBackendType.AWS_BEDROCK_RUNTIME:
            return (
                self.backend_config
                if isinstance(self.backend_config, BedrockRuntimeBackendConfig)
                else BedrockRuntimeBackendConfig()
            )
        if self.backend_type == ModelProviderBackendType.AWS_BEDROCK_MANTLE:
            return (
                self.backend_config
                if isinstance(self.backend_config, BedrockMantleBackendConfig)
                else BedrockMantleBackendConfig()
            )
        return self.http_config

    @property
    def configured_endpoint_url(self) -> str | None:
        """Configured endpoint for display only; AWS's inferred endpoint remains gateway-owned."""
        config = self.connection_config
        return config.host_url if isinstance(config, GenericHTTPBackendConfig) else config.endpoint_url

    @property
    def http_config(self) -> GenericHTTPBackendConfig:
        """Effective HTTP settings; does not migrate or revalidate persisted legacy values."""
        if self.backend_type != ModelProviderBackendType.GENERIC_HTTP:
            raise ValueError("http_config is only available for generic_http providers")
        if isinstance(self.backend_config, GenericHTTPBackendConfig):
            return self.backend_config
        return GenericHTTPBackendConfig.model_construct(
            host_url=self.host_url or "",
            api_key_secret_name=self.api_key_secret_name,
            auth_header_format=self.auth_header_format,
        )

    def validate_connection(self, *, allow_mirrors: bool = False) -> None:
        """Require a connection; only PUT requests may submit populated compatibility mirrors."""
        if is_aws_backend_type(self.backend_type):
            if self.has_legacy_connection:
                raise ValueError("AWS backends do not accept legacy HTTP connection fields; use backend_config")
            if getattr(self, "calls_back_as_caller", False):
                raise ValueError("AWS backends do not support calls_back_as_caller")
            return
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

    def resolve_update_connection(self) -> ModelProviderBackendConfig:
        """Resolve one complete PUT connection without consulting storage or inheriting omitted values."""
        if self.backend_type != ModelProviderBackendType.GENERIC_HTTP:
            return self.connection_config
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
