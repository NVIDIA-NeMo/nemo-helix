# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Literal, Self, TypedDict

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

AccessKeyStatus = Literal["ACTIVE", "EXPIRED", "REVOKED", "SUSPENDED", "ROTATING"]
AccessKeyReversibleStatus = Literal["ACTIVE", "EXPIRED", "SUSPENDED"]
AccessKeyEntityType = Literal["USER", "SERVICE_ACCOUNT"]
ACCESS_KEY_JTI_PATTERN = r"^ak_[0-9a-f]{32}$"
# Trusted identity headers carry a key's ID as this entry of the alias headers, so no header of its own is needed.
ACCESS_KEY_ALIAS_PREFIX = "access-key:"


def aliases_with_access_key(aliases: Sequence[str], access_key_jti: str | None) -> list[str]:
    """``aliases`` plus the alias that carries ``access_key_jti``, for an alias header."""
    if not access_key_jti:
        return list(aliases)
    return [
        *(alias for alias in aliases if not alias.startswith(ACCESS_KEY_ALIAS_PREFIX)),
        f"{ACCESS_KEY_ALIAS_PREFIX}{access_key_jti}",
    ]


def split_access_key_alias(aliases: Sequence[str]) -> tuple[list[str], str | None]:
    """Split an alias header's entries into the real aliases and the key ID alias, if any."""
    jti: str | None = None
    rest: list[str] = []
    for alias in aliases:
        if alias.startswith(ACCESS_KEY_ALIAS_PREFIX):
            jti = alias.removeprefix(ACCESS_KEY_ALIAS_PREFIX)
        else:
            rest.append(alias)
    return rest, jti


# Not blank once trimmed. Keep in sync with the `.strip()` checks below (this is what OpenAPI shows).
_NON_BLANK_PATTERN = r"^\s*\S.*$"
# A service/role name with no whitespace or ':' once trimmed (those chars are claim delimiters).
_SCOPE_ITEM_PATTERN = r"^\s*[^\s:]+\s*$"
SERVICE_ATTRIBUTE_NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$"
SERVICE_ATTRIBUTES_MAX_BYTES = 2048
SERVICE_ATTRIBUTES_MAX_ENTRIES = 32
SERVICE_ATTRIBUTES_MAX_STRING_LENGTH = 256


class AccessKeyWorkspaceGrant(BaseModel):
    """Workspace membership to grant to a newly created access key principal."""

    workspace: str = Field(
        pattern=_NON_BLANK_PATTERN,
        description="Workspace name. Must not be blank.",
    )
    roles: list[str] = Field(
        default_factory=lambda: ["Editor"],
        json_schema_extra={
            "x-schema-default": ["Editor"],
            # Blank entries get dropped below, but at least one non-blank role must remain.
            "contains": {"pattern": _NON_BLANK_PATTERN},
            "minContains": 1,
        },
        description="Roles to grant in the workspace. Defaults to ['Editor'] when omitted.",
    )

    @model_validator(mode="after")
    def _normalize(self) -> Self:
        workspace = self.workspace.strip()
        if not workspace:
            raise ValueError("workspace must not be blank")
        # Reject empty roles instead of silently creating a no-op grant.
        roles = [role.strip() for role in self.roles if role.strip()]
        if not roles:
            raise ValueError("roles, if provided, must contain at least one non-empty role")
        self.workspace = workspace
        self.roles = roles
        return self


class AccessKeyListQueryParams(TypedDict, total=False):
    """Pagination parameters for Scoped Access Key listing."""

    page: int
    page_size: int


