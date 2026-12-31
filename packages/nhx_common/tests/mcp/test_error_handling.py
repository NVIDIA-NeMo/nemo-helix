# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for shared MCP error response formatting."""

from __future__ import annotations

import httpx
from nemo_helix_plugin.client.errors import (
    BadRequestError,
    NemoHTTPError,
    NemoTransportError,
    NotFoundError,
    PermissionDeniedError,
)
from nhx.common.mcp import format_error_response


def test_format_error_response_returns_structured_error() -> None:
    response = format_error_response(ValueError("bad input"))

    assert response["success"] is False
    assert response["error"] == {
        "code": "ValueError",
        "message": "bad input",
        "hint": "Check the MCP server logs for details, then retry after fixing the request or platform state.",
        "retryable": False,
    }
    assert "error_type" not in response


def test_format_error_response_uses_exception_type_when_message_empty() -> None:
    class EmptyMessageError(Exception):
        pass

    response = format_error_response(EmptyMessageError())

    assert response["error"]["code"] == "EmptyMessageError"
    assert response["error"]["message"] == "EmptyMessageError"


def test_format_error_response_marks_connection_failures_retryable() -> None:
    response = format_error_response(ConnectionError("connection reset"))

    assert response["error"]["retryable"] is True


def test_format_error_response_marks_timeouts_retryable() -> None:
    response = format_error_response(TimeoutError("request timed out"))

    assert response["error"]["retryable"] is True


def test_format_error_response_returns_platform_detail_not_exception_text() -> None:
    request = httpx.Request("DELETE", "https://platform.internal:8443/apis/entities/v2/workspaces/other")
    response = httpx.Response(403, json={"detail": "You do not have access to this workspace"}, request=request)

    error = format_error_response(PermissionDeniedError(response))["error"]

    assert error["code"] == "PermissionDeniedError"
    assert error["message"] == "You do not have access to this workspace"


def test_format_error_response_hides_platform_address_on_transport_failure() -> None:
    request = httpx.Request("GET", "https://platform.internal:8443/apis/entities/v2/workspaces")
    cause = httpx.ConnectError("cannot connect to platform.internal:8443", request=request)

    error = format_error_response(NemoTransportError(cause))["error"]

    assert error["message"] == "Could not reach the platform"
    assert "platform.internal" not in str(error)
    assert error["retryable"] is True


def test_format_error_response_does_not_return_a_gateway_error_page() -> None:
    response = httpx.Response(502, text="<html>502 Bad Gateway from ingress-7</html>")

    error = format_error_response(NemoHTTPError(response))["error"]

    assert error["message"] == "Platform request failed (HTTP 502)"


def test_format_error_response_keeps_platform_message_for_client_errors_with_a_bound() -> None:
    response = httpx.Response(400, json={"detail": "x" * 2000})

    message = format_error_response(BadRequestError(response))["error"]["message"]

    assert message == "x" * 500


def test_format_error_response_handles_client_error_with_empty_body() -> None:
    error = format_error_response(NotFoundError(httpx.Response(404)))["error"]

    assert error["message"] == "Platform request failed (HTTP 404)"
