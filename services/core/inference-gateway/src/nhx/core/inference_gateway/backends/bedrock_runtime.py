# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bedrock Runtime inference and category-aware catalog discovery (no API translation)."""

import asyncio
from typing import Any, cast

from botocore.exceptions import BotoCoreError, ClientError
from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig
from nemo_helix_plugin.models.types import ModelProvider
from nhx.core.inference_gateway.backends.aws import AWSBackendSession, sanitize_exception

# AWS system-defined inference profile IDs use geographic prefixes or "global.".
# https://docs.aws.amazon.com/bedrock/latest/userguide/cross-region-inference.html
# Keep profile IDs verbatim; never synthesize IDs from foundation models.
_GEOGRAPHIC_PREFIXES = ("us.", "eu.", "apac.", "au.", "jp.", "ca.", "in.", "us-gov.")
_AUTH_ERROR_CODES = frozenset(
    {"AccessDeniedException", "UnrecognizedClientException", "InvalidSignatureException", "ExpiredTokenException"}
)


def model_category(model_id: str) -> str:
    if model_id.startswith("global."):
        return "global"
    if model_id.startswith(_GEOGRAPHIC_PREFIXES):
        return "geographic"
    return "direct"


class BedrockDiscoveryError(Exception):
    """An enabled catalog listing failed; no models from this refresh are authoritative."""

    def __init__(self, category: str, exc: Exception) -> None:
        self.auth_status: int | None = None
        if isinstance(exc, ClientError):
            metadata = exc.response.get("ResponseMetadata", {})
            status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
            error = exc.response.get("Error", {})
            code = error.get("Code") if isinstance(error, dict) else None
            if status in (401, 403):
                self.auth_status = status
            elif (
                isinstance(metadata, dict)
                and "HTTPStatusCode" not in metadata
                and isinstance(code, str)
                and code in _AUTH_ERROR_CODES
            ):
                self.auth_status = 403
        self.auth_error = self.auth_status is not None
        super().__init__(
            f"Bedrock {category} discovery failed ({sanitize_exception(exc)}); "
            "check gateway AWS credentials, region, IAM permissions and connectivity"
        )


def _model_ids(response: object, summaries_key: str, id_key: str) -> list[str]:
    """Reject malformed SDK responses rather than publishing an empty or partial catalog."""
    if not isinstance(response, dict) or not isinstance(response.get(summaries_key), list):
        raise ValueError("Invalid Bedrock model summaries")
    model_ids: list[str] = []
    for summary in response[summaries_key]:
        if not isinstance(summary, dict) or not isinstance(summary.get(id_key), str) or not summary[id_key]:
            raise ValueError("Invalid Bedrock model identifier")
        model_ids.append(summary[id_key])
    return model_ids


def _discover(provider: ModelProvider, aws: AWSBackendSession) -> list[str]:
    config = provider.connection_config
    assert isinstance(config, BedrockRuntimeBackendConfig)
    discovery = config.model_discovery
    if not any(discovery.model_dump().values()):
        return []

    category = "catalog"
    models: list[str] = []
    try:
        client = aws.client("bedrock", config.region)
        if discovery.direct_models:
            category = "direct"
            models.extend(_model_ids(cast(Any, client).list_foundation_models(), "modelSummaries", "modelId"))
        profile_categories = [
            name
            for name, enabled in (("geographic", discovery.geographic_profiles), ("global", discovery.global_profiles))
            if enabled
        ]
        if profile_categories:
            category = "/".join(profile_categories)
            profiles: list[str] = []
            # Both categories share one paginated request, restricted to SYSTEM_DEFINED.
            for page in client.get_paginator("list_inference_profiles").paginate(typeEquals="SYSTEM_DEFINED"):
                profiles.extend(_model_ids(page, "inferenceProfileSummaries", "inferenceProfileId"))
            for name in profile_categories:
                models.extend(model_id for model_id in profiles if model_category(model_id) == name)
    except (BotoCoreError, ClientError, ValueError, KeyError, TypeError) as exc:
        # Enabling profiles without list permission blocks otherwise successful direct refresh.
        # Disable profile discovery or fix IAM permissions to allow the catalog to refresh.
        raise BedrockDiscoveryError(category, exc) from None
    return list(dict.fromkeys(models))


async def discover_served_models(provider: ModelProvider, aws: AWSBackendSession) -> list[str]:
    """Return combined IDs only after every enabled category/page has succeeded."""
    return await asyncio.to_thread(_discover, provider, aws)
