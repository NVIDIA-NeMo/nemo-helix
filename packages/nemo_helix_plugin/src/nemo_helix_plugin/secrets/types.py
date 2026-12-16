# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared request/response types for the Secrets service.

These types define the HTTP contract for secret CRUD, value access, and the
admin key-rotation endpoint. Both the server (FastAPI routes) and the client
(NemoClient endpoints) import from here, so there is one source of truth.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, NotRequired, Self, TypedDict

from nemo_helix_plugin.entity_naming import NAME_MAX_LENGTH, NAME_PATTERN, NAME_PATTERN_DESCRIPTION
from nemo_helix_plugin.schema import NullInSpec, Page
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_serializer, model_validator
from pydantic.config import JsonDict
from typing_extensions import Required

# ---------------------------------------------------------------------------
# Response types
# ---------------------------------------------------------------------------


class HelixSecretResponse(BaseModel):
    """Response model for a platform secret."""

    id: Annotated[str | None, NullInSpec()] = Field(
        default=None,
        description="The secret's ID. A secret deleted and created again under the same name gets a new ID. "
        "Null for the platform's default NGC API key, which is read from the environment.",
    )
    name: str = Field(description="The name of the secret")
    workspace: str = Field(description="The workspace ID the secret belongs to")
    description: str | None = Field(default=None, description="An optional description of the secret")
    created_at: datetime | None = Field(default=None)
    updated_at: datetime | None = Field(default=None)


def _require_id_in_spec(schema: JsonDict) -> None:
    required = schema.get("required")
    others = [field for field in required if field != "id"] if isinstance(required, list) else []
    schema["required"] = ["id", *others]


class HelixSecretAccessResponse(BaseModel):
    """Response model for accessing a platform secret's value."""

    # The service always sends ``id``, null only for the default NGC API key, and job launchers refuse a response
    # without it, so the spec requires it. The model keeps a default so a client can still read an older service.
    model_config = ConfigDict(json_schema_extra=_require_id_in_spec)

    id: Annotated[str | None, NullInSpec()] = Field(
        default=None,
        description="The ID of the secret whose value this is. A secret deleted and created again under the same name "
        "gets a new ID. Null for the platform's default NGC API key, which is read from the environment.",
    )
    name: str = Field(description="The name of the secret")
    workspace: str = Field(description="The workspace ID the secret belongs to")
    value: str = Field(description="The payload of the secret")

    @property
    def data(self) -> str:
        return self.value


class HelixSecretAdminRotationResponse(BaseModel):
    """Response schema for admin secret rotation routine."""

    rotated_secrets: int
    success: bool


class HelixSecretResponsesPage(Page[HelixSecretResponse]):
    """Compatibility page model for the legacy SDK secrets resource."""


# ---------------------------------------------------------------------------
# Request types
# ---------------------------------------------------------------------------


class HelixSecretCreateRequest(BaseModel):
    """Request body for creating a new platform secret."""

    # ``value`` is a ``SecretStr`` so it is masked in reprs/logs, but the
    # ``_serialize_value`` JSON serializer below emits the real plaintext on the
    # wire — without it, ``model_dump_json`` would send ``"**********"`` and the
    # server would store the mask instead of the secret. (Keep this as a comment,
    # not the class docstring, so it does not leak into the OpenAPI schema.)

    model_config = ConfigDict(regex_engine="python-re")

    name: str = Field(
        description=f"The name of the secret to create. {NAME_PATTERN_DESCRIPTION}",
        max_length=NAME_MAX_LENGTH,
        pattern=NAME_PATTERN,
        examples=["hf-token", "wandb-api-key"],
    )
    description: str | None = Field(default=None, description="An optional description of the secret")
    value: SecretStr = Field(description="The payload of the secret")

    @field_serializer("value", when_used="json")
    def _serialize_value(self, value: SecretStr) -> str:
        return value.get_secret_value()

    @model_validator(mode="after")
    def _validate_value(self) -> Self:
        if not self.value.get_secret_value():
            raise ValueError("Secret value cannot be empty")
        return self


class HelixSecretUpdateRequest(BaseModel):
    """Request body for updating a platform secret's metadata."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "description": "Updated secret description",
                    "value": "new-secret-value",
                }
            ]
        }
    )

    description: str | None = Field(default=None, description="An optional description of the secret")
    value: SecretStr | None = Field(default=None, description="The new secret value")

    @field_serializer("value", when_used="json")
    def _serialize_value(self, value: SecretStr | None) -> str | None:
        return value.get_secret_value() if value is not None else None

    @model_validator(mode="after")
    def _validate_value(self) -> Self:
        if self.value is not None and not self.value.get_secret_value():
            raise ValueError("Secret value cannot be empty")
        return self


# ---------------------------------------------------------------------------
# Query parameter types
# ---------------------------------------------------------------------------


class ListSecretsQueryParams(TypedDict, total=False):
    page: NotRequired[int]
    page_size: NotRequired[int]


class SecretCreateParams(TypedDict, total=False):
    workspace: str
    name: Required[str]
    value: Required[str]
    description: str


class SecretListParams(TypedDict, total=False):
    workspace: str
    page: int
    page_size: int


class SecretUpdateParams(TypedDict, total=False):
    workspace: str
    description: str
    value: str
