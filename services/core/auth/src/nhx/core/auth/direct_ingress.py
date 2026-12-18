# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Public listener boundary for the platform runner's direct API ingress."""

from fastapi import HTTPException
from nhx.common.auth.bearer import MalformedBearerTokenError, parse_bearer_authorization_header
from nhx.common.auth.middleware import PUBLIC_GET_PATHS, is_auth_middleware_excluded_path
from nhx.common.config import get_auth_config
from nhx.common.config.base import AuthListenerPorts
from nhx.core.auth.api.v2.authenticate import TokenIssuerBoundaryMisconfigurationError, get_issuer_boundary
from nhx.core.auth.api.v2.workload_token_exchange import get_workload_token_exchange_service
from nhx.core.auth.oidc_broker.session_auth import authenticate_web_session, session_bearer_token
from nhx.core.auth.oidc_broker.web_session import WEB_SESSION_COOKIE
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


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


_BOOTSTRAP_READS = frozenset({"/health/live", "/health/ready", "/status", "/apis/auth/discovery", "/apis/auth/jwks"})


def _internal_tls_error(request: Request) -> JSONResponse | None:
    """Leave verification and authorization to their normal handlers, never session fallback."""
    path = request.scope["path"]
    if request.scope.get("root_path") or request.url.path != path:
        return JSONResponse({"detail": "Internal listener requires an unprefixed API path"}, status_code=400)
    if request.method in {"GET", "HEAD"} and path in _BOOTSTRAP_READS:
        return None
    if request.method == "POST" and path == "/apis/auth/token":
        return None  # The exchange handler verifies its own subject token.
    # Browser login, gateway-only callouts and other routes excluded from normal
    # bearer/PDP processing must not become data APIs just by adding a header.
    if (
        not path.startswith("/apis/")
        or path in PUBLIC_GET_PATHS
        or (is_auth_middleware_excluded_path(path) and path != "/apis/auth/authenticate")
    ):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    auth = request.headers.getlist("authorization")
    try:
        token = parse_bearer_authorization_header(auth[0]) if len(auth) == 1 else None
    except MalformedBearerTokenError:
        token = None
    if not token:
        return JSONResponse(
            {"detail": "Bearer credential required"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
        )
    return None


class DirectBearerIngressMiddleware:
    def __init__(self, app: ASGIApp, *, ports: AuthListenerPorts | None = None, direct_on_http: bool = True) -> None:
        self.app = app
        self.ports = ports
        self.direct_on_http = direct_on_http

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        internal_tls = False
        if self.ports is not None and scope["type"] in {"http", "websocket"}:
            # ASGI server is the socket's local address. Host, Forwarded and the
            # proxy-adjustable scheme are not evidence of which listener accepted it.
            server = scope.get("server")
            port = server[1] if server else None
            if port == self.ports.http and not self.direct_on_http:
                await self.app(scope, receive, send)
                return
            internal_tls = port == self.ports.https
            if not internal_tls and port != self.ports.http:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await JSONResponse({"detail": "Unknown API listener"}, status_code=403)(scope, receive, send)
                return
        if scope["type"] == "websocket":
            # AuthorizationMiddleware authenticates HTTP, not WebSocket connections.
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] == "http":
            headers = []
            for name, value in scope["headers"]:
                key = name.lower()
                if internal_tls:
                    normalized = key.replace(b"_", b"-")
                    if normalized == b"x-nhx-internal" or key in {b"cookie", b"x-api-key"}:
                        continue
                    if normalized.startswith(b"x-nhx-"):
                        await JSONResponse({"detail": "Reserved Helix headers are not accepted"}, status_code=400)(
                            scope, receive, send
                        )
                        return
                if key.startswith((b"x-nhx-principal-", b"x-nhx-actor-", b"x-nhx-subject-")) or key in {
                    b"x-nhx-scopes",
                    b"x-nhx-authorized",
                }:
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
            if internal_tls and (error := _internal_tls_error(request)) is not None:
                await error(scope, receive, send)
                return
            if "authorization" in request.headers or "x-api-key" in request.headers:
                try:
                    await _check_issuers(request)
                except HTTPException as exc:
                    await JSONResponse({"detail": exc.detail}, status_code=exc.status_code)(scope, receive, send)
                    return
        await self.app(scope, receive, send)
