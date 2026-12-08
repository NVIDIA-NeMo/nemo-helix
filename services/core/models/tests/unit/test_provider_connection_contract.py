# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from jsonschema import Draft202012Validator
from nhx.common.api.utils import _anyof_null_visitor, _walk_spec
from nhx.core.models.schemas import CreateModelProviderRequest, UpsertModelProviderRequest


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
@pytest.mark.parametrize(
    "connection,valid",
    [
        ({"host_url": "https://example.com"}, True),
        ({"host_url": None, "backend_config": {"host_url": "https://example.com", "api_key_secret_name": None}}, True),
        ({}, False),
        ({"host_url": None, "backend_config": None}, False),
        ({"backend_config": {"host_url": ""}}, False),
        ({"api_key_secret_name": "key", "backend_config": {"host_url": "https://example.com"}}, False),
    ],
)
def test_published_connection_schema_accepts_null_mirrors_and_requires_endpoint(request_type, connection, valid):
    schema = request_type.model_json_schema()
    # Exercise the same nullable-union normalization used for the public OpenAPI contract.
    _walk_spec(schema, _anyof_null_visitor)
    validator = Draft202012Validator(schema)
    assert validator.is_valid({"name": "provider", **connection}) is valid


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
def test_published_schema_allows_equal_mirrors_only_for_put(request_type):
    schema = request_type.model_json_schema()
    _walk_spec(schema, _anyof_null_visitor)
    assert Draft202012Validator(schema).is_valid(
        {
            "name": "provider",
            "host_url": "https://example.com",
            "backend_config": {"host_url": "https://example.com"},
        }
    ) is (request_type is UpsertModelProviderRequest)


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
@pytest.mark.parametrize(
    "connection,valid",
    [
        ({"backend_type": "aws_bedrock_runtime"}, True),
        ({"backend_type": "aws_bedrock_runtime", "backend_config": None, "host_url": None}, True),
        (
            {"backend_type": "aws_bedrock_runtime", "backend_config": {"model_discovery": {"global_profiles": True}}},
            True,
        ),
        ({"backend_type": "aws_bedrock_runtime", "backend_config": {"host_url": "https://example.com"}}, False),
        ({"backend_type": "aws_bedrock_runtime", "host_url": "https://example.com"}, False),
        ({"backend_type": "aws_bedrock_runtime", "calls_back_as_caller": True}, False),
        ({"backend_type": "generic_http", "backend_config": {"region": "us-east-1"}}, False),
        ({"backend_type": "aws_bedrock_runtime", "backend_config": {"endpoint_url": None, "region": None}}, True),
    ],
)
def test_published_connection_schema_discriminates_aws_without_host_url(request_type, connection, valid):
    schema = request_type.model_json_schema()
    _walk_spec(schema, _anyof_null_visitor)
    assert Draft202012Validator(schema).is_valid({"name": "provider", **connection}) is valid


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
@pytest.mark.parametrize(
    "connection,valid",
    [
        ({"backend_type": "aws_bedrock_mantle"}, True),
        ({"backend_type": "aws_bedrock_mantle", "backend_config": None, "host_url": None}, True),
        ({"backend_type": "aws_bedrock_mantle", "backend_config": {}}, True),
        ({"backend_type": "aws_bedrock_runtime", "backend_config": {}}, True),
        (
            {
                "backend_type": "aws_bedrock_mantle",
                "backend_config": {"region": "us-east-1", "endpoint_url": "https://private.example"},
            },
            True,
        ),
        (
            {"backend_type": "aws_bedrock_mantle", "backend_config": {"model_discovery": {"global_profiles": True}}},
            False,
        ),
        ({"backend_type": "aws_bedrock_mantle", "backend_config": {"host_url": "https://example.com"}}, False),
        ({"backend_type": "aws_bedrock_mantle", "host_url": "https://example.com"}, False),
        ({"backend_type": "aws_bedrock_mantle", "calls_back_as_caller": True}, False),
        ({"backend_config": {}}, False),
        ({"backend_config": {"region": "us-east-1"}}, False),
    ],
)
def test_published_mantle_schema_uses_sibling_discriminator_not_overlapping_config_shape(
    request_type, connection, valid
):
    schema = request_type.model_json_schema()
    _walk_spec(schema, _anyof_null_visitor)
    assert Draft202012Validator(schema).is_valid({"name": "provider", **connection}) is valid


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
@pytest.mark.parametrize(
    "rules,valid",
    [
        (None, True),
        ({}, True),
        ({"default_prefix": "/v1"}, True),
        ({"model_prefix_overrides": [{"model_pattern": "family-*", "prefix": "/custom"}]}, True),
        ({"model_prefix_overrides": [{"model_pattern": 12, "prefix": "/custom"}]}, False),
        ({"model_prefix_overrides": "*"}, False),
        ({"unknown": "field"}, False),
    ],
)
def test_request_path_rules_published_schema(request_type, rules, valid):
    schema = request_type.model_json_schema()
    _walk_spec(schema, _anyof_null_visitor)
    assert (
        Draft202012Validator(schema).is_valid(
            {"name": "provider", "host_url": "https://example.com", "request_path_rewrite_rules": rules}
        )
        is valid
    )


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
@pytest.mark.parametrize("backend_type", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
@pytest.mark.parametrize("calls_back_as_caller", [False, True])
def test_composed_write_schema_keeps_backend_caller_delegation_constraints(
    request_type, backend_type, calls_back_as_caller
):
    payload = {"name": "provider", "backend_type": backend_type, "calls_back_as_caller": calls_back_as_caller}
    if backend_type == "generic_http":
        payload["host_url"] = "https://example.com"
    schema = request_type.model_json_schema()
    _walk_spec(schema, _anyof_null_visitor)
    assert Draft202012Validator(schema).is_valid(payload) is (
        backend_type == "generic_http" or not calls_back_as_caller
    )


@pytest.mark.parametrize(
    "payload,valid",
    [
        ({}, True),
        ({"description": None, "enabled_models": None, "request_path_rewrite_rules": None}, True),
        ({"backend_config": {"api_key_secret_name": None, "auth_header_format": None}}, True),
        ({"backend_config": {"region": None, "endpoint_url": None}}, True),
        ({"project": "replacement-project"}, True),
        ({"project": None}, False),
        ({"backend_config": {}}, True),
        ({"backend_config": None}, False),
        ({"host_url": None}, False),
        ({"backend_config": {"host_url": None}}, False),
        ({"backend_config": {"model_discovery": None}}, False),
        ({"backend_config": {"model_discovery": {"direct_models": None}}}, False),
        ({"backend_type": None}, False),
        ({"status": None}, False),
        ({"calls_back_as_caller": None}, False),
        ({"unknown": "value"}, False),
    ],
)
def test_provider_patch_published_schema_distinguishes_null_from_omission(payload, valid):
    from nemo_helix_plugin.models.types import PatchModelProviderRequest as ClientPatch
    from nhx.core.models.schemas import PatchModelProviderRequest

    assert ClientPatch is PatchModelProviderRequest
    schema = PatchModelProviderRequest.model_json_schema()
    _walk_spec(schema, _anyof_null_visitor)
    assert Draft202012Validator(schema).is_valid(payload) is valid
