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
