# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import httpx
import pytest
from nemo_helix_ext.cli.commands.plugins import app
from nemo_helix_ext.cli.core.context import CLIContext
from nemo_helix_plugin.client.client import NemoClient
from typer.testing import CliRunner

URL = "https://publisher.test/manifest.yaml"
DIGEST = "a" * 64
PREFIX = "/apis/plugins/v2"
REVIEW = {
    "manifest": {
        "schema_version": 3,
        "plugin": {
            "name": "phoenix",
            "title": "Phoenix",
            "components": {
                "tasks": [
                    {"name": "check", "source": {"image": "example/phoenix@sha256:" + DIGEST}, "command": ["check"]}
                ]
            },
        },
    },
    "manifest_sha256": DIGEST,
}


@pytest.mark.parametrize(
    "args,method,path,payload",
    [
        (["preview", URL], "POST", "/preview", {"url": URL}),
        (
            ["install", URL, "--manifest-sha256", DIGEST, "--yes"],
            "POST",
            "/installations",
            {"url": URL, "manifest_sha256": DIGEST, "consent": True},
        ),
        (["get", "phoenix"], "GET", "/installations/phoenix", None),
        (
            ["enable", "phoenix", "--if-revision", "reviewed"],
            "PATCH",
            "/installations/phoenix",
            {"enabled": True, "if_revision": "reviewed"},
        ),
        (
            ["disable", "phoenix", "--if-revision", "reviewed"],
            "PATCH",
            "/installations/phoenix",
            {"enabled": False, "if_revision": "reviewed"},
        ),
        (["uninstall", "phoenix", "--if-revision", "reviewed"], "DELETE", "/installations/phoenix", None),
    ],
)
def test_registry_commands(args: list[str], method: str, path: str, payload: dict | None) -> None:
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert (request.method, request.url.path) == (method, PREFIX + path)
        assert (json.loads(request.content) if request.content else None) == payload
        if method == "DELETE":
            assert request.url.params["if_revision"] == "reviewed"
            return httpx.Response(204)
        return httpx.Response(
            200, json=REVIEW if path == "/preview" else REVIEW | {"enabled": args[0] != "disable", "revision": "next"}
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handle)) as http_client,
        NemoClient(base_url="http://test", http_client=http_client) as client,
    ):
        ctx = CLIContext(overrides={"base_url": "http://test"}, _client=client)
        runner = CliRunner()
        result = runner.invoke(app, [*args, "-f", "code"], obj=ctx)
        assert result.exit_code == 0, result.exception
        compile(result.stdout, "<generated-client-call>", "exec")
        assert "DeployablePluginsClient" in result.stdout and not seen
        result = runner.invoke(app, [*args, "-f", "json"], obj=ctx)
        assert result.exit_code == 0, result.exception
        assert len(seen) == 1
        if method != "DELETE":
            assert json.loads(result.stdout)["manifest_sha256"] == DIGEST


def test_noninteractive_install_requires_explicit_consent() -> None:
    result = CliRunner().invoke(app, ["install", URL, "--manifest-sha256", DIGEST])
    assert result.exit_code == 2 and "--yes" in result.output
