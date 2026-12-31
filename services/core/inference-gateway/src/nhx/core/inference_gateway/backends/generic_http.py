# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Request preparation for generic HTTP model providers."""

import json
import logging
import re
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException, Request
from fastapi import status as http_status
from multidict import CIMultiDict
from nhx.core.inference_gateway.backends.request import NextRequestInfo

logger = logging.getLogger(__name__)

REQUEST_HEADERS_TO_DROP = frozenset(
    {
        "host",
        "authorization",
        "cookie",
        "x-api-key",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-forwarded-for",
        "transfer-encoding",
    }
)
_DEFAULT_AUTH_HEADER_FORMAT = "Authorization: Bearer <auth_secret>"
# Revalidate persisted formats at use time; keep in sync with the models service validator.
_AUTH_SECRET_PLACEHOLDER_RE = re.compile(r"<auth_secret>|\{\{[ \t]*auth_secret[ \t]*\}\}")
_AUTH_HEADER_FORBIDDEN_CHARS = frozenset("{}\r\n")


def sanitize_error_response(status: int, headers: Mapping[str, str], body: str) -> tuple[str, dict[str, str]]:
    return body, {key: value for key, value in headers.items() if key.lower() == "retry-after"}


def sanitize_exception(exc: Exception) -> Exception:
    return exc


def render_auth_header(secret_value: str, auth_header_format: str | None) -> tuple[str, str]:
    """Render a literal auth header, validating placeholder syntax without echoing invalid input."""
    template = auth_header_format or _DEFAULT_AUTH_HEADER_FORMAT
    parts = _AUTH_SECRET_PLACEHOLDER_RE.split(template)
    if len(parts) != 2 or any(_AUTH_HEADER_FORBIDDEN_CHARS.intersection(part) for part in parts):
        raise ValueError(
            "Provider auth_header_format is invalid: it must contain exactly one '<auth_secret>' "
            "(or legacy '{{ auth_secret }}') placeholder"
        )
    rendered = parts[0] + secret_value + parts[1]
    header_name, _, header_value = rendered.partition(": ")
    return header_name, header_value


def normalize_proxy_url(host_url: str, trailing_uri: str) -> str:
    """Join the provider URL and request path, removing an overlapping /v1 boundary."""
    endpoint = urlsplit(host_url)
    host_path = endpoint.path.rstrip("/")
    trailing_uri = trailing_uri.lstrip("/")
    if host_path.endswith("/v1") and trailing_uri.startswith("v1/"):
        trailing_uri = trailing_uri[3:]
    # Join only the path: endpoint query parameters belong after the completed path.
    return urlunsplit(endpoint._replace(path=f"{host_path}/{trailing_uri}"))


async def build_next_request(
    request: Request,
    host_url: str,
    trailing_uri: str,
    auth_token: str | None = None,
    auth_header_format: str | None = None,
    body: dict | bytes | None = None,
    default_extra_body: dict | None = None,
    default_extra_headers: dict | None = None,
    required_extra_body: dict | None = None,
    required_extra_headers: dict | None = None,
    request_headers: dict[str, str] | None = None,
) -> NextRequestInfo:
    """Prepare an HTTP request with provider defaults, required overrides, and secret auth.

    Middleware-supplied request_headers replace the incoming headers, but neither may
    forward caller credentials. Provider auth is applied after all header overrides.
    """
    next_url = normalize_proxy_url(host_url, trailing_uri)
    source_headers = request_headers if request_headers is not None else request.headers
    headers = CIMultiDict((k, v) for k, v in source_headers.items() if k.lower() not in REQUEST_HEADERS_TO_DROP)

    if default_extra_headers:
        for key, value in default_extra_headers.items():
            if key not in headers:
                headers[key] = value
    if required_extra_headers:
        for key, value in required_extra_headers.items():
            headers[key] = value

    body_bytes = await _get_body_bytes(request, body, default_extra_body, required_extra_body)
    if body_bytes is not None:
        headers["content-length"] = str(len(body_bytes))

    if auth_token:
        try:
            header_name, header_value = render_auth_header(auth_token, auth_header_format)
        except ValueError as exc:
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid provider authentication configuration: {exc}",
            ) from exc
        headers[header_name] = header_value

    return NextRequestInfo(
        url=next_url,
        body=body_bytes,
        headers=headers,
        method=request.method,
        query_params=dict(request.query_params),
    )


async def _get_body_bytes(
    request: Request,
    body: dict | bytes | None,
    default_extra_body: dict | None,
    required_extra_body: dict | None,
) -> bytes | None:
    """Merge defaults < request body < required values; forward non-JSON bytes unchanged."""
    if request.method not in ["POST", "PUT", "PATCH"]:
        return None

    if isinstance(body, bytes):
        return body
    if body is not None:
        incoming_body = body
    else:
        incoming_body_bytes = await request.body()
        try:
            incoming_body = json.loads(incoming_body_bytes)
        except (json.JSONDecodeError, TypeError):
            logger.debug("Request body is not JSON, using raw bytes")
            return incoming_body_bytes

    default_extra_body = default_extra_body or {}
    required_extra_body = required_extra_body or {}
    merged_body = {**default_extra_body, **incoming_body, **required_extra_body}
    return json.dumps(merged_body).encode()
