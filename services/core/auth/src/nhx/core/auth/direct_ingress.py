# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Public listener boundary for the platform runner's bearer-only ingress."""

from nhx.core.auth.api.v2.authenticate import TokenIssuerBoundaryMisconfigurationError, get_issuer_boundary
from nhx.core.auth.api.v2.workload_token_exchange import get_workload_token_exchange_service
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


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
            if "authorization" in request.headers or "x-api-key" in request.headers:
                boundary = await get_issuer_boundary(request)
                try:
                    await boundary.check(get_workload_token_exchange_service(request))
                except TokenIssuerBoundaryMisconfigurationError:
                    await JSONResponse({"detail": "Authentication token issuers are misconfigured"}, status_code=500)(
                        scope, receive, send
                    )
                    return
        await self.app(scope, receive, send)
