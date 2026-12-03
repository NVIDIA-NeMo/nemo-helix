# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire configuration and legacy resolution for model provider backends."""

from enum import StrEnum
from typing import Any

from nemo_helix_plugin.models.request_path_rewrite import RequestPathRewriteRules
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StrictBool, TypeAdapter, ValidationInfo, field_validator


def _connection_schema(schema: dict[str, Any], *, write: bool = False, create: bool = False) -> None:
    """Keep explicit nulls in the published schema and describe write alternatives."""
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
        # AWS config shapes overlap; discriminate them below, not with an exclusive union.
        # The platform strips nullable anyOf branches, so keep null in a disjoint oneOf.
        if "anyOf" in field and {"type": "null"} in field["anyOf"]:
            alternatives = [item for item in field.pop("anyOf") if item != {"type": "null"}]
            field["oneOf"] = [
                alternatives[0] if len(alternatives) == 1 else {"anyOf": alternatives},
                {"type": "null"},
            ]
    if write:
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
    if write and not create:
        schema["allOf"] = [
            {
                "if": {
                    "anyOf": [
                        {"required": [name], "properties": {name: {"type": "string"}}}
                        for name in ("api_key_secret_name", "auth_header_format")
                    ]
                },
                "then": {"required": ["host_url"], "properties": {"host_url": {"type": "string"}}},
            }
        ]
    if write:
        # HTTP requires a URL; AWS derives its endpoint from SDK region configuration.
        http_constraints = {key: schema.pop(key) for key in ("anyOf", "allOf") if key in schema}
        schema["allOf"] = [
            {
                "if": {"properties": {"backend_type": {"const": "generic_http"}}},
                "then": http_constraints,
                "else": {
                    "properties": {
                        name: {"type": "null"} for name in ("host_url", "api_key_secret_name", "auth_header_format")
                    }
                },
            }
        ]
    if create:
        schema["not"] = {
            "required": ["backend_config"],
            "properties": {"backend_config": {"type": "object"}},
            "anyOf": [
                {"required": [name], "properties": {name: {"type": "string"}}}
                for name in ("host_url", "api_key_secret_name", "auth_header_format")
            ],
        }

    if "backend_type" in properties:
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
                    "then": {
                        "properties": {
                            "backend_config": {"oneOf": [*config, {"type": "null"}]},
                            **(
                                {"calls_back_as_caller": {"enum": [False, None]}}
                                if write and backend_type != "generic_http"
                                else {}
                            ),
                        }
                    },
                }
            )


def connection_schema(schema: dict[str, Any]) -> None:
    _connection_schema(schema)


def create_connection_schema(schema: dict[str, Any]) -> None:
    _connection_schema(schema, write=True, create=True)


def update_connection_schema(schema: dict[str, Any]) -> None:
    _connection_schema(schema, write=True)


class ModelProviderBackendType(StrEnum):
    GENERIC_HTTP = "generic_http"
    AWS_BEDROCK_RUNTIME = "aws_bedrock_runtime"
    AWS_BEDROCK_MANTLE = "aws_bedrock_mantle"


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
            if (
                url.scheme != "https"
                or url.username
                or url.password
                or url.query is not None
                or url.fragment is not None
            ):
                raise ValueError("endpoint_url must be HTTPS without credentials, query parameters, or a fragment")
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
        description="Canonical backend connection settings. Reads also expose legacy HTTP mirrors; creates accept only one representation.",
    )
    request_path_rewrite_rules: RequestPathRewriteRules | None = Field(
        default=None,
        description=(
            "Inference path prefixes. Omitted/null preserves legacy HTTP joining or uses AWS defaults; "
            "a supplied object replaces all defaults. Merge selected prefix with incoming path, then host path, "
            "using maximal case-sensitive whole-segment boundary overlap, otherwise concatenate. "
            "Deployment paths are preserved; discovery is unaffected. No API translation."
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
        """Require a connection; only updates may submit populated compatibility mirrors."""
        if self.backend_type != ModelProviderBackendType.GENERIC_HTTP:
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

    def resolve_update_connection(self, previous: ModelProviderBackendConfig | None) -> ModelProviderBackendConfig:
        """Resolve whole submitted configurations against storage, without filling omitted values."""
        if self.backend_type != ModelProviderBackendType.GENERIC_HTTP:
            return self.connection_config
        nested = self.backend_config
        if nested is None:
            return self.http_config
        if not self.has_legacy_connection:
            return nested
        if previous is None:
            raise ValueError("Creating a provider requires either nested configuration or legacy fields, not both")
        if self.host_url is None:
            raise ValueError("A populated legacy connection must include host_url")
        legacy = GenericHTTPBackendConfig(
            host_url=self.host_url,
            api_key_secret_name=self.api_key_secret_name,
            auth_header_format=self.auth_header_format,
        )
        if legacy == nested:
            return nested
        if legacy == previous:
            return nested
        if nested == previous:
            return legacy
        raise ValueError("Conflicting connection configurations: submit either backend_config or legacy fields")
