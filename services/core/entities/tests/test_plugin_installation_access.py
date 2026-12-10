# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from contextlib import aclosing
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.config import AuthConfig
from nhx.core.entities.api.v2.entity_access import (
    get_control_entity_list_workspaces,
    registry_request_context,
    require_control_entity_access,
)


def peer(host: str, headers: tuple[tuple[bytes, bytes], ...] = ()) -> Request:
    return Request(
        {
            "type": "http",
            "scheme": "http",
            "server": ("localhost", 8080),
            "client": (host, 1234),
            "path": "/",
            "headers": [(b"host", b"localhost:8080"), *headers],
        }
    )


@pytest.mark.parametrize(
    "actor,workspace,success",
    [
        ("service:plugins", "system", True),
        ("user", "system", False),
        ("service:plugins", "default", False),
        ("service:studio", "system", False),
    ],
)
async def test_raw_registry_is_service_private(actor: str, workspace: str, success: bool) -> None:
    client = AuthClient(config=AuthConfig(enabled=True), principal=Principal(id=actor))
    if success:
        await require_control_entity_access(client, workspace, "plugins_installation", "create")
    else:
        with pytest.raises(HTTPException, match="private"):
            await require_control_entity_access(client, workspace, "plugins_installation", "create")
    with pytest.raises(HTTPException):
        await get_control_entity_list_workspaces(client, AsyncMock(), "plugins_installation", None)


@pytest.mark.parametrize(
    "enabled,actor,host,headers,success",
    [
        (True, "service:plugins", "127.0.0.1", (), True),
        (False, "service:plugins", "127.0.0.1", (), False),
        (True, "user", "127.0.0.1", (), False),
        (True, "service:plugins", "10.0.0.2", (), False),
        (True, "service:plugins", "127.0.0.1", ((b"x-forwarded-host", b"localhost"),), False),
        (True, "service:plugins", "127.0.0.1", ((b"origin", b"https://other.example"),), False),
    ],
)
async def test_raw_local_mutations_require_the_same_opt_in_peer_boundary(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    actor: str,
    host: str,
    headers: tuple[tuple[bytes, bytes], ...],
    success: bool,
) -> None:
    monkeypatch.setenv("NEMO_PLUGINS_LOCAL_ADMIN", str(enabled).lower())
    client = AuthClient(config=AuthConfig(enabled=False), principal=Principal(id=actor))
    async with aclosing(registry_request_context(peer(host, headers))) as context:
        await anext(context)
        if success:
            await require_control_entity_access(client, "system", "plugins_installation", "update")
        else:
            with pytest.raises(HTTPException):
                await require_control_entity_access(client, "system", "plugins_installation", "update")
    with pytest.raises(HTTPException):
        await require_control_entity_access(client, "system", "plugins_installation", "update")
