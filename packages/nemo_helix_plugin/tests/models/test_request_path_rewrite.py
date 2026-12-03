# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_helix_plugin.models.request_path_rewrite import RequestPathRewriteRules
from nemo_helix_plugin.models.types import CreateModelProviderRequest, UpsertModelProviderRequest
from pydantic import ValidationError


@pytest.mark.parametrize("prefix", ["", "/", "/v1", "/openai/v1/", "/deployment/a-b_1", "/v%31"])
def test_valid_prefix(prefix):
    assert RequestPathRewriteRules(default_prefix=prefix).default_prefix == prefix


@pytest.mark.parametrize(
    "prefix",
    [
        "v1",
        "//host/path",
        "https://host/v1",
        "/a?query",
        "/a#fragment",
        "/a\\b",
        "/a//b",
        "/a/../b",
        "/a/./b",
        "/a/%2e%2e/b",
        "/a/%2F/b",
        "/a/%5c/b",
        "/a/%252e/b",
        "/a/%",
        "/a/%GG",
        "/a/%00",
        "/a/%20",
        "/a/%0A",
        "/a\n",
        1,
        True,
        None,
    ],
)
def test_unsafe_prefix_rejected_in_default_and_override(prefix):
    for payload in ({"default_prefix": prefix}, {"model_prefix_overrides": [{"model_pattern": "*", "prefix": prefix}]}):
        with pytest.raises(ValidationError):
            RequestPathRewriteRules.model_validate(payload)


@pytest.mark.parametrize("value", [1, True, None, [], {}, ""])
def test_model_pattern_requires_nonempty_string(value):
    with pytest.raises(ValidationError):
        RequestPathRewriteRules.model_validate({"model_prefix_overrides": [{"model_pattern": value, "prefix": ""}]})


@pytest.mark.parametrize("value", [None, "*", {}, True, [{"model_pattern": "*", "prefix": "", "unknown": 1}]])
def test_override_list_is_typed(value):
    with pytest.raises(ValidationError):
        RequestPathRewriteRules.model_validate({"model_prefix_overrides": value})


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
@pytest.mark.parametrize(
    "rules",
    [
        None,
        {},
        {"default_prefix": "/v1", "model_prefix_overrides": [{"model_pattern": "family-*", "prefix": "/custom"}]},
    ],
)
def test_provider_wire_roundtrip(request_type, rules):
    payload = {"host_url": "https://example.com", "request_path_rewrite_rules": rules}
    if request_type is CreateModelProviderRequest:
        payload["name"] = "provider"
    request = request_type.model_validate(payload)
    assert request_type.model_validate(request.model_dump()) == request
    assert (request.request_path_rewrite_rules is None) is (rules is None)


def test_unknown_rule_field_rejected_not_silently_ignored():
    with pytest.raises(ValidationError):
        RequestPathRewriteRules.model_validate({"default_path_prefix": "/wrong-spelling"})
