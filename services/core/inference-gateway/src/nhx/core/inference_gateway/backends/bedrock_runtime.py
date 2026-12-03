# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bedrock Runtime inference and category-aware catalog discovery (no API translation)."""

import asyncio
from typing import Any, cast

from botocore.exceptions import BotoCoreError, ClientError
from nemo_helix_plugin.inference_gateway.types import BedrockDiscoverySnapshot
from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig
from nemo_helix_plugin.models.types import ModelProvider
from nhx.core.inference_gateway.backends.aws import AWSBackendSession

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
    """All enabled categories failed; retain only the supplied, policy-filtered snapshot."""

    def __init__(self, snapshot: BedrockDiscoverySnapshot) -> None:
        self.snapshot = snapshot
        super().__init__("; ".join(snapshot.diagnostics))


def _error_diagnostic(category: str, exc: Exception) -> tuple[str, bool]:
    # Avoid SDK exception strings, which may echo request data, tokens, or custom URLs.
    code = (
        exc.response.get("Error", {}).get("Code", "ClientError") if isinstance(exc, ClientError) else type(exc).__name__
    )
    return (
        f"Bedrock {category} discovery failed ({code}); check gateway AWS credentials, region, IAM permissions and connectivity",
        code in _AUTH_ERROR_CODES,
    )


def _discover(provider: ModelProvider, aws: AWSBackendSession) -> BedrockDiscoverySnapshot:
    config = provider.connection_config
    assert isinstance(config, BedrockRuntimeBackendConfig)
    categories = config.model_discovery.model_dump(by_alias=True)
    enabled = [category for category, selected in categories.items() if selected]
    found: dict[str, list[str]] = {}
    diagnostics: list[str] = []
    auth_error = False
    client: Any = None
    try:
        if enabled:
            client = aws.client("bedrock", config.region)
    except (BotoCoreError, ClientError, ValueError) as exc:
        diagnostic, auth_error = _error_diagnostic("catalog", exc)
        diagnostics.append(diagnostic)
    if client is not None:
        if categories["direct"]:
            try:
                response = cast(Any, client).list_foundation_models()
                found["direct"] = [model["modelId"] for model in response["modelSummaries"]]
            except (BotoCoreError, ClientError, KeyError, TypeError) as exc:
                diagnostic, denied = _error_diagnostic("direct", exc)
                diagnostics.append(diagnostic)
                auth_error |= denied
        profile_categories = [category for category in ("geographic", "global") if categories[category]]
        if profile_categories:
            try:
                profiles: list[str] = []
                # Both categories share one paginated request, restricted to SYSTEM_DEFINED.
                for page in client.get_paginator("list_inference_profiles").paginate(typeEquals="SYSTEM_DEFINED"):
                    profiles.extend(profile["inferenceProfileId"] for profile in page["inferenceProfileSummaries"])
                for category in profile_categories:
                    found[category] = [model_id for model_id in profiles if model_category(model_id) == category]
            except (BotoCoreError, ClientError, KeyError, TypeError) as exc:
                diagnostic, denied = _error_diagnostic("/".join(profile_categories), exc)
                diagnostics.append(diagnostic)
                auth_error |= denied
    models: list[str] = []
    retained: dict[str, str] = {}
    for category in enabled:
        if category in found:
            models.extend(found[category])
        else:
            for mapping in provider.served_models or []:
                if model_category(mapping.served_model_name) == category:
                    models.append(mapping.served_model_name)
                    retained[mapping.served_model_name] = mapping.model_entity_id
    snapshot = BedrockDiscoverySnapshot(
        model_ids=list(dict.fromkeys(models)),
        retained_models=retained,
        diagnostics=diagnostics,
        failed=bool(enabled) and not found,
        auth_error=auth_error,
    )
    if snapshot.failed:
        raise BedrockDiscoveryError(snapshot)
    return snapshot


async def discover_served_models(provider: ModelProvider, aws: AWSBackendSession) -> BedrockDiscoverySnapshot:
    """Successful categories replace; failed categories retain persisted served_models only."""
    return await asyncio.to_thread(_discover, provider, aws)
