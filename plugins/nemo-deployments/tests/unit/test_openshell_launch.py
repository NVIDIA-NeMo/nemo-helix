# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import sys

import pytest
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.openshell.launch import run


async def test_agent_uses_proxy_identity_and_preserves_exit_status(httpserver, unused_tcp_port):
    httpserver.expect_request(
        "/apis/inference-gateway/v2/workspaces/team/openai/-/v1/chat/completions",
        method="POST",
        headers={
            "X-NHX-Principal-Id": "service:agents",
            "X-NHX-Principal-On-Behalf-Of": "user-1",
            "X-NHX-Principal-On-Behalf-Of-Groups": "research",
            "X-NHX-Subject-Account-Id": "account:alice",
        },
    ).respond_with_json({"ok": True})
    command = [
        sys.executable,
        "-c",
        f"""
import json, urllib.request
request = urllib.request.Request(
    "http://127.0.0.1:{unused_tcp_port}/apis/inference-gateway/v2/workspaces/team/openai/-/v1/chat/completions",
    data=b"{{}}", headers={{"X-NHX-Principal-Id": "spoofed", "X-NHX-Principal-On-Behalf-Of": "spoofed"}},
)
assert json.load(urllib.request.urlopen(request)) == {{"ok": True}}
raise SystemExit(17)
""",
    ]
    assert (
        await run(
            command,
            upstream=httpserver.url_for("/"),
            principal="agents",
            on_behalf_of="user-1",
            port=unused_tcp_port,
            creator_context=AuthContext(
                principal_id="user-1", principal_groups=["research"], principal_account_id="account:alice"
            ),
        )
        == 17
    )
    httpserver.check_assertions()


async def test_bearer_proxy_sends_the_placeholder_and_no_identity(httpserver, unused_tcp_port, monkeypatch):
    monkeypatch.setenv("NHX_PLATFORM_ACCESS_TOKEN", "openshell:resolve:env:placeholder")
    received = []

    def record(request):
        received.append(dict(request.headers))
        from werkzeug.wrappers import Response

        return Response("{}", content_type="application/json")

    httpserver.expect_request("/apis/entities/v2/workspaces").respond_with_handler(record)
    command = [
        sys.executable,
        "-c",
        f"""
import urllib.request
request = urllib.request.Request(
    "http://127.0.0.1:{unused_tcp_port}/apis/entities/v2/workspaces",
    headers={{"Authorization": "Bearer spoofed", "X-NHX-Principal-Id": "spoofed", "X-NHX-Principal-On-Behalf-Of": "spoofed"}},
)
urllib.request.urlopen(request).read()
""",
    ]

    assert (
        await run(
            command, upstream=httpserver.url_for("/"), port=unused_tcp_port, bearer_env="NHX_PLATFORM_ACCESS_TOKEN"
        )
        == 0
    )

    (headers,) = received
    assert headers["Authorization"] == "Bearer openshell:resolve:env:placeholder"
    assert not [name for name in headers if name.lower().startswith("x-nhx-")]


@pytest.mark.parametrize(
    "arguments",
    [
        {"bearer_env": "NHX_MISSING_PLACEHOLDER"},
        {"bearer_env": "NHX_PLATFORM_ACCESS_TOKEN", "principal": "agents", "on_behalf_of": "user-1"},
        {"principal": "agents"},
        {},
    ],
)
async def test_proxy_refuses_an_ambiguous_or_missing_identity(unused_tcp_port, monkeypatch, arguments):
    monkeypatch.setenv("NHX_PLATFORM_ACCESS_TOKEN", "openshell:resolve:env:placeholder")
    with pytest.raises(ValueError):
        await run([sys.executable, "-c", "pass"], upstream="http://127.0.0.1:9", port=unused_tcp_port, **arguments)
