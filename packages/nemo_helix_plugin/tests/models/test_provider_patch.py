# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""PATCH wire semantics; no server or clock dependency."""

import json

import httpx
import pytest
from nemo_helix_plugin.models.backends import (
    BedrockRuntimeBackendConfig,
    GenericHTTPBackendConfig,
    ModelProviderBackendType,
)
from nemo_helix_plugin.models.client import AsyncModelsClient, ModelsClient
from nemo_helix_plugin.models.types import PatchModelProviderRequest
from pydantic import ValidationError


@pytest.mark.parametrize(
    "field",
    ["backend_type", "backend_config", "host_url", "calls_back_as_caller", "project"],
)
def test_patch_rejects_null_nonnullable_fields(field):
    with pytest.raises(ValidationError, match="cannot be null"):
        PatchModelProviderRequest.model_validate({field: None})


@pytest.mark.parametrize(
    "payload, fields",
    [
        ({"project": None, "host_url": None, "description": None}, "host_url, project"),
        ({"backend_config": {"model_discovery": None, "host_url": None}}, "host_url, model_discovery"),
        (
            {"backend_config": {"model_discovery": {"global_profiles": None, "direct_models": None}}},
            "direct_models, global_profiles",
        ),
    ],
)
def test_patch_names_every_null_field(payload, fields):
    with pytest.raises(ValidationError, match=f"Fields cannot be null: {fields}"):
        PatchModelProviderRequest.model_validate(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"backend_config": {"host_url": None}},
        {"backend_config": {"model_discovery": None}},
        {"backend_config": {"model_discovery": {"direct_models": None}}},
        {"backend_config": {"model_discovery": {"direct_models": "false"}}},
        {"backend_config": {"unknown": "value"}},
        {"unknown": 1},
        {"status": "READY"},
        {"status_message": "message"},
        {"host_url": "https://same.example", "backend_config": {"host_url": "https://same.example"}},
        {"api_key_secret_name": None, "backend_config": {"api_key_secret_name": None}},
    ],
)
def test_patch_rejects_invalid_or_duplicate_input(payload):
    with pytest.raises(ValidationError):
        PatchModelProviderRequest.model_validate(payload)


def test_patch_merges_nonoverlapping_legacy_and_nested_fields():
    request = PatchModelProviderRequest.model_validate(
        {"host_url": "https://new.example", "backend_config": {"api_key_secret_name": None}}
    )
    merged = request.resolve_connection(
        ModelProviderBackendType.GENERIC_HTTP,
        GenericHTTPBackendConfig(
            host_url="https://old.example", api_key_secret_name="key", auth_header_format="X-Key: <auth_secret>"
        ),
    )
    assert merged == GenericHTTPBackendConfig(host_url="https://new.example", auth_header_format="X-Key: <auth_secret>")


def test_patch_runtime_flags_merge_without_resetting_omissions():
    previous = BedrockRuntimeBackendConfig.model_validate(
        {"region": "us-east-1", "model_discovery": {"direct_models": False, "geographic_profiles": True}}
    )
    request = PatchModelProviderRequest.model_validate(
        {"backend_config": {"model_discovery": {"global_profiles": True}}}
    )
    merged = request.resolve_connection(ModelProviderBackendType.AWS_BEDROCK_RUNTIME, previous)
    assert isinstance(merged, BedrockRuntimeBackendConfig)
    assert merged.region == "us-east-1"
    assert merged.model_discovery.model_dump() == {
        "direct_models": False,
        "geographic_profiles": True,
        "global_profiles": True,
    }


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_patch_provider_client_preserves_omission_and_explicit_null(asynchronous):
    expected = {"backend_config": {"api_key_secret_name": None}, "request_path_rewrite_rules": None}

    def handle(request):
        assert request.method == "PATCH"
        assert request.url.path == "/apis/models/v2/workspaces/team/providers/by-id/provider-id"
        assert request.url.params["expected_db_version"] == "7"
        assert json.loads(request.content) == expected
        return httpx.Response(
            200,
            json={
                "name": "provider",
                "workspace": "team",
                "host_url": "https://example.com",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            },
        )

    body = PatchModelProviderRequest.model_validate(expected)
    if asynchronous:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = AsyncModelsClient(base_url="http://test", http_client=http)
            result = (
                await client.patch_provider(
                    workspace="team", provider_id="provider-id", body=body, query_params={"expected_db_version": 7}
                )
            ).data()
    else:
        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            client = ModelsClient(base_url="http://test", http_client=http)
            result = client.patch_provider(
                workspace="team", provider_id="provider-id", body=body, query_params={"expected_db_version": 7}
            ).data()
    assert result.name == "provider"
