# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

MAX_PRINCIPAL_ID_LENGTH = 256

ResolvedTokenKind = Literal["access_key", "oidc_access_token", "workload_access_token", "workload_subject_token"]


class AuthenticateErrorResponse(BaseModel):
    """Bearer token authentication error response."""

    detail: str


class AuthenticateResponse(BaseModel):
    """Successful bearer token authentication response for direct callers."""

    principal: str
    email: str | None = Field(default=None, json_schema_extra={"nullable": True})
    groups: list[str] = Field(default_factory=list)
    scopes: list[str] = Field(default_factory=list)
    jti: str | None = Field(default=None, json_schema_extra={"nullable": True})
    token_kind: ResolvedTokenKind
    on_behalf_of: str | None = Field(default=None, json_schema_extra={"nullable": True})
    on_behalf_of_email: str | None = Field(default=None, json_schema_extra={"nullable": True})
    on_behalf_of_groups: list[str] = Field(default_factory=list)


class WorkloadExchangeSettings(BaseModel, frozen=True):
    """Workload-specific subset of discovery, independent of interactive login clients."""

    token_path: str = Field(validation_alias="workload_token_endpoint")
    client_id: str = Field(validation_alias="workload_client_id", min_length=1)
    audience: str | None = Field(default=None, validation_alias="workload_audience")
    scope: str | None = Field(default=None, validation_alias="workload_scope")

    @field_validator("token_path")
    @classmethod
    def _token_path(cls, endpoint: str) -> str:
        # The advertised endpoint may name the public gateway. Keep only its path.
        path = urlsplit(endpoint).path
        if not path.startswith("/"):
            raise ValueError("Expected an absolute token path")
        return path


class WorkloadTokenResponse(BaseModel, frozen=True):
    """A newly issued workload token and its lifetime in seconds."""

    access_token: str = Field(repr=False, pattern=r"\S")
    expires_in: float = Field(strict=True, gt=0, allow_inf_nan=False)
