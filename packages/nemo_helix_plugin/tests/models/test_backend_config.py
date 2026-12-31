# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from httpx import URL
from nemo_helix_plugin.models.backends import (
    GenericHTTPBackendConfig,
    ModelProviderBackendType,
    is_aws_backend_type,
)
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


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
@pytest.mark.parametrize("config", [None, {}, {"model_discovery": {"geographic_profiles": True}}])
def test_bedrock_config_does_not_require_host_or_resolve_sdk_settings(request_type, config):
    from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig

    payload = {"backend_type": "aws_bedrock_runtime", "backend_config": config}
    if request_type is CreateModelProviderRequest:
        payload["name"] = "bedrock"
    request = request_type.model_validate(payload)
    effective = request.connection_config
    assert isinstance(effective, BedrockRuntimeBackendConfig)
    assert effective.region is None and effective.endpoint_url is None
    assert effective.model_discovery.direct_models is True
    assert effective.model_discovery.global_profiles is False
    assert effective.model_dump()["model_discovery"]["global_profiles"] is False
    assert request.host_url is None
    assert request_type.model_validate(request.model_dump()) == request


@pytest.mark.parametrize(
    "payload",
    [
        {"backend_config": {"region": "us-east-1"}},
        {"backend_type": "aws_bedrock_runtime", "backend_config": {"host_url": "https://example.com"}},
        {"backend_type": "aws_bedrock_runtime", "host_url": "https://example.com"},
        {"backend_type": "aws_bedrock_runtime", "api_key_secret_name": "secret"},
        {"backend_type": "aws_bedrock_runtime", "auth_header_format": "X-Key: <auth_secret>"},
        {"backend_type": "aws_bedrock_runtime", "calls_back_as_caller": True},
        {"backend_type": "aws_bedrock_runtime", "backend_config": {"endpoint_url": "http://example.com"}},
        {
            "backend_type": "aws_bedrock_runtime",
            "backend_config": {
                "endpoint_url": str(
                    URL("https://example.com", username="synthetic-user", password="synthetic-password")
                )
            },
        },
        {"backend_type": "aws_bedrock_runtime", "backend_config": {"endpoint_url": "https:example.com"}},
        {"backend_type": "aws_bedrock_runtime", "backend_config": {"endpoint_url": "https:/example.com"}},
        {"backend_type": "aws_bedrock_runtime", "backend_config": {"endpoint_url": "https://example.com?q=value"}},
        {"backend_type": "aws_bedrock_runtime", "backend_config": {"endpoint_url": "https://example.com/#fragment"}},
        {"backend_type": "aws_bedrock_runtime", "backend_config": {"discovery_endpoint_url": "https://example.com"}},
        {"backend_type": "aws_bedrock_runtime", "backend_config": {"model_discovery": {"application": True}}},
    ],
)
def test_backend_type_is_authoritative_and_aws_rejects_http_credentials(payload):
    with pytest.raises(ValidationError):
        CreateModelProviderRequest.model_validate({"name": "bedrock", **payload})


def test_bedrock_custom_https_endpoint_and_read_without_http_mirrors():
    request = CreateModelProviderRequest.model_validate(
        {
            "name": "bedrock",
            "backend_type": "aws_bedrock_runtime",
            "backend_config": {"endpoint_url": "https://private.example:8443/deployment", "region": "us-east-1"},
        }
    )
    assert request.configured_endpoint_url == "https://private.example:8443/deployment"
    with pytest.raises(ValueError, match="only available for generic_http"):
        _ = request.http_config


@pytest.mark.parametrize("field", ["direct_models", "geographic_profiles", "global_profiles"])
@pytest.mark.parametrize("value", ["false", "true", "0", "1", 0, 1, 0.0, 1.0, None, [], {}])
def test_bedrock_discovery_requires_json_booleans(field, value):
    import json

    from nemo_helix_plugin.models.backends import BedrockRuntimeModelDiscovery

    with pytest.raises(ValidationError):
        BedrockRuntimeModelDiscovery.model_validate_json(json.dumps({field: value}))


