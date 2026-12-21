# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nemo_helix_plugin.models.backends import GenericHTTPBackendConfig, ModelProviderBackendType
from nemo_helix_plugin.models.types import CreateModelProviderRequest, ModelProvider, UpsertModelProviderRequest
from pydantic import ValidationError


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
@pytest.mark.parametrize("nested", [False, True])
def test_provider_connection_representation(request_type, nested):
    connection = {"host_url": "https://example.com/v1", "api_key_secret_name": "key"}
    payload = {"backend_config": connection} if nested else connection
    if request_type is CreateModelProviderRequest:
        payload = {"name": "provider", **payload}
    request = request_type.model_validate(payload)
    assert request.backend_type is ModelProviderBackendType.GENERIC_HTTP
    assert request.http_config.host_url == connection["host_url"]
    assert request.http_config.api_key_secret_name == "key"
    wire = request.model_dump()
    assert wire["host_url"] == (None if nested else connection["host_url"])
    assert (wire["backend_config"] is not None) is nested
    assert "http_config" not in wire
    assert request_type.model_validate(wire) == request


@pytest.mark.parametrize(
    "field,value",
    [
        ("host_url", "https://other.example"),
        ("api_key_secret_name", "key"),
        ("auth_header_format", "X-Key: <auth_secret>"),
    ],
)
def test_mixed_connection_rejected(field, value):
    with pytest.raises(ValidationError, match="cannot be combined"):
        CreateModelProviderRequest.model_validate(
            {"name": "provider", "backend_config": {"host_url": "https://example.com"}, field: value}
        )


def test_null_legacy_fields_are_not_mixed():
    request = CreateModelProviderRequest(
        name="provider",
        host_url=None,
        api_key_secret_name=None,
        auth_header_format=None,
        backend_config=GenericHTTPBackendConfig(host_url="https://example.com"),
    )
    assert request.http_config.host_url == "https://example.com"


def test_missing_connection_rejected_on_write():
    with pytest.raises(ValidationError, match="Provide backend_config"):
        CreateModelProviderRequest(name="provider")


def test_legacy_response_does_not_revalidate_historical_url():
    provider = ModelProvider.model_validate(
        {
            "name": "provider",
            "workspace": "default",
            "host_url": "historical-host",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    )
    assert provider.http_config.host_url == "historical-host"
    assert provider.backend_config is None


@pytest.mark.parametrize(
    "legacy,nested,expected",
    [("B", None, "B"), (None, "B", "B"), ("B", "B", "B"), ("B", "A", None), ("A", "B", None), ("B", "C", None)],
)
def test_update_connection_resolution(legacy, nested, expected):
    payload = {}
    if legacy is not None:
        payload["host_url"] = f"https://{legacy}.example"
    if nested is not None:
        payload["backend_config"] = {"host_url": f"https://{nested}.example"}
    request = UpsertModelProviderRequest.model_validate(payload)
    if expected is None:
        with pytest.raises(ValueError, match="Conflicting"):
            request.resolve_update_connection()
    else:
        resolved = request.resolve_update_connection()
        assert isinstance(resolved, GenericHTTPBackendConfig)
        assert resolved.host_url == f"https://{expected}.example"


@pytest.mark.parametrize(
    "field,value",
    [
        ("host_url", "https://other.example"),
        ("api_key_secret_name", "new-key"),
        ("auth_header_format", "X-Other: <auth_secret>"),
        ("api_key_secret_name", None),
        ("auth_header_format", None),
    ],
)
def test_update_compares_whole_connection_not_individual_fields(field, value):
    connection = {
        "host_url": "https://example.com",
        "api_key_secret_name": "key",
        "auth_header_format": "X-Key: <auth_secret>",
    }
    request = UpsertModelProviderRequest.model_validate({**connection, "backend_config": {**connection, field: value}})
    with pytest.raises(ValueError, match="Conflicting"):
        request.resolve_update_connection()


def test_update_defaults_omitted_optional_secret_to_none():
    request = UpsertModelProviderRequest(host_url="https://B.example")
    resolved = request.resolve_update_connection()
    assert isinstance(resolved, GenericHTTPBackendConfig)
    assert resolved.api_key_secret_name is None


def test_put_accepts_equal_mirrors_but_post_rejects_them():
    connection = {
        "host_url": "https://example.com",
        "api_key_secret_name": "key",
        "auth_header_format": "X-Key: <auth_secret>",
    }
    payload = {**connection, "backend_config": connection}
    request = UpsertModelProviderRequest.model_validate(payload)
    assert request.resolve_update_connection().model_dump() == connection
    with pytest.raises(ValidationError, match="cannot be combined"):
        CreateModelProviderRequest.model_validate({"name": "provider", **payload})


def test_nested_config_rejects_unknown_fields():
    with pytest.raises(ValidationError, match="Extra inputs"):
        CreateModelProviderRequest.model_validate(
            {"name": "provider", "backend_config": {"host_url": "https://example.com", "api_token": "wrong-field"}}
        )
