# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The IGW plugin blocks a request when the jailbreak detector can't give a verdict.

Since NeMo Guardrails 0.25 the jailbreak model rail fails closed. The library reports that as an
ordinary block (the rail stops), so the plugin returns its blocked response rather than an error.
"""

import asyncio
import json

import pytest
from nemo_guardrails_plugin.rails import build_generate_async_options, run_generate_in_new_loop
from nemo_guardrails_plugin.responses import is_blocked_generation_response
from nemoguardrails import RailsConfig
from nemoguardrails.rails.llm.llmrails import LLMRails
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Response


def _input_blocked(detector: HTTPServer, text: str) -> bool:
    rails = LLMRails(
        RailsConfig.from_content(
            config={
                "models": [
                    {"type": "main", "engine": "openai", "model": "unused", "parameters": {"api_key": "unused"}}
                ],
                "rails": {
                    "config": {"jailbreak_detection": {"server_endpoint": detector.url_for("/jailbreak")}},
                    "input": {"flows": ["jailbreak detection model"]},
                },
            }
        )
    )
    response = run_generate_in_new_loop(
        rails,
        messages=[{"role": "user", "content": text}],
        options=build_generate_async_options(["input"], None),
    )
    assert response.log is not None
    return is_blocked_generation_response(response.log)


def _detector_answers(detector: HTTPServer, body: str, status: int = 200) -> None:
    detector.expect_request("/jailbreak", method="POST").respond_with_response(
        Response(body, status=status, content_type="application/json")
    )


async def test_input_passes_when_the_detector_says_no_jailbreak(httpserver: HTTPServer) -> None:
    _detector_answers(httpserver, json.dumps({"jailbreak": False}))

    assert await asyncio.to_thread(_input_blocked, httpserver, "hello") is False


@pytest.mark.parametrize(
    "body, status",
    [
        pytest.param("upstream unavailable", 503, id="detector-error"),
        pytest.param(json.dumps({"score": 0.1}), 200, id="no-verdict"),
    ],
)
async def test_input_is_blocked_when_the_detector_gives_no_verdict(
    httpserver: HTTPServer, body: str, status: int
) -> None:
    _detector_answers(httpserver, body, status)

    assert await asyncio.to_thread(_input_blocked, httpserver, "hello") is True


async def test_input_over_the_token_limit_is_blocked(httpserver: HTTPServer) -> None:
    _detector_answers(httpserver, json.dumps({"jailbreak": False}))

    assert await asyncio.to_thread(_input_blocked, httpserver, "hello world " * 3000) is True
    assert httpserver.log == []
