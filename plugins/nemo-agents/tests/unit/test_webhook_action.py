# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from nemo_agents_plugin.jobs.post_run_actions import resolve_post_run_action, validate_post_run_action_config
from nemo_agents_plugin.jobs.webhook_action import WebhookPostRunAction
from nemo_helix_plugin.agents.post_run_actions import FabricRuntimeResult, PostRunActionContext
from pytest_httpserver import HTTPServer

_KIND = "agents.webhook"


def _context(config: dict[str, Any], *, response: Any = "All good.") -> PostRunActionContext:
    return PostRunActionContext(
        ctx=MagicMock(workspace="team", job_id="daily-report-202612280900", root=Path()),
        config=config,
        agent_name="reporter",
        agent_config={},
        fabric_result=FabricRuntimeResult(status="succeeded", output={"response": response}, response=response),
    )


def test_the_action_is_installed() -> None:
    assert resolve_post_run_action(_KIND) is WebhookPostRunAction


@pytest.mark.parametrize(
    "config",
    [{}, {"url": "https://a.test", "url_env": "HOOK"}, {"url": "ftp://a.test"}, {"url_env": "HOOK", "format": "teams"}],
)
def test_a_malformed_config_is_refused(config: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="Invalid config for post-run action 'agents.webhook'"):
        validate_post_run_action_config(_KIND, config)


def test_json_payload(httpserver: HTTPServer) -> None:
    httpserver.expect_oneshot_request(
        "/hook",
        method="POST",
        json={
            "agent": "reporter",
            "workspace": "team",
            "job": "daily-report-202612280900",
            "status": "succeeded",
            "output": {"response": "All good."},
        },
    ).respond_with_data("ok")

    WebhookPostRunAction().after_invoke(_context({"url": httpserver.url_for("/hook")}))

    httpserver.check_assertions()


def test_slack_payload_reads_its_url_from_the_environment(
    httpserver: HTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    httpserver.expect_oneshot_request("/slack", method="POST").respond_with_data("ok")
    monkeypatch.setenv("SLACK_WEBHOOK", httpserver.url_for("/slack"))

    WebhookPostRunAction().after_invoke(
        _context({"url_env": "SLACK_WEBHOOK", "format": "slack"}, response="<!channel> " + "x" * 4000)
    )

    [(request, _)] = httpserver.log
    text = json.loads(request.data)["text"]
    assert text.startswith("*reporter* finished (daily-report-202612280900)\n&lt;!channel&gt; x")
    assert text.endswith("x…")
    assert len(text) < 3200


def test_an_unset_url_variable_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_WEBHOOK", raising=False)

    with pytest.raises(ValueError, match="'SLACK_WEBHOOK' is not set"):
        WebhookPostRunAction().after_invoke(_context({"url_env": "SLACK_WEBHOOK"}))


def test_failures_do_not_reveal_the_url(httpserver: HTTPServer) -> None:
    httpserver.expect_oneshot_request("/secret-token").respond_with_data("no", status=404)

    with pytest.raises(RuntimeError) as refused:
        WebhookPostRunAction().after_invoke(_context({"url": httpserver.url_for("/secret-token")}))
    with pytest.raises(RuntimeError) as unreachable:
        WebhookPostRunAction().after_invoke(_context({"url": "http://127.0.0.1:1/secret-token"}))

    assert str(refused.value) == "Webhook returned HTTP 404."
    assert "secret-token" not in str(unreachable.value)
