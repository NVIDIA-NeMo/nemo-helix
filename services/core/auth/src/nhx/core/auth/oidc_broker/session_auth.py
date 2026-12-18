# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Session authentication shared by the direct listener and gateway callout."""

import time

from fastapi import HTTPException, Request
from nhx.common.auth.broker_tokens import mint_broker_access_token
from nhx.common.config import AuthConfig
from nhx.core.auth.oidc_broker.routes import get_credential_store, resolve_web_session
from nhx.core.auth.oidc_broker.web_session import (
    WebSessionAuthentication,
    require_web_session_write_origin,
    web_sessions_enabled,
)
from nhx.core.entities.app.repository import AccountCredentialStore


async def authenticate_web_session(
    request: Request, config: AuthConfig, store: AccountCredentialStore | None = None
) -> WebSessionAuthentication:
    if not web_sessions_enabled(config):
        raise HTTPException(status_code=401, detail="Invalid session")
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        require_web_session_write_origin(request, config)
    if store is None:
        store = await get_credential_store()
    session = await resolve_web_session(request, store)
    if session is None:
        raise HTTPException(status_code=401, detail="Invalid session")
    return session


async def session_bearer_token(config: AuthConfig, session: WebSessionAuthentication) -> str:
    workload = config.oidc.workload
    if workload is None:
        raise HTTPException(status_code=503, detail="Session bearer authentication requires workload exchange")
    expires_at = min(session.expires_at, int(time.time()) + min(workload.token_ttl_seconds, 60))
    try:
        return await mint_broker_access_token(config, session.principal, expires_at, session.scopes)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Helix token signing is unavailable") from exc