class AccessKeyCreateRequest(BaseModel):
    """Request body for creating a Scoped Access Key."""

    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        json_schema_extra={"nullable": True},
        description="Optional human-readable Scoped Access Key label. The token jti remains the stable identifier.",
    )
    description: str | None = Field(
        default=None,
        max_length=1024,
        json_schema_extra={"nullable": True},
        description="Optional human-readable description of the Scoped Access Key.",
    )
    expires_in_seconds: int | None = Field(
        default=None,
        ge=1,
        json_schema_extra={"nullable": True},
        description=(
            "Scoped Access Key lifetime in seconds. Omit to use "
            "auth.access_keys.default_expires_in_seconds. Send explicit null to request "
            "a non-time-delimited key, which requires auth.access_keys.max_expires_in_seconds "
            "to be disabled."
        ),
    )
    service_account_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=240,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._+/-]*$",
        json_schema_extra={"nullable": True},
        description=(
            "Optional non-human service account to bind the key to. Service-bound keys can only be "
            "created by a HelixAdmin and authenticate as service-account:<id>."
        ),
    )
    scope: list[str] | None = Field(
        default=None,
        min_length=1,
        json_schema_extra={"nullable": True, "items": {"type": "string", "pattern": _SCOPE_ITEM_PATTERN}},
        description="Optional service names that restrict this key to read and write access for those services.",
    )
    rotates: str | None = Field(
        default=None,
        pattern=ACCESS_KEY_JTI_PATTERN,
        json_schema_extra={"nullable": True},
        description=(
            "JTI of a prior Scoped Access Key owned by the caller to revoke after creation. "
            "Intended primarily for personal keys without a service-account identity."
        ),
    )
    workspaces: list[AccessKeyWorkspaceGrant] | None = Field(
        default=None,
        json_schema_extra={"nullable": True},
        description="Optional workspace memberships to grant to the newly created key principal.",
    )
    service_attributes: dict[str, JsonValue] | None = Field(
        default=None,
        json_schema_extra={"nullable": True},
        description=(
            "Facts a platform service vouches for, signed into the token under that service's name in the "
            "nhx_service_attributes claim. Only a service principal, usually acting for a user, may set them. "
            f"At most {SERVICE_ATTRIBUTES_MAX_ENTRIES} names matching {SERVICE_ATTRIBUTE_NAME_PATTERN}, values "
            "nested at most one object or array deep, strings of at most "
            f"{SERVICE_ATTRIBUTES_MAX_STRING_LENGTH} characters, and {SERVICE_ATTRIBUTES_MAX_BYTES} bytes as JSON."
        ),
    )

    @model_validator(mode="after")
    def _validate_service_attributes(self) -> Self:
        if self.service_attributes is not None:
            validate_service_attributes(self.service_attributes)
        return self

    @model_validator(mode="after")
    def _validate_scope(self) -> Self:
        if self.scope is None:
            return self
        # Reject empty scope instead of silently minting an unscoped, full-access token.
        normalized = [service.strip() for service in self.scope]
        if not normalized or any(not service for service in normalized):
            raise ValueError("scope, if provided, must contain at least one non-empty service name")
        # Service names later join into one space-delimited claim, so ':' or whitespace would corrupt it.
        if any(char.isspace() or char == ":" for service in normalized for char in service):
            raise ValueError("scope service names must not contain whitespace or ':' characters")
        self.scope = normalized
        return self

    @model_validator(mode="after")
    def _validate_workspace_grants(self) -> Self:
        seen: set[str] = set()
        for grant in self.workspaces or []:
            if grant.workspace in seen:
                raise ValueError(f"workspaces must not contain duplicate workspace names: {grant.workspace}")
            seen.add(grant.workspace)
        return self


class AccessKeyRotateRequest(BaseModel):
    """Request body for rotating a Scoped Access Key."""

    grace_period_seconds: int | None = Field(
        default=None,
        ge=1,
        json_schema_extra={"nullable": True},
        description=(
            "Grace period in seconds for the rotated-out key. Omit to use "
            "auth.access_keys.rotation_grace_period_seconds. Subject to "
            "auth.access_keys.max_rotation_grace_period_seconds."
        ),
    )


class AccessKeyMetadataResponse(BaseModel):
    """Metadata for a Scoped Access Key."""

    jti: str = Field(description="Stable JWT ID for this Scoped Access Key.")
    name: str | None = Field(
        default=None,
        json_schema_extra={"nullable": True},
        description="Optional human-readable Scoped Access Key label.",
    )
    description: str | None = Field(
        default=None,
        json_schema_extra={"nullable": True},
        description="Human-readable description of the Scoped Access Key.",
    )
    principal: str = Field(description="Principal ID stamped into the token.")
    entity_type: AccessKeyEntityType = Field(
        default="USER",
        description="Whether the key is bound to a user or a non-human service account.",
    )
    status: AccessKeyStatus
    issuer: str = Field(description="Issuer stamped into the Scoped Access Key JWT.")
    audiences: list[str] = Field(
        description="Audiences accepted for the Scoped Access Key JWT.",
        json_schema_extra={"uniqueItems": True},
    )
    scope: list[str] = Field(
        default_factory=list,
        description="Services this key is restricted to. An empty list means the key is unscoped.",
    )
    created_at: datetime
    expires_at: datetime | None = Field(default=None, json_schema_extra={"nullable": True})
    grace_period_expires_at: datetime | None = Field(
        default=None,
        json_schema_extra={"nullable": True},
        description="Timestamp when the rotated-out key's grace period expires.",
    )
    last_used_at: datetime | None = Field(
        default=None,
        json_schema_extra={"nullable": True},
        description="Timestamp of the most recent successful authentication with this Scoped Access Key.",
    )
    service_attributes: dict[str, dict[str, JsonValue]] = Field(
        default_factory=dict,
        description="Attributes platform services signed into the key, by service name. Read-only to the key's owner.",
    )


class AccessKeyCreateResponse(AccessKeyMetadataResponse):
    """Create response. The token value is returned only once."""

    token: str
    token_type: Literal["Bearer"]


class AccessKeyListResponse(BaseModel):
    """List response for Scoped Access Key metadata."""

    data: list[AccessKeyMetadataResponse]
    has_more: bool = Field(
        default=False,
        description="True when another page of keys is available.",
    )


class AccessKeyRevokeResponse(BaseModel):
    """Response returned after a Scoped Access Key revoke request."""

    jti: str = Field(description="Stable JWT ID for this Scoped Access Key.")
    revoked: bool = Field(description="True when this request newly recorded the key's revocation.")


