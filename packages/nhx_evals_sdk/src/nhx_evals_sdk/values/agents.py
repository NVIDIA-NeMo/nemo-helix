# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Agent-related value types."""

# ruff: noqa: I001 - the vendored SDK mirror uses different import-order settings.

from __future__ import annotations

from collections.abc import Iterator
import os
from functools import cached_property
from typing import Any, Annotated, Literal, TypeAlias
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from nhx_evals_sdk.enums import AgentFormat
from nhx_evals_sdk.values.common import SecretRef


def _require_format_in_json_schema(schema: dict[str, Any]) -> None:
    """Require the discriminator in serialized agent payloads."""
    required = schema.setdefault("required", [])
    if "format" not in required:
        required.append("format")


def _secret_ref_env_name(secret_ref: SecretRef) -> str:
    env_name = secret_ref.root
    if env_name[0].isdigit():
        env_name = f"_{env_name}"
    return env_name.replace("-", "_").replace("/", "_")


def _validate_header_name(name: str) -> str:
    if not name or name != name.strip() or any(ch in name for ch in ("\r", "\n", ":", " ", "\t")):
        raise ValueError(f"invalid HTTP header name: {name!r}")
    return name


def _validate_header_value(name: str, value: str) -> str:
    if "\r" in value or "\n" in value:
        raise ValueError(f"HTTP header {name!r} value must not contain CR or LF characters")
    return value


