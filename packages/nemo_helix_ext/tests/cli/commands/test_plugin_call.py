# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import httpx
import pytest
from nemo_helix_ext.cli.commands.plugins import app
from nemo_helix_ext.cli.core.context import CLIContext
from nemo_helix_plugin.client.client import NemoClient
from typer.testing import CliRunner


@pytest.mark.parametrize("write", [False, True])
def test_calls_use_context_and_preserve_json(write: bool) -> None:
    requests = []

    def respond(r: httpx.Request) -> httpx.Response:
        requests.append(r)
        assert r.url.path == "/apis/plugins/v2/workspaces/research/calls/phoenix/status/detail"
        assert r.url.params["limit"] == "1"
        assert r.method == ("POST" if write else "GET")
        assert (json.loads(r.content) if write else r.content) == ({"test": True} if write else b"")
        return httpx.Response(200, json={"ok": True})

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as http_client,
        NemoClient(base_url="http://test", http_client=http_client) as client,
    ):
        ctx = CLIContext(overrides={"base_url": "http://test"}, _client=client)
        args = ["call", "phoenix", "status/detail", "-w", "research", "-q", "limit=1"] + (
            ["--data", '{"test":true}'] if write else []
        )
        r = CliRunner().invoke(app, [*args, "-f", "code"], obj=ctx)
        assert r.exit_code == 0, r.exception
        compile(r.stdout, "<call>", "exec")
        assert not requests
        r = CliRunner().invoke(app, [*args, "-f", "json"], obj=ctx)
        assert r.exit_code == 0, r.exception
        assert json.loads(r.stdout) == {"ok": True} and len(requests) == 1
