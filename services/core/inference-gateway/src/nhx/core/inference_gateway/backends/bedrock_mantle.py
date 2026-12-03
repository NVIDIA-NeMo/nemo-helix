# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mantle's OpenAI Models catalog, independent of inference API path prefixes."""

from typing import Any

from fastapi import HTTPException, Request
from nemo_helix_plugin.models.backends import BedrockMantleBackendConfig
from nemo_helix_plugin.models.types import ModelProvider
from nhx.common.auth.headers import TRUSTED_IDENTITY_HEADERS
from nhx.common.observability import INTERNAL_REQUEST_HEADER
from nhx.core.inference_gateway.backends.aws import AWSBackendSession, sanitize_exception
from nhx.core.inference_gateway.backends.generic_http import build_next_request
from nhx.core.inference_gateway.backends.request import NextRequestInfo
from yarl import URL


async def build_discovery_request(request: Request, provider: ModelProvider, aws: AWSBackendSession) -> NextRequestInfo:
    config = provider.connection_config
    assert isinstance(config, BedrockMantleBackendConfig)
    try:
        endpoint, region = await aws.mantle_endpoint(config.region, config.endpoint_url)
        # Catalog always lives at the origin's /v1/models, even for /openai/v1 inference.
        # https://docs.aws.amazon.com/bedrock/latest/userguide/models-get-info.html
        prepared = await build_next_request(
            request,
            host_url=str(URL(endpoint).origin()),
            trailing_uri="v1/models",
            default_extra_headers=provider.default_extra_headers,
            required_extra_headers=provider.required_extra_headers,
        )
        # Discovery never delegates the Helix caller to the upstream, even if provider
        # extras try to reintroduce platform headers. Keep ordinary inference unchanged.
        for name in list(prepared.headers):
            if name.lower() in TRUSTED_IDENTITY_HEADERS or name.lower() == INTERNAL_REQUEST_HEADER.lower():
                prepared.headers.popall(name, None)
        # AWS documents OpenAI's unpaginated Models list. Do not invent cursor operations
        # or allow caller query parameters to turn controller discovery into a partial list.
        prepared.query_params = {}
        return await aws.sign(prepared, region, "bedrock-mantle")
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Bedrock Mantle discovery preparation failed ({sanitize_exception(exc)}); check gateway AWS region and credentials",
        ) from None


def validate_catalog(response: object) -> dict[str, Any]:
    """Reject the entire malformed catalog; never publish a partial/empty fallback."""
    if (
        not isinstance(response, dict)
        or response.get("object") != "list"
        or not isinstance(response.get("data"), list)
        or any(
            not isinstance(model, dict) or not isinstance(model.get("id"), str) or not model["id"]
            for model in response["data"]
        )
    ):
        raise HTTPException(status_code=502, detail="Invalid Bedrock Mantle model discovery response")
    # Membership is not a claim that a model supports every inference API/path.
    return {"object": "list", "data": response["data"]}
