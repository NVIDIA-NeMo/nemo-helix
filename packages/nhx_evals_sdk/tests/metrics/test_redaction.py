# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import httpx
import pytest
from nhx_evals_sdk.metrics.redaction import (
    redact_url_queries,
    redact_url_queries_in_http_logs,
    without_url_queries,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "401 for url 'https://judge.example.test/v1?sig=secret-token'",
            "401 for url 'https://judge.example.test/v1?<redacted>'",
            id="quoted-url",
        ),
        pytest.param(
            "POST https://judge.example.test/v1?a=1&sig=secret-token failed",
            "POST https://judge.example.test/v1?<redacted> failed",
            id="url-in-running-text",
        ),
        pytest.param(
            "https://judge.example.test/v1?filter=(a)&sig=secret-token",
            "https://judge.example.test/v1?<redacted>",
            id="parenthesis-in-the-query",
        ),
        pytest.param(
            "https://judge.example.test/models(v1)/score?sig=secret-token next",
            "https://judge.example.test/models(v1)/score?<redacted> next",
            id="parenthesis-in-the-path",
        ),
        pytest.param("is this grounded? no", "is this grounded? no", id="question-mark-outside-a-url"),
        pytest.param("https://judge.example.test/v1", "https://judge.example.test/v1", id="url-without-a-query"),
    ],
)
def test_redact_url_queries(text: str, expected: str) -> None:
    assert redact_url_queries(text) == expected
    assert "secret-token" not in redact_url_queries(text)


def test_an_error_without_a_url_query_is_returned_as_it_is() -> None:
    error = ValueError("no url here")

    assert without_url_queries(error) is error


def test_a_url_query_anywhere_in_the_chain_replaces_the_error() -> None:
    cause = RuntimeError("503 for url 'https://judge.example.test/v1?sig=secret-token'")
    error = RuntimeError("Retry attempts exhausted")
    error.__cause__ = cause

    safe = without_url_queries(error)

    assert safe is not error
    assert str(safe) == (
        "RuntimeError: Retry attempts exhausted "
        "(caused by RuntimeError: 503 for url 'https://judge.example.test/v1?<redacted>')"
    )


class TestHttpLogFilter:
    @pytest.fixture(autouse=True)
    def _filtered(self, caplog: pytest.LogCaptureFixture) -> None:
        redact_url_queries_in_http_logs()
        caplog.set_level(logging.DEBUG, logger="httpx")
        caplog.set_level(logging.DEBUG, logger="openai._base_client")

    def test_a_logged_url_object_loses_its_query(self, caplog: pytest.LogCaptureFixture) -> None:
        # Parsed, so a parenthesis in the query cannot end the match early.
        url = httpx.URL("https://judge.example.test/v1/chat/completions?filter=(a)&sig=secret-token")

        logging.getLogger("httpx").info('HTTP Request: %s %s "%s %d %s"', "POST", url, "HTTP/1.1", 200, "OK")

        assert 'POST https://judge.example.test/v1/chat/completions?<redacted> "HTTP/1.1 200 OK"' in caplog.text
        assert "secret-token" not in caplog.text

    def test_a_logged_url_object_without_a_query_is_unchanged(self, caplog: pytest.LogCaptureFixture) -> None:
        url = httpx.URL("https://judge.example.test/v1/chat/completions")

        logging.getLogger("httpx").info("HTTP Request: %s %s", "POST", url)

        assert "POST https://judge.example.test/v1/chat/completions" in caplog.text
        assert "<redacted>" not in caplog.text

    def test_logged_request_options_lose_their_query_parameters(self, caplog: pytest.LogCaptureFixture) -> None:
        options = {"method": "post", "url": "/chat/completions", "params": {"sig": "secret-token"}}

        logging.getLogger("openai._base_client").debug("Request options: %s", options)

        assert "'params': '<redacted>'" in caplog.text
        assert "'url': '/chat/completions'" in caplog.text
        assert "secret-token" not in caplog.text
        # The caller's own options are not changed.
        assert options["params"] == {"sig": "secret-token"}