@pytest.mark.parametrize("field", ["direct", "geographic", "global", "global_"])
def test_bedrock_discovery_rejects_unshipped_names(field):
    from nemo_helix_plugin.models.backends import BedrockRuntimeModelDiscovery

    with pytest.raises(ValidationError, match="Extra inputs"):
        BedrockRuntimeModelDiscovery.model_validate({field: True})


@pytest.mark.parametrize("field", ["direct_models", "geographic_profiles", "global_profiles"])
@pytest.mark.parametrize("value", [False, True])
def test_bedrock_discovery_boolean_round_trip_and_defaults(field, value):
    from nemo_helix_plugin.models.backends import BedrockRuntimeModelDiscovery

    expected = {"direct_models": True, "geographic_profiles": False, "global_profiles": False, field: value}
    discovery = BedrockRuntimeModelDiscovery.model_validate({field: value})
    assert discovery.model_dump() == expected
    assert BedrockRuntimeModelDiscovery.model_validate_json(discovery.model_dump_json()) == discovery


@pytest.mark.parametrize(
    ("backend_type", "expected"),
    [
        (ModelProviderBackendType.AWS_BEDROCK_RUNTIME, True),
        ("aws_bedrock_runtime", True),
        (ModelProviderBackendType.AWS_BEDROCK_MANTLE, True),
        ("aws_bedrock_mantle", True),
        (ModelProviderBackendType.GENERIC_HTTP, False),
        ("generic_http", False),
        ("unknown", False),
        (None, False),
    ],
)
def test_is_aws_backend_type_accepts_enum_members_and_wire_values(backend_type, expected):
    assert is_aws_backend_type(backend_type) is expected


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
@pytest.mark.parametrize(
    "config", [None, {}, {"region": "us-east-1", "endpoint_url": "https://private.example:8443/openai/v1"}]
)
def test_mantle_config_round_trip_without_runtime_discovery_or_http_mirrors(request_type, config):
    from nemo_helix_plugin.models.backends import BedrockMantleBackendConfig

    payload = {"backend_type": "aws_bedrock_mantle", "backend_config": config}
    if request_type is CreateModelProviderRequest:
        payload["name"] = "mantle"
    request = request_type.model_validate(payload)
    assert isinstance(request.connection_config, BedrockMantleBackendConfig)
    assert set(request.connection_config.model_dump()) == {"region", "endpoint_url"}
    assert request.host_url is request.api_key_secret_name is request.auth_header_format is None
    assert request_type.model_validate_json(request.model_dump_json()) == request
    assert request.connection_config.region == (config or {}).get("region")


@pytest.mark.parametrize("request_type", [CreateModelProviderRequest, UpsertModelProviderRequest])
@pytest.mark.parametrize(
    "connection",
    [
        {"backend_config": {"model_discovery": {"direct_models": True}}},
        {"backend_config": {"host_url": "https://example.com"}},
        {"backend_config": {"api_key_secret_name": "key"}},
        {"backend_config": {"discovery_endpoint_url": "https://example.com"}},
        {"backend_config": {"endpoint_url": "http://example.com"}},
        {
            "backend_config": {
                "endpoint_url": str(
                    URL("https://example.com", username="synthetic-user", password="synthetic-password")
                )
            }
        },
        {"backend_config": {"endpoint_url": "https://example.com?q=1"}},
        {"backend_config": {"endpoint_url": "https://example.com/#fragment"}},
        {"host_url": "https://example.com"},
        {"api_key_secret_name": "key"},
        {"auth_header_format": "X-Key: <auth_secret>"},
        {"calls_back_as_caller": True},
    ],
)
def test_mantle_rejects_wrong_config_and_credentials(request_type, connection):
    with pytest.raises(ValidationError):
        request_type.model_validate({"name": "mantle", "backend_type": "aws_bedrock_mantle", **connection})


def test_backend_discriminator_rejects_wrong_config_instance():
    from nemo_helix_plugin.models.backends import BedrockMantleBackendConfig, BedrockRuntimeBackendConfig

    with pytest.raises(ValidationError):
        CreateModelProviderRequest(
            name="mantle", backend_type="aws_bedrock_mantle", backend_config=BedrockRuntimeBackendConfig()
        )
    with pytest.raises(ValidationError):
        CreateModelProviderRequest(
            name="runtime", backend_type="aws_bedrock_runtime", backend_config=BedrockMantleBackendConfig()
        )
