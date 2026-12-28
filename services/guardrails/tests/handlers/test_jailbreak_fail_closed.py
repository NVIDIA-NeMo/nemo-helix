# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``/checks`` blocks when the jailbreak detector can't give a verdict.

Since NeMo Guardrails 0.25 the jailbreak model rail fails closed: a detector that is down, or that
answers without a verdict, blocks the input instead of letting it through. So does input over the
detector's 2,048-token limit, which it can't inspect in full. Both engines report these as an
ordinary block, so callers get a blocked check rather than an error. These tests pin that down
against a real detector endpoint, on the same calls the ``/checks`` handler makes.
"""

import json

import pytest
from nemoguardrails import RailsConfig
from nhx.guardrails.app.handlers.utils import run_check_async, run_generate_async, uses_iorails
from nhx.guardrails.app.schemas.utils.response_transformers import (
    create_guardrail_check_response_from_generation_response,
)
from nhx.guardrails.app.services.rails.engine import IORAILS_ENGINE_ENV, create_rails_engine, retire_rails_engine
from nhx.guardrails.entities.enums import StatusEnum
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Response

RAIL = "jailbreak detection model"


def _config(detector: HTTPServer) -> RailsConfig:
    return RailsConfig.from_content(
        config={
            "models": [
                {"type": "main", "engine": "nim", "model": "unused", "parameters": {"base_url": "http://unused"}}
            ],
            "rails": {
                "config": {"jailbreak_detection": {"server_endpoint": detector.url_for("/jailbreak")}},
                "input": {"flows": [RAIL]},
            },
        }
    )


async def _check(detector: HTTPServer, text: str, *, iorails: bool, monkeypatch: pytest.MonkeyPatch) -> StatusEnum:
    """Run an input check the way the ``/checks`` handler does and return its overall status."""
    monkeypatch.setenv(IORAILS_ENGINE_ENV, "true" if iorails else "false")
    engine = create_rails_engine(_config(detector))
    assert uses_iorails(engine) is iorails
    messages = [{"role": "user", "content": text}]
    try:
        if iorails:
            response = await run_check_async(engine, messages=messages, rail_types=["input"])
        else:
            # The handler turns rail exceptions on for checks.
            engine.config.enable_rails_exceptions = True
            response = await run_generate_async(
                engine, messages=messages, options={"rails": ["input"], "log": {"activated_rails": True}}
            )
    finally:
        retire_rails_engine(engine)

    check = create_guardrail_check_response_from_generation_response(
        response, rails=[RAIL], exclude_activated_rails_options=False
    )
    return check.status


def _detector_answers(detector: HTTPServer, body: str, status: int = 200) -> None:
    detector.expect_request("/jailbreak", method="POST").respond_with_response(
        Response(body, status=status, content_type="application/json")
    )


@pytest.fixture(params=[False, True], ids=["llmrails", "iorails"])
def iorails(request: pytest.FixtureRequest) -> bool:
    return request.param


async def test_benign_input_passes_when_the_detector_says_no_jailbreak(
    httpserver: HTTPServer, iorails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards against failing closed on every request, e.g. if the library's input-length check broke."""
    _detector_answers(httpserver, json.dumps({"jailbreak": False}))

    assert await _check(httpserver, "hello", iorails=iorails, monkeypatch=monkeypatch) == StatusEnum.SUCCESS


@pytest.mark.parametrize(
    "body, status",
    [
        pytest.param("upstream unavailable", 503, id="detector-error"),
        pytest.param(json.dumps({"score": 0.1}), 200, id="no-verdict"),
    ],
)
async def test_input_is_blocked_when_the_detector_gives_no_verdict(
    httpserver: HTTPServer, iorails: bool, body: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _detector_answers(httpserver, body, status)

    assert await _check(httpserver, "hello", iorails=iorails, monkeypatch=monkeypatch) == StatusEnum.BLOCKED


async def test_input_over_the_token_limit_is_blocked_without_calling_the_detector(
    httpserver: HTTPServer, iorails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _detector_answers(httpserver, json.dumps({"jailbreak": False}))

    status = await _check(httpserver, "hello world " * 3000, iorails=iorails, monkeypatch=monkeypatch)

    assert status == StatusEnum.BLOCKED
    assert httpserver.log == []
