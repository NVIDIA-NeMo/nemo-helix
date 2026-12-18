# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Browser session resolution for the OIDC broker and gateway auth callout."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException, Request
from nhx.common.auth.browser_session_origin import web_session_origins
from nhx.common.auth.models import Principal
from nhx.common.config import AuthConfig, get_platform_config
from nhx.core.entities.app.repository import AccountCredentialRecord

WEB_SESSION_COOKIE = "nhx_session"
# Bump when a change must invalidate existing sessions (they sign in again; old rows expire).
WEB_SESSION_VERSION = 1
WEB_SESSION_CSRF_HEADER = "x-source"
WEB_SESSION_CSRF_VALUE = "NeMo Studio"


def web_sessions_enabled(config: AuthConfig) -> bool:
    return config.oidc.brokered_login_enabled


def require_web_session_write_origin(request: Request, config: AuthConfig) -> None:
    if request.headers.get(WEB_SESSION_CSRF_HEADER) != WEB_SESSION_CSRF_VALUE:
        raise HTTPException(status_code=403, detail="Missing or invalid X-Source")
    trusted = web_session_origins(config, get_platform_config().effective_advertised_base_url)
    origins = request.headers.getlist("origin")
    if len(origins) != 1 or origins[0] not in trusted:
        raise HTTPException(status_code=403, detail="Untrusted Studio origin")


def principal_from_record(record: AccountCredentialRecord, *, client_profile_id: str | None = None) -> Principal | None:
    principal_id = record.public_metadata.get("principal_id")
    email = record.public_metadata.get("email")
    groups = record.public_metadata.get("groups")
    aliases = record.public_metadata.get("authz_aliases")
    if (
        not isinstance(principal_id, str)
        or not principal_id
        or (email is not None and not isinstance(email, str))
        or not isinstance(groups, list)
        or not all(isinstance(group, str) for group in groups)
        or not isinstance(aliases, list)
        or not all(isinstance(alias, str) for alias in aliases)
    ):
        return None
    if record.public_metadata.get("session_version") != WEB_SESSION_VERSION:
        return None
    return Principal(
        id=principal_id,
        client_profile_id=client_profile_id,
        email=email,
        groups=groups,
        account_id=record.subject_account_id,
        authz_aliases=aliases,
    )


@dataclass(frozen=True)
class WebSessionAuthentication:
    principal: Principal
    scopes: list[str]
    expires_at: int
