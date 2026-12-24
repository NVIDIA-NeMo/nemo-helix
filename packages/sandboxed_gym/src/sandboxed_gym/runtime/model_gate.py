# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""Check the actual socket peer and private rollout path before Gym sees a model request."""

import os
import re

from sandboxed_gym.wire import BROKER_AUTH_HEADER, BROKER_TOKEN_ENV, BROKER_URL_ENV


async def _authorize(key: str, source: str) -> bool:
    # Supplied by the Gym model server's environment.
    import httpx

    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False) as client:
            decision = await client.post(
                os.environ[BROKER_URL_ENV].rstrip("/") + "/model/authorize",
                headers={BROKER_AUTH_HEADER: os.environ[BROKER_TOKEN_ENV]},
                json={"key": key, "source": source},
            )
            return decision.status_code == 204
    except (KeyError, httpx.HTTPError):
        return False


class ModelGate:
    """Outermost middleware on the live model server, before prefix stripping."""

    def __init__(self, app, *, authorize=_authorize):
        self.app = app
        self.authorize = authorize

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        peer = scope.get("client")
        path = scope["path"]
        if scope["method"] == "GET" and path in {"/", "/readyz", "/livez", "/health", "/healthz"}:
            return await self.app(scope, receive, send)
        match = re.fullmatch(r"/ng-rollout/([a-f0-9]{32})/v1/responses", path)
        session = [v for k, v in scope["headers"] if k.lower() == b"x-session-id"]
        if (
            match
            and scope["method"] == "POST"
            and peer
            and session == [match[1].encode()]
            and await self.authorize(match[1], peer[0])
        ):
            return await self.app(scope, receive, send)
        await send({"type": "http.response.start", "status": 403, "headers": []})
        await send({"type": "http.response.body", "body": b""})
