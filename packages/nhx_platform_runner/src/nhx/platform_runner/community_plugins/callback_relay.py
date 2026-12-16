# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""One-hop owner routing. This layer never possesses or forwards the user's bearer."""

import asyncio
import hashlib
import hmac
import re
from time import time
from typing import Literal

import httpx
from fastapi import HTTPException, Request
from nemo_helix_plugin.community_plugins.invocation import CALLBACK_PREFIX, CAPABILITY_PREFIX, is_invocation_callback
from nemo_helix_plugin.community_plugins.token_contract import PLUGIN_TOKEN_TTL
from nemo_helix_plugin.config import PluginCallbackRouting
from starlette.responses import Response

Operation = Literal["list", "groups", "ingest"]
_SUFFIX = {"list": "spans", "groups": "spans/groups", "ingest": "ingest/spans"}
_HOP = "X-NHX-Plugin-Relayed"
_LIMIT = 16 * 1024 * 1024
_TICKET = re.compile(
    re.escape(CAPABILITY_PREFIX)
    + r"v1\.([a-z][a-z0-9-]{0,31})\.([0-9]{10})\.(read|write)\.([A-Za-z0-9_-]{43})\.([a-f0-9]{64})"
)


def capability(request: Request) -> str:
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not headers[0].startswith("Bearer " + CAPABILITY_PREFIX) or len(headers[0]) > 256:
        raise HTTPException(401, "A live plugin invocation is required")
    return headers[0][7:]


class CallbackRelay:
    def __init__(self, config: PluginCallbackRouting, client: httpx.AsyncClient) -> None:
        self.config = config
        with config.key_file.open("rb") as stream:
            self._key = stream.read(33)
        if len(self._key) != 32:
            raise ValueError("Plugin callback routing key must be exactly 32 bytes")
        self.client = client
        self._slots = asyncio.Semaphore(16)

    def _tag(self, prefix: str, plugin: str, workspace: str) -> str:
        return hmac.new(self._key, "\0".join((prefix, plugin, workspace)).encode(), hashlib.sha256).hexdigest()

    def mint(self, nonce: str, plugin: str, workspace: str, access: Literal["read", "write"]) -> str:
        prefix = f"{CAPABILITY_PREFIX}v1.{self.config.worker_id}.{int(time()) + PLUGIN_TOKEN_TTL}.{access}.{nonce}"
        return prefix + "." + self._tag(prefix, plugin, workspace)

    def owner(self, token: str, plugin: str, workspace: str, method: str) -> str:
        match = _TICKET.fullmatch(token)
        if not match or not hmac.compare_digest(match[5], self._tag(token.rsplit(".", 1)[0], plugin, workspace)):
            raise HTTPException(401, "A live plugin invocation is required")
        if time() >= int(match[2]) or match[1] not in self.config.peers:
            raise HTTPException(401, "A live plugin invocation is required")
        if method == "POST" and match[3] != "write":
            raise HTTPException(403, "Callback is outside the invocation scope")
        return match[1]

    async def forward(
        self, request: Request, owner: str, token: str, plugin: str, workspace: str, operation: Operation
    ) -> Response:
        path = f"{CALLBACK_PREFIX}/{plugin}/apis/intake/v2/workspaces/{workspace}/{_SUFFIX[operation]}"
        if not is_invocation_callback(request.method, path) or _HOP in request.headers:
            raise HTTPException(503, "Callback did not reach its issuing worker")
        query = request.scope.get("query_string", b"")
        if len(query) > 16384:
            raise HTTPException(400, "Callback query too large")
        if self._slots.locked():
            raise HTTPException(503, "Too many concurrent plugin callback relays")
        url = httpx.URL(self.config.peers[owner] + path).copy_with(query=query or None)
        async with self._slots:
            return await self._send(request, url, token, operation)

    async def _send(self, request: Request, url: httpx.URL, token: str, operation: Operation) -> Response:
        headers = {"Authorization": "Bearer " + token, _HOP: "1", "Accept-Encoding": "identity"}
        # Build a fresh request; never merge ambient cookies, principal headers, Host, or client defaults.
        try:
            async with asyncio.timeout(PLUGIN_TOKEN_TTL):
                body = bytearray()
                if operation == "ingest":
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > _LIMIT:
                            raise HTTPException(413, "Callback payload too large")
                        body.extend(chunk)
                    headers["Content-Type"] = "application/json"
                outgoing = httpx.Request(request.method, url, headers=headers, content=bytes(body))
                result = await self.client.send(outgoing, stream=True, follow_redirects=False)
                try:
                    if not result.is_success:
                        raise HTTPException(
                            result.status_code if 400 <= result.status_code < 600 else 502,
                            "Issuing worker refused the callback",
                        )
                    if result.headers.get("content-encoding", "identity").lower() != "identity":
                        raise HTTPException(502, "Unexpected encoded peer response")
                    data = bytearray()
                    async for chunk in result.aiter_bytes():
                        if len(data) + len(chunk) > _LIMIT:
                            raise HTTPException(502, "Callback result too large")
                        data.extend(chunk)
                    return Response(
                        bytes(data),
                        status_code=result.status_code,
                        media_type="application/json",
                        headers={"cache-control": "no-store"},
                    )
                finally:
                    await result.aclose()
        except (httpx.HTTPError, TimeoutError) as exc:
            raise HTTPException(503, "Issuing gateway worker is unavailable") from exc
