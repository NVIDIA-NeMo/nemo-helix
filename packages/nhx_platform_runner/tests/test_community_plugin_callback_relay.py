# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from nemo_helix_plugin.config import PluginCallbackRouting
from nhx.platform_runner.community_plugins import callback_relay
from nhx.platform_runner.community_plugins.callback_relay import CallbackRelay
from nhx.platform_runner.community_plugins.invocations import Invocation, InvocationBroker, callback_router


async def test_relay_one_write_without_redirects_and_with_bounded_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = tmp_path / "key"
    key.write_bytes(b"x" * 32)
    config = PluginCallbackRouting(
        worker_id="owner", peers={"owner": "https://owner.test", "peer": "https://peer.test"}, key_file=key
    )
    calls = []
    status = 201
    payload = b"result"

    def handle(r: httpx.Request) -> httpx.Response:
        assert r.url.host == "owner.test" and r.method == "POST" and r.content == b"{}"
        calls.append(r.url.path)
        return httpx.Response(
            status, content=payload, headers={"Location": "https://other.test/", "Set-Cookie": "other=test"}
        )

    monkeypatch.setattr(callback_relay, "_LIMIT", 20)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as transport:
        owner = InvocationBroker(CallbackRelay(config, transport))
        peer = InvocationBroker(CallbackRelay(config.model_copy(update={"worker_id": "peer"}), transport))
        app = FastAPI()
        app.include_router(callback_router(peer, AsyncMock()), prefix="/apis/plugins")
        path = "/apis/plugins/-/callbacks/phoenix/apis/intake/v2/workspaces/default/ingest/spans"
        user = Invocation("phoenix", uuid4(), "d" * 64, "default", "operator", "write", "user-bearer")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://peer.test") as c:
            with owner.open(user) as ticket:
                headers = {"Authorization": "Bearer " + ticket}
                assert (await c.post(path, content=b"x" * 21, headers=headers)).status_code == 413
                assert not calls
                response = await c.post(path, content=b"{}", headers=headers)
                assert response.status_code == 201 and response.content == payload
                assert "location" not in response.headers and "set-cookie" not in response.headers
                status = 307
                assert (await c.post(path, content=b"{}", headers=headers)).status_code == 502
                status = 200
                payload = b"x" * 21
                assert (await c.post(path, content=b"{}", headers=headers)).status_code == 502
                assert calls == [path] * 3


def test_invalid_key_file_is_refused(tmp_path: Path) -> None:
    key = tmp_path / "key"
    key.write_bytes(b"placeholder")
    config = PluginCallbackRouting(worker_id="a", peers={"a": "https://a.test", "b": "https://b.test"}, key_file=key)
    with pytest.raises(ValueError, match="32 bytes"):
        CallbackRelay(config, AsyncMock())
