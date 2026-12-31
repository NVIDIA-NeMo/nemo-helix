# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Public listener boundary for the platform runner's direct API ingress."""

from fastapi import HTTPException
from nhx.common.auth.headers import TRUSTED_IDENTITY_HEADERS
from nhx.common.config import get_auth_config
from nhx.core.auth.api.v2.authenticate import TokenIssuerBoundaryMisconfigurationError, get_issuer_boundary
from nhx.core.auth.api.v2.workload_token_exchange import get_workload_token_exchange_service
from nhx.core.auth.oidc_broker.session_auth import authenticate_web_session, session_bearer_token
from nhx.core.auth.oidc_broker.web_session import WEB_SESSION_COOKIE
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_UNSIGNED_IDENTITY_HEADERS = frozenset(name.encode("ascii") for name in TRUSTED_IDENTITY_HEADERS) | {
    b"x-nhx-authorized",
}


async def _check_issuers(request: Request) -> None:
    boundary = await get_issuer_boundary(request)
    try:
        await boundary.check(get_workload_token_exchange_service(request))
    except TokenIssuerBoundaryMisconfigurationError as exc:
        raise HTTPException(500, "Authentication token issuers are misconfigured") from exc


async def direct_session_bearer(request: Request) -> str | None:
    if WEB_SESSION_COOKIE not in request.cookies:
        return None
    config = get_auth_config()
    session = await authenticate_web_session(request, config)
    await _check_issuers(request)
    # Used only by AuthorizationMiddleware and its AuthClient. Do not add this to
    # request/response headers or return the callout's HTTP response to the browser.
    return await session_bearer_token(config, session)


class DirectBearerIngressMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            # AuthorizationMiddleware authenticates HTTP, not WebSocket connections.
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] == "http":
            headers = []
            for name, value in scope["headers"]:
                key = name.lower()
                if key in _UNSIGNED_IDENTITY_HEADERS or key.startswith(
                    (b"x-nhx-principal-", b"x-nhx-actor-", b"x-nhx-subject-")
                ):
                    await JSONResponse({"detail": "Unsigned identity headers are not accepted"}, status_code=400)(
                        scope, receive, send
                    )
                    return
                # Internal clients also send this advisory logging hint with a bearer.
                # Do not reject those calls or let an external caller suppress logging.
                if key != b"x-nhx-internal":
                    headers.append((name, value))
            scope = {**scope, "headers": headers}
            request = Request(scope)
            if "authorization" in request.headers or "x-api-key" in request.headers:
                try:
                    await _check_issuers(request)
                except HTTPException as exc:
                    await JSONResponse({"detail": exc.detail}, status_code=exc.status_code)(scope, receive, send)
                    return
        await self.app(scope, receive, send)