class AccessKeyStatusChangeResponse(BaseModel):
    """Response returned after a reversible Scoped Access Key status change."""

    jti: str = Field(description="Stable JWT ID for this Scoped Access Key.")
    status: AccessKeyReversibleStatus = Field(
        description="Resulting effective status of the key, including expiration."
    )
    changed: bool = Field(description="True when this request changed the key's persistent status.")


class AccessKeyRotateResponse(BaseModel):
    """Response returned after rotating a Scoped Access Key.

    The rotated-out key (``previous_jti``) remains usable for ``grace_period_seconds``
    (the dual-active grace period) so callers can cut traffic over to ``new_key``
    before the old key is treated as revoked.
    """

    new_key: AccessKeyCreateResponse = Field(
        description="Newly minted successor Scoped Access Key. Its raw token is returned only once."
    )
    previous_jti: str = Field(description="Stable JWT ID of the Scoped Access Key that was rotated out.")
    previous_status: AccessKeyStatus = Field(
        description=(
            "Effective status of the rotated-out key immediately after this request. Normally "
            "ROTATING, but may already read as REVOKED or EXPIRED if reconciling this request's "
            "outcome was itself delayed past the grace deadline or a concurrent revoke."
        )
    )
    grace_period_seconds: int = Field(
        description="Seconds the rotated-out key remains usable before it is treated as revoked."
    )
    grace_period_expires_at: datetime | None = Field(
        default=None,
        json_schema_extra={"nullable": True},
        description="Timestamp when the rotated-out key's grace period expires.",
    )


class AccessKeyNotImplementedErrorResponse(BaseModel):
    """Response returned by unsupported Scoped Access Key lifecycle endpoints."""

    detail: str


class AccessKeyErrorResponse(BaseModel):
    """Scoped Access Key error response."""

    detail: str
    code: Literal["access_keys_disabled"] | None = Field(
        default=None,
        json_schema_extra={"nullable": True},
        description="Set to access_keys_disabled when the Scoped Access Key feature is disabled.",
    )


class JsonWebKey(BaseModel):
    """JSON Web Key object."""

    model_config = ConfigDict(extra="allow")


def validate_service_attributes(attributes: dict[str, JsonValue]) -> None:
    """Raise ``ValueError`` unless ``attributes`` fits the limits a token claim can carry."""
    if not attributes:
        raise ValueError("service_attributes, if provided, must not be empty")
    if len(attributes) > SERVICE_ATTRIBUTES_MAX_ENTRIES:
        raise ValueError(f"service_attributes must have at most {SERVICE_ATTRIBUTES_MAX_ENTRIES} names")
    for name, value in attributes.items():
        if not re.fullmatch(SERVICE_ATTRIBUTE_NAME_PATTERN, name):
            raise ValueError(f"service_attributes name {name!r} must match {SERVICE_ATTRIBUTE_NAME_PATTERN}")
        _validate_service_attribute_value(name, value, depth=0)
    if len(json.dumps(attributes, separators=(",", ":")).encode()) > SERVICE_ATTRIBUTES_MAX_BYTES:
        raise ValueError(f"service_attributes must be at most {SERVICE_ATTRIBUTES_MAX_BYTES} bytes as JSON")


def _validate_service_attribute_value(name: str, value: JsonValue, *, depth: int) -> None:
    if isinstance(value, str):
        try:
            value.encode()
        except UnicodeEncodeError as exc:
            raise ValueError(f"service_attributes[{name!r}] strings must be valid Unicode") from exc
        if len(value) > SERVICE_ATTRIBUTES_MAX_STRING_LENGTH:
            raise ValueError(
                f"service_attributes[{name!r}] strings must be at most {SERVICE_ATTRIBUTES_MAX_STRING_LENGTH} characters"
            )
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"service_attributes[{name!r}] numbers must be finite")
    if value is None or isinstance(value, (bool, int, float)):
        return
    if depth > 0:
        raise ValueError(f"service_attributes[{name!r}] may nest at most one object or array deep")
    children = value.items() if isinstance(value, dict) else ((name, item) for item in value)
    if isinstance(value, dict) and len(value) > SERVICE_ATTRIBUTES_MAX_ENTRIES:
        raise ValueError(f"service_attributes[{name!r}] must have at most {SERVICE_ATTRIBUTES_MAX_ENTRIES} entries")
    if isinstance(value, list) and len(value) > SERVICE_ATTRIBUTES_MAX_ENTRIES:
        raise ValueError(f"service_attributes[{name!r}] must have at most {SERVICE_ATTRIBUTES_MAX_ENTRIES} items")
    for child_name, child in children:
        if isinstance(value, dict) and not re.fullmatch(SERVICE_ATTRIBUTE_NAME_PATTERN, child_name):
            raise ValueError(
                f"service_attributes[{name!r}] key {child_name!r} must match {SERVICE_ATTRIBUTE_NAME_PATTERN}"
            )
        _validate_service_attribute_value(name, child, depth=depth + 1)