class AgentOAuth2ClientCredentials(BaseModel):
    """OAuth2 client_credentials configuration for agent endpoints."""

    model_config = ConfigDict(extra="forbid")

    token_url: str = Field(description="OAuth2 token endpoint URL (must use https).")
    client_id_secret: SecretRef = Field(
        description="Secret reference containing the OAuth2 client ID. Format: workspace/secret_name or secret_name."
    )
    client_secret_secret: SecretRef = Field(
        description="Secret reference containing the OAuth2 client secret. Format: workspace/secret_name or secret_name."
    )
    scope: str | None = Field(
        default=None,
        description="Optional OAuth2 scope string requested during token exchange.",
    )

    @field_validator("token_url")
    @classmethod
    def _validate_token_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or "?" in value
            or "#" in value
        ):
            raise ValueError("oauth2.token_url must be a clean https URL without userinfo, query, or fragment")
        return value

    @field_validator("scope")
    @classmethod
    def _validate_scope(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @property
    def client_id_env(self) -> str:
        return _secret_ref_env_name(self.client_id_secret)

    @property
    def client_secret_env(self) -> str:
        return _secret_ref_env_name(self.client_secret_secret)

    @property
    def client_id(self) -> str | None:
        return os.getenv(self.client_id_env)

    @property
    def client_secret(self) -> str | None:
        return os.getenv(self.client_secret_env)


# How matched data-frame values are combined into one final output when a
# target is streamed as JSON SSE:
#   - "last":   keep only the final matched value. Correct for endpoints that
#               emit a complete response snapshot per frame.
#   - "concat": join matched string values in arrival order. Correct for
#               token-delta endpoints (e.g. NAT /generate/full emits one token
#               per frame), where the last frame is only the final token.
StreamAggregation: TypeAlias = Literal["last", "concat"]


class NatAgentConfig(BaseModel):
    """NeMo Agent Toolkit request and stream handling configuration."""

    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(
        default="/generate/full",
        description="Relative path below agent.url, or an absolute NAT endpoint URL.",
    )
    request_mode: Literal["input_message", "passthrough"] = Field(
        default="input_message",
        description="Derive the legacy input_message payload or send the rendered request unchanged.",
    )
    query_params: dict[str, str] = Field(
        default_factory=lambda: {"filter_steps": "none"},
        description="Query parameters sent to the NAT endpoint.",
    )
    response_path: str = Field(
        default="$.value",
        description="JSONPath applied to each data-channel payload to extract its emitted value.",
    )
    response_aggregation: StreamAggregation = Field(
        default="concat",
        description=(
            "How to combine matched data-frame values into the final output. NAT /generate/full "
            "emits token-level deltas, so 'concat' reconstructs the complete response; 'last' keeps "
            "only the final matched value (for endpoints that emit a full snapshot per frame)."
        ),
    )


class AgentBase(BaseModel):
    """Fields shared by every inference agent target."""

    # TODO: Much of this is duplicated between agent and model. Once we have aligned on model defination.
    # the duplication can be removed by defining EndPoint class and reusing it across both model and agent.
    model_config = ConfigDict(extra="forbid")

    url: str = Field(description="Base URL of the agent endpoint.")
    name: str = Field(description="Agent name / identifier.")
    api_key_secret: SecretRef | None = Field(
        default=None,
        description="API key secret reference for the agent. Format: workspace/secret_name or secret_name within the job workspace.",
    )
    headers: dict[str, str] = Field(
        default_factory=dict,
        description="Static non-secret HTTP headers sent on every agent request.",
    )
    secret_headers: dict[str, SecretRef] = Field(
        default_factory=dict,
        description="HTTP headers whose values are resolved from local environment variables or platform secrets.",
    )
    oauth2: AgentOAuth2ClientCredentials | None = Field(
        default=None,
        description="OAuth2 client_credentials configuration used to mint and refresh Bearer tokens.",
    )

    @model_validator(mode="after")
    def _validate_headers_and_auth(self) -> AgentBase:
        if self.api_key_secret is not None and self.oauth2 is not None:
            raise ValueError("configure either api_key_secret or oauth2, not both")

        seen_headers: set[str] = set()
        for name, value in self.headers.items():
            _validate_header_name(name)
            _validate_header_value(name, value)
            lower = name.lower()
            if lower == "content-type":
                raise ValueError("headers must not override Content-Type")
            if lower == "authorization":
                raise ValueError(
                    "Authorization header is not allowed in headers; use api_key_secret, oauth2, or secret_headers"
                )
            if lower in seen_headers:
                raise ValueError(f"duplicate HTTP header name: {name!r}")
            seen_headers.add(lower)

        for name in self.secret_headers:
            _validate_header_name(name)
            lower = name.lower()
            if lower == "content-type":
                raise ValueError("secret_headers must not override Content-Type")
            if lower == "authorization" and (self.api_key_secret is not None or self.oauth2 is not None):
                raise ValueError("Authorization cannot be set in secret_headers when api_key_secret or oauth2 is set")
            if lower in seen_headers:
                raise ValueError(f"duplicate HTTP header name across headers/secret_headers: {name!r}")
            seen_headers.add(lower)

        return self

    @cached_property
    def api_key_env(self) -> str | None:
        if self.api_key_secret:
            return _secret_ref_env_name(self.api_key_secret)
        return None

    @cached_property
    def api_key(self) -> str | None:
        api_key_env = self.api_key_env
        return os.getenv(api_key_env) if api_key_env is not None else None

    def iter_secret_refs(self) -> Iterator[tuple[str, SecretRef]]:
        """Yield every ``(env_name, SecretRef)`` required by this agent endpoint."""
        if self.api_key_secret is not None and self.api_key_env:
            yield self.api_key_env, self.api_key_secret
        for secret_ref in self.secret_headers.values():
            yield _secret_ref_env_name(secret_ref), secret_ref
        if self.oauth2 is not None:
            yield self.oauth2.client_id_env, self.oauth2.client_id_secret
            yield self.oauth2.client_secret_env, self.oauth2.client_secret_secret

    def resolve_secret_headers(self) -> dict[str, str]:
        """Resolve configured ``secret_headers`` from the process environment."""
        resolved: dict[str, str] = {}
        for header_name, secret_ref in self.secret_headers.items():
            env_name = _secret_ref_env_name(secret_ref)
            value = os.getenv(env_name)
            if not value:
                raise RuntimeError(f"Missing secret environment variable {env_name!r} for agent header {header_name!r}")
            resolved[header_name] = value
        return resolved


class GenericAgent(AgentBase):
    """Configurable HTTP agent with optional JSON SSE response handling."""

    model_config = ConfigDict(json_schema_extra=_require_format_in_json_schema)

    format: Literal[AgentFormat.GENERIC] = AgentFormat.GENERIC
    body: dict[str, Any] = Field(description="Jinja template for the request payload.")
    response_path: str = Field(description="JSONPath expression used to extract the response value.")
    trajectory_path: str | None = Field(
        default=None,
        description="Optional JSONPath expression used to extract trajectory data.",
    )
    stream: bool = Field(
        default=False,
        description="Read JSON SSE data frames instead of a single JSON response body.",
    )
    response_aggregation: StreamAggregation = Field(
        default="last",
        description=(
            "How to combine matched data-frame values when 'stream' is true. 'last' keeps the final "
            "matched value (endpoints that emit a full snapshot per frame); 'concat' joins matched "
            "string values in arrival order (token-delta endpoints)."
        ),
    )


class NemoAgentToolkitAgent(AgentBase):
    """NeMo Agent Toolkit target normalized to the shared streaming transport."""

    model_config = ConfigDict(json_schema_extra=_require_format_in_json_schema)

    format: Literal[AgentFormat.NEMO_AGENT_TOOLKIT] = AgentFormat.NEMO_AGENT_TOOLKIT
    nat: NatAgentConfig | None = Field(
        default=None,
        description="Optional NAT endpoint and stream configuration; defaults preserve /generate/full behavior.",
    )


Agent: TypeAlias = Annotated[
    GenericAgent | NemoAgentToolkitAgent,
    Field(discriminator="format"),
]
