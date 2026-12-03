# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backend dispatch; transport, middleware and response processing remain shared."""

import json
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException, Request
from nemo_helix_plugin.models.backends import (
    BedrockMantleBackendConfig,
    BedrockRuntimeBackendConfig,
    GenericHTTPBackendConfig,
    ModelProviderBackendType,
)
from nemo_helix_plugin.models.types import ModelProvider
from nhx.core.inference_gateway.backends import aws, generic_http
from nhx.core.inference_gateway.backends.aws import AWSBackendSession
from nhx.core.inference_gateway.backends.generic_http import build_next_request
from nhx.core.inference_gateway.backends.request import NextRequestInfo
from nhx.core.inference_gateway.backends.request_path_rewrite import effective_rules, rewrite_url, select_prefix
from yarl import URL

aws_session = AWSBackendSession()


def sanitize_error_response(
    request: NextRequestInfo, status: int, headers: Mapping[str, str], body: str
) -> tuple[str, dict[str, str]]:
    backend = generic_http if request.backend_type == ModelProviderBackendType.GENERIC_HTTP else aws
    return backend.sanitize_error_response(status, headers, body)


def sanitize_exception(request: NextRequestInfo, exc: Exception) -> Exception:
    if request.backend_type == ModelProviderBackendType.GENERIC_HTTP:
        return generic_http.sanitize_exception(exc)
    return Exception(aws.sanitize_exception(exc))


def error_log_target(request: NextRequestInfo) -> str:
    if request.backend_type != ModelProviderBackendType.GENERIC_HTTP:
        return request.backend_type.value
    try:
        url = urlsplit(request.url)
        if not url.hostname:
            return request.backend_type.value
        return urlunsplit(url._replace(netloc=url.netloc.rsplit("@", 1)[-1], query="", fragment=""))
    except ValueError:
        return request.backend_type.value


def _encoded_request_path(request: Request, trailing_uri: str) -> str:
    """Reuse wire encoding only while middleware has left the incoming proxy suffix unchanged."""
    _, separator, incoming_suffix = request.scope.get("path", "").partition("/-/")
    raw_path = request.scope.get("raw_path", b"")
    if separator and incoming_suffix == trailing_uri and isinstance(raw_path, bytes):
        _, raw_separator, suffix = raw_path.partition(b"/-/")
        if raw_separator:
            return suffix.decode("ascii")
    return trailing_uri


async def build_provider_request(
    request: Request,
    provider: ModelProvider,
    trailing_uri: str,
    *,
    secret_value: str | None = None,
    body: dict | bytes | None = None,
    request_headers: dict[str, str] | None = None,
    context_headers: dict[str, str] | None = None,
) -> NextRequestInfo:
    config = provider.connection_config
    try:
        service = "bedrock"
        if isinstance(config, GenericHTTPBackendConfig):
            endpoint = config.host_url
            region = None
        else:
            if isinstance(config, BedrockMantleBackendConfig):
                endpoint, region = await aws_session.mantle_endpoint(config.region, config.endpoint_url)
                service = "bedrock-mantle"
            else:
                assert isinstance(config, BedrockRuntimeBackendConfig)
                endpoint, region = await aws_session.runtime_endpoint(config.region)
                endpoint = config.endpoint_url or endpoint
            trailing_uri = _encoded_request_path(request, trailing_uri)
        prepared = await build_next_request(
            request,
            host_url=endpoint,
            trailing_uri=trailing_uri,
            auth_token=secret_value if isinstance(config, GenericHTTPBackendConfig) else None,
            auth_header_format=config.auth_header_format if isinstance(config, GenericHTTPBackendConfig) else None,
            body=body,
            request_headers=request_headers,
            default_extra_body=provider.default_extra_body,
            required_extra_body=provider.required_extra_body,
            default_extra_headers=provider.default_extra_headers,
            required_extra_headers=provider.required_extra_headers,
        )
        # Select against the final upstream body after model mapping and required extras.
        # Catalog discovery is independent, including generic HTTP's existing /v1/models.
        rules = effective_rules(provider.backend_type, provider.request_path_rewrite_rules)
        if rules is not None and not (request.method == "GET" and trailing_uri.strip("/") == "v1/models"):
            model = None
            if rules.model_prefix_overrides:
                try:
                    payload = json.loads(prepared.body) if prepared.body is not None else None
                except (ValueError, UnicodeDecodeError):
                    payload = None
                model = payload.get("model") if isinstance(payload, dict) else None
            prepared.url = rewrite_url(
                endpoint, select_prefix(rules, model), _encoded_request_path(request, trailing_uri)
            )
            prepared.preserve_encoding = True
        if region is None:
            # Keep legacy path preparation without rules. With rules, the endpoint was
            # prepared separately so the raw caller suffix must not be canonicalized again.
            if not prepared.preserve_encoding:
                prepared.url = str(URL(prepared.url))
            # Query forwarding is independent of rewrite rules. Append the raw query only
            # after URL preparation, preserving duplicate keys and caller encoding.
            query = request.scope.get("query_string", b"").decode("ascii")
            if query:
                url = urlsplit(prepared.url)
                prepared.url = urlunsplit(url._replace(query=f"{url.query}&{query}" if url.query else query))
            prepared.query_params = {}
            prepared.preserve_encoding = True
        prepared.headers.update(context_headers or {})
        if region is not None:
            # AWS canonicalizes query parameters before signing, retaining duplicates.
            prepared.query_params = list(request.query_params.multi_items())
            return await aws_session.sign(prepared, region, service)
        return prepared
    except Exception as exc:
        if isinstance(config, GenericHTTPBackendConfig):
            raise
        raise HTTPException(
            status_code=502,
            detail=f"AWS backend request preparation failed ({aws.sanitize_exception(exc)}); check gateway AWS region and credentials",
        ) from None
