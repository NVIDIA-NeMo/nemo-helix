# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backend dispatch; transport, middleware and response processing remain shared."""

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException, Request
from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig, GenericHTTPBackendConfig
from nemo_helix_plugin.models.types import ModelProvider
from nhx.core.inference_gateway.backends.aws import AWSBackendSession
from nhx.core.inference_gateway.backends.generic_http import build_next_request
from nhx.core.inference_gateway.backends.request import NextRequestInfo

aws_session = AWSBackendSession()


async def build_provider_request(
    request: Request,
    provider: ModelProvider,
    trailing_uri: str,
    *,
    secret_value: str | None = None,
    body: dict | None = None,
    request_headers: dict[str, str] | None = None,
    context_headers: dict[str, str] | None = None,
) -> NextRequestInfo:
    config = provider.connection_config
    try:
        if isinstance(config, GenericHTTPBackendConfig):
            endpoint = config.host_url
            region = None
        else:
            assert isinstance(config, BedrockRuntimeBackendConfig)
            endpoint, region = await aws_session.runtime_endpoint(config.region)
            endpoint = config.endpoint_url or endpoint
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
        prepared.headers.update(context_headers or {})
        if region is not None:
            # Unlike legacy HTTP, signed requests preserve duplicate query parameters.
            prepared.query_params = list(request.query_params.multi_items())
            return await aws_session.sign(prepared, region)
        return prepared
    except (BotoCoreError, ClientError, ValueError) as exc:
        if isinstance(config, GenericHTTPBackendConfig):
            raise
        raise HTTPException(
            status_code=502,
            detail=f"AWS backend request preparation failed ({type(exc).__name__}); check gateway AWS region and credentials",
        ) from exc
