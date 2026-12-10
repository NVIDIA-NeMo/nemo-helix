# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import httpx
import pytest
from nhx_evals_sdk.metrics.redaction import (
    describe_error,
    redact_url_queries,
    redact_url_queries_in_http_logs,
    safe_error,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "401 for url 'https://judge.example.test/v1?sig=secret-token'",
            "401 for url 'https://judge.example.test/v1?<redacted>",
            id="quoted-url-loses-its-closing-quote",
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


@pytest.mark.parametrize(
    "url",
    [
        "https://judge.example.test/v1?name=o'brien&sig=secret-token",
        "https://judge.example.test/it's/v1?sig=secret-token",
        "https://judge.example.test/v1?filter=(a)&sig=secret-token",
    ],
)
def test_an_apostrophe_or_parenthesis_in_a_url_does_not_end_the_redaction(url: str) -> None:
    assert "secret-token" not in redact_url_queries(f"Client error '401 Unauthorized' for url '{url}'")


def test_a_known_url_is_removed_exactly_whatever_surrounds_it() -> None:
    url = "https://judge.example.test/v1?sig=secret-token"

    assert redact_url_queries(f'{{"echo":"{url}","next":"kept"}}', urls=[url]) == (
        '{"echo":"https://judge.example.test/v1?<redacted>","next":"kept"}'
    )


def test_a_known_query_and_its_long_values_are_removed_wherever_they_are_echoed() -> None:
    query = "api-version=1&sig=secret%2Ftoken-value"
    text = "rejected sig=secret%2Ftoken-value; decoded secret/token-value; version 1 kept"

    redacted = redact_url_queries(text, query=query)

    assert "secret" not in redacted
    # A short value is not treated as a secret of its own.
    assert redacted.endswith("version 1 kept")


def test_an_http_error_is_described_from_its_own_request_url() -> None:
    request = httpx.Request("POST", "https://judge.example.test/v1/score?name=o'brien&sig=secret-token")
    error = httpx.HTTPStatusError(
        f"Client error '401 Unauthorized' for url '{request.url}'", request=request, response=httpx.Response(401)
    )

    described = describe_error(error)

    assert "secret-token" not in described
    assert "o'brien" not in described
    assert described.startswith(
        "HTTPStatusError: Client error '401 Unauthorized' for url 'https://judge.example.test/v1/score?<redacted>"
    )


def test_an_error_without_a_url_query_is_returned_as_it_is() -> None:
    error = ValueError("no url here")

    assert safe_error(error) is error


def test_a_url_query_anywhere_in_the_chain_replaces_the_error() -> None:
    cause = RuntimeError("503 for url 'https://judge.example.test/v1?sig=secret-token'")
    error = RuntimeError("Retry attempts exhausted")
    error.__cause__ = cause

    safe = safe_error(error)

    assert safe is not error
    assert str(safe) == (
        "RuntimeError: Retry attempts exhausted "
        "(caused by RuntimeError: 503 for url 'https://judge.example.test/v1?<redacted>)"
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

    def test_a_logged_traceback_loses_the_url_query(self, caplog: pytest.LogCaptureFixture) -> None:
        request = httpx.Request("POST", "https://judge.example.test/v1/chat/completions?name=o'brien&sig=secret-token")
        try:
            try:
                raise httpx.ConnectError(f"cannot reach {request.url}", request=request)
            except httpx.ConnectError as cause:
                raise RuntimeError("request failed") from cause
        except RuntimeError:
            # How the OpenAI client logs a failed request: no arguments, the error as `exc_info`.
            logging.getLogger("openai._base_client").debug("Encountered Exception", exc_info=True)

        # The fully formatted record, as a handler would write it.
        formatted = logging.Formatter().format(caplog.records[-1])
        assert "Traceback (most recent call last)" in formatted
        assert "httpx.ConnectError: cannot reach https://judge.example.test/v1/chat/completions?<redacted>" in formatted
        assert "RuntimeError: request failed" in formatted
        assert "secret-token" not in formatted
        assert "o'brien" not in formatted
        assert "secret-token" not in caplog.text

    def test_logged_headers_keep_their_own_masking(self, caplog: pytest.LogCaptureFixture) -> None:
        headers = httpx.Headers({"Authorization": "Bearer secret-token", "Proxy-Authorization": "Basic secret-token"})

        logging.getLogger("openai._base_client").debug("HTTP Response: %s %s", "POST", headers)
        logging.getLogger("openai._base_client").debug("headers: %s", headers)

        assert "[secure]" in caplog.text
        assert "secret-token" not in caplog.text

    def test_logged_response_headers_lose_url_queries_and_keep_their_masking(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        headers = httpx.Headers(
            [
                ("Authorization", "Bearer bearer-secret"),
                ("Content-Location", "/v1/results/7?sig=secret-token"),
                ("Location", "https://other.example.test/v1?sig=secret-token"),
                ("Link", '<https://judge.example.test/v1?page=2&sig=secret-token>; rel="next"'),
                ("X-Echo", "called https://judge.example.test/v1?sig=secret-token"),
                ("Content-Type", "application/json"),
            ]
        )

        # How the OpenAI client logs a response.
        logging.getLogger("openai._base_client").debug(
            'HTTP Response: %s %s "%i %s" %s', "POST", httpx.URL("https://judge.example.test/v1"), 200, "OK", headers
        )

        assert "secret-token" not in caplog.text
        assert "bearer-secret" not in caplog.text
        assert "'content-location': '/v1/results/7?<redacted>'" in caplog.text
        assert "'content-type': 'application/json'" in caplog.text
        assert "[secure]" in caplog.text
        # The response's own headers are not changed.
        assert headers["Content-Location"] == "/v1/results/7?sig=secret-token"
