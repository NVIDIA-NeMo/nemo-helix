# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Inference-only prefix selection and encoded, boundary-only URL composition."""

from fnmatch import fnmatchcase
from urllib.parse import urlsplit, urlunsplit

from nemo_helix_plugin.models.backends import ModelProviderBackendType
from nemo_helix_plugin.models.request_path_rewrite import ModelPrefixOverride, RequestPathRewriteRules
from yarl import URL

# Independently curated from AWS documentation, not copied from an SDK routing table.
# Runtime OpenAI /openai/v1; native operations need no prefix:
# https://docs.aws.amazon.com/bedrock/latest/userguide/inference-responses-api.html
# Anthropic Messages on both endpoints:
# https://docs.aws.amazon.com/bedrock/latest/userguide/inference-messages-api.html
# Mantle family exceptions (GPT-OSS must precede the general OpenAI rule):
# https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-oss-120b.html
# https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-55.html
# https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-google-gemma-4-31b.html
# https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-xai-grok-4-3.html
# System profile prefixes: cross-region-inference.html (no ARN parsing or ID synthesis).
_PROFILE_PREFIXES = ("", "global.", "us.", "eu.", "apac.", "au.", "jp.", "ca.", "in.", "us-gov.")
_RUNTIME_RULES = RequestPathRewriteRules(
    default_prefix="",
    model_prefix_overrides=[
        ModelPrefixOverride(model_pattern=f"{profile}{family}*", prefix=prefix)
        for family, prefix in (("openai.", "/openai/v1"), ("anthropic.", "/anthropic/v1"))
        for profile in _PROFILE_PREFIXES
    ],
)
_MANTLE_RULES = RequestPathRewriteRules(
    default_prefix="/v1",
    model_prefix_overrides=[
        ModelPrefixOverride(model_pattern=pattern, prefix=prefix)
        for pattern, prefix in (
            ("openai.gpt-oss*", "/v1"),
            ("openai.*", "/openai/v1"),
            ("google.gemma-4*", "/openai/v1"),
            ("xai.grok-4*", "/openai/v1"),
            ("anthropic.*", "/anthropic/v1"),
        )
    ],
)


def effective_rules(
    backend_type: ModelProviderBackendType, configured: RequestPathRewriteRules | None
) -> RequestPathRewriteRules | None:
    if configured is not None:
        return configured
    return {
        ModelProviderBackendType.AWS_BEDROCK_RUNTIME: _RUNTIME_RULES,
        ModelProviderBackendType.AWS_BEDROCK_MANTLE: _MANTLE_RULES,
    }.get(backend_type)


def select_prefix(rules: RequestPathRewriteRules, model: object) -> str:
    if isinstance(model, str):
        for override in rules.model_prefix_overrides:
            if fnmatchcase(model, override.model_pattern):
                return override.prefix
    return rules.default_prefix


def _segments(path: str) -> list[str]:
    return path.strip("/").split("/") if path.strip("/") else []


def _merge(left: list[str], right: list[str]) -> list[str]:
    for overlap in range(min(len(left), len(right)), 0, -1):
        if left[-overlap:] == right[:overlap]:
            return left + right[overlap:]
    return left + right


def rewrite_url(endpoint: str, prefix: str, incoming_path: str) -> str:
    """Prepare the configured endpoint, then merge encoded paths without decoding.

    Only maximal suffix/prefix segment overlap is removed, never interior segments.
    Thus /proxy/v1 + /openai/v1 + v1/chat becomes /proxy/v1/openai/v1/chat,
    while /proxy/openai + /openai/v1 + v1/chat becomes /proxy/openai/v1/chat.
    Boundary slashes normalize; an incoming trailing slash is retained.
    """
    # Match the HTTP library's normal endpoint preparation (IDNA, spaces, escapes),
    # before attaching the incoming wire path, which must remain byte-for-byte intact.
    url = urlsplit(str(URL(endpoint)))
    operation = _merge(_segments(prefix), _segments(incoming_path))
    path = "/" + "/".join(_merge(_segments(url.path), operation))
    if incoming_path.endswith("/") and not path.endswith("/"):
        path += "/"
    return urlunsplit((url.scheme, url.netloc, path, url.query, url.fragment))
