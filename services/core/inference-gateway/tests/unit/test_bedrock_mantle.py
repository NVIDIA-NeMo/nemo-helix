# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Synthetic Mantle transport tests: no AWS calls or ambient credentials."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import aiohttp
import boto3
import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.exceptions import CredentialRetrievalError, NoRegionError
from multidict import CIMultiDict
from nemo_helix_plugin.models.backends import BedrockMantleBackendConfig, ModelProviderBackendType
from nemo_helix_plugin.models.request_path_rewrite import RequestPathRewriteRules
from nemo_helix_plugin.models.types import ModelProvider
from nhx.common.auth.headers import TRUSTED_IDENTITY_HEADERS
from nhx.common.observability import INTERNAL_REQUEST_HEADER
from nhx.core.inference_gateway.api.middleware_registry import InferenceMiddlewareCacheAccessorImpl
from nhx.core.inference_gateway.api.virtual_model_cache import VirtualModelCache
from nhx.core.inference_gateway.backends import provider as backend
from nhx.core.inference_gateway.backends.aws import AWSBackendSession, MantleDefaultEndpointUnavailable

pytestmark = pytest.mark.usefixtures("aws_signing_clock")


@pytest.fixture
def aws(monkeypatch):
    session = boto3.Session(
        aws_access_key_id="SYNTHETICKEY",
        aws_secret_access_key="synthetic-secret",
        aws_session_token="synthetic-token",
        region_name="us-west-2",
    )
    monkeypatch.setattr("nhx.core.inference_gateway.backends.aws.Session", lambda: session)
    aws = AWSBackendSession()
    monkeypatch.setattr(backend, "aws_session", aws)
    monkeypatch.setattr("nhx.core.inference_gateway.api.v2.providers.aws_session", aws)
    yield aws
    aws._close()


@pytest.fixture
def upstream_counter(monkeypatch):
    counter = Mock()
    monkeypatch.setattr("nhx.core.inference_gateway.api.metrics.upstream_requests_counter", counter)
    return counter


def assert_discovery_metric(counter, upstream_status, gateway_status):
    counter.add.assert_called_once_with(
        1,
        attributes={
            "workspace": "default",
            "model": "unknown",
            "model_provider": "ollama",
            "upstream_status": str(upstream_status) if upstream_status is not None else "unknown",
            "gateway_status": str(gateway_status),
        },
    )


def provider(**config):
    return ModelProvider(
        name="mantle",
        workspace="default",
        backend_type=ModelProviderBackendType.AWS_BEDROCK_MANTLE,
        backend_config=BedrockMantleBackendConfig(**config),
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


def proxy_route(model_cache, route, suffix="v1/chat/completions", **config):
    info = model_cache.get_from_provider("default", "ollama")
    original = info.model_provider
    info.model_provider = provider(**config)
    info.model_provider.served_models = original.served_models
    model_cache.rebuild_model_entity_map()
    if route == "provider":
        return f"/v2/workspaces/default/provider/ollama/-/{suffix}"
    workspace, name = original.served_models[0].model_entity_id.split("/", 1)
    if route == "openai":
        return f"/v2/workspaces/{workspace}/openai/-/{suffix}"
    return f"/v2/workspaces/{workspace}/model/{name}/-/{suffix}"


@pytest.mark.parametrize("region", ["us-east-1", "us-gov-west-1"])
async def test_default_endpoint_uses_sdk_partition_and_ignores_ambient_overrides(aws, monkeypatch, region):
    assert aws._session is None
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://ambient.example")
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_MANTLE", "http://service.example")
    aws._get_session()._session.set_config_variable("endpoint_url", "http://profile.example")
    assert await aws.mantle_endpoint(region) == (f"https://bedrock-mantle.{region}.api.aws", region)
    assert await aws.mantle_endpoint(None) == ("https://bedrock-mantle.us-west-2.api.aws", "us-west-2")
    assert aws._clients == {}  # No invented SDK service/operation.
    await aws.close()
    assert aws._session is None


@pytest.mark.parametrize("region", ["cn-north-1", "us-iso-east-1"])
async def test_other_partition_requires_explicit_endpoint(aws, region):
    with pytest.raises(MantleDefaultEndpointUnavailable) as exc_info:
        await aws.mantle_endpoint(region)
    assert exc_info.value.region == region
    assert exc_info.value.partition == {"cn-north-1": "aws-cn", "us-iso-east-1": "aws-iso"}[region]
    assert await aws.mantle_endpoint(region, "https://private.example/prefix") == (
        "https://private.example/prefix",
        region,
    )


async def test_missing_region_still_fails_with_custom_endpoint(aws, monkeypatch):
    monkeypatch.setattr(aws, "_get_session", lambda: Mock(region_name=None))
    with pytest.raises(NoRegionError):
        await aws.mantle_endpoint(None, "https://private.example")


@pytest.mark.parametrize("route", ["provider", "model", "openai"])
@pytest.mark.parametrize("prefix", ["v1", "openai/v1", "anthropic/v1"])
def test_routes_sign_explicit_caller_path_final_body_and_custom_region(
    client, model_cache, mock_proxy_client, aws, route, prefix
):
    url = proxy_route(
        model_cache,
        route,
        f"{prefix}/chat/completions",
        endpoint_url="https://private.example:8443/deployment",
        region="cn-north-1",  # Explicit override bypasses the default-partition restriction.
    )
    p = model_cache.get_from_provider("default", "ollama").model_provider
    # Explicit paths with an unknown model opt out of the new curated prefixes.
    p.request_path_rewrite_rules = RequestPathRewriteRules()
    p.required_extra_body = {"temperature": 0.25}
    p.required_extra_headers = {"X-Final": "required", "X-Amz-Security-Token": "stale"}
    model = "unregistered-model" if route == "provider" else p.served_models[0].model_entity_id
    result = client.post(
        url + "?q=a&q=b", json={"model": model, "temperature": 1}, headers={"Authorization": "Bearer caller"}
    )
    assert result.status_code == 200, result.text
    sent = mock_proxy_client.request.call_args.kwargs
    assert str(sent["url"]) == f"https://private.example:8443/deployment/{prefix}/chat/completions?q=a&q=b"
    assert sent["allow_redirects"] is False and sent["params"] == {}
    assert "ssl" not in sent  # Normal TLS verification remains enabled.
    assert json.loads(sent["data"]) == {
        "model": model if route == "provider" else p.served_models[0].served_model_name,
        "temperature": 0.25,
    }
    assert sent["headers"]["X-Final"] == "required"
    assert sent["headers"]["X-Amz-Security-Token"] == "synthetic-token"
    assert sent["headers"]["X-Amz-Date"] == "20260101T000000Z"
    assert "/cn-north-1/bedrock-mantle/aws4_request" in sent["headers"]["Authorization"]
    assert "caller" not in str(sent)
    expected = AWSRequest(method="POST", url=str(sent["url"]), data=sent["data"], headers=dict(sent["headers"]))
    SigV4Auth(
        Credentials("SYNTHETICKEY", "synthetic-secret", "synthetic-token"), "bedrock-mantle", "cn-north-1"
    ).add_auth(expected)
    assert expected.headers["Authorization"] == sent["headers"]["Authorization"]


@pytest.mark.parametrize("route", ["provider", "model"])
def test_encoded_path_is_not_reencoded(client, model_cache, mock_proxy_client, aws, route):
    suffix = "v1/responses/id%2Fpart%252Fend"
    url = proxy_route(model_cache, route, suffix)
    result = client.post(url, json={"prompt": "hello"})
    assert result.status_code == 200
    assert (
        str(mock_proxy_client.request.call_args.kwargs["url"]) == f"https://bedrock-mantle.us-west-2.api.aws/{suffix}"
    )


@pytest.mark.parametrize("endpoint", [None, "https://private.example:8443/deployment/openai/v1"])
@pytest.mark.parametrize("upstream_status", [200, 201])
def test_discovery_is_signed_single_origin_list_independent_of_inference_prefix(
    client,
    model_cache,
    mock_proxy_client,
    mock_proxy_response,
    aws,
    monkeypatch,
    endpoint,
    upstream_status,
    upstream_counter,
):
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://ambient.example")
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_MANTLE", "http://ambient.example")
    url = proxy_route(model_cache, "provider", "v1/models", endpoint_url=endpoint, region="us-east-1")
    catalog = {
        "object": "list",
        "data": [{"id": "vendor.responses-only", "owned_by": "vendor"}, {"id": "vendor.openai-prefix"}],
    }
    mock_proxy_response._body = [json.dumps(catalog).encode()]
    mock_proxy_response.status = upstream_status
    result = client.get(url + "?after=ignored")
    assert result.status_code == 200, result.text
    assert result.json() == catalog
    assert_discovery_metric(upstream_counter, upstream_status, 200)
    mock_proxy_client.request.assert_called_once()
    sent = mock_proxy_client.request.call_args.kwargs
    origin = "https://private.example:8443" if endpoint else "https://bedrock-mantle.us-east-1.api.aws"
    assert str(sent["url"]) == origin + "/v1/models"
    assert mock_proxy_client.request.call_args.args == ("GET",)
    assert sent["data"] is None and sent["params"] == {} and sent["allow_redirects"] is False
    assert "/us-east-1/bedrock-mantle/aws4_request" in sent["headers"]["Authorization"]
    mock_proxy_response.close.assert_called_once()


@pytest.mark.parametrize("header_source", ["incoming", "default", "required"])
def test_discovery_strips_helix_headers_after_provider_overrides(
    client, model_cache, mock_proxy_client, mock_proxy_response, aws, header_source
):
    url = proxy_route(model_cache, "provider", "v1/models")
    p = model_cache.get_from_provider("default", "ollama").model_provider
    # Case-insensitive filtering covers authoritative identity and internal markers.
    platform_headers = {
        name.swapcase(): "private-helix-metadata" for name in (*TRUSTED_IDENTITY_HEADERS, INTERNAL_REQUEST_HEADER)
    }
    incoming = {"X-Caller-Option": "preserved", "X-Preference": "caller"}
    p.default_extra_headers = {"X-Default": "preserved", "X-Preference": "default"}
    p.required_extra_headers = {"X-Required": "preserved", "X-Preference": "required"}
    if header_source == "incoming":
        incoming.update(platform_headers)
    elif header_source == "default":
        p.default_extra_headers.update(platform_headers)
    else:
        p.required_extra_headers.update(platform_headers)
    mock_proxy_response._body = [b'{"object":"list","data":[]}']

    result = client.get(url, headers=incoming)

    assert result.status_code == 200, result.text
    sent = mock_proxy_client.request.call_args.kwargs
    assert all(name not in sent["headers"] for name in platform_headers)
    assert "private-helix-metadata" not in str(sent)
    assert sent["headers"]["X-Caller-Option"] == "preserved"
    assert sent["headers"]["X-Default"] == "preserved"
    assert sent["headers"]["X-Required"] == "preserved"
    assert sent["headers"]["X-Preference"] == "required"
    assert sent["headers"]["X-Amz-Date"] == "20260101T000000Z"
    expected = AWSRequest(method="GET", url=str(sent["url"]), headers=dict(sent["headers"]))
    SigV4Auth(
        Credentials("SYNTHETICKEY", "synthetic-secret", "synthetic-token"), "bedrock-mantle", "us-west-2"
    ).add_auth(expected)
    assert expected.headers["Authorization"] == sent["headers"]["Authorization"]


@pytest.mark.parametrize(
    ("payload", "failed_check"),
    [
        (None, "not an object"),
        ([], "not an object"),
        ({}, 'the "object" field is not "list"'),
        ({"data": []}, 'the "object" field is not "list"'),
        ({"object": "list", "data": None}, 'the "data" field is not a list'),
        ({"object": "list", "data": [None]}, "data[0] is not an object"),
        ({"object": "list", "data": [{"id": "ok"}, {"id": ""}]}, "data[1].id is not a non-empty string"),
        ({"object": "list", "data": [{"id": 3, "secret": "synthetic-value"}]}, "data[0].id is not a non-empty string"),
    ],
)
def test_malformed_discovery_rejects_entire_catalog(
    client, model_cache, mock_proxy_response, aws, payload, failed_check, upstream_counter
):
    url = proxy_route(model_cache, "provider", "v1/models")
    mock_proxy_response._body = [json.dumps(payload).encode()]
    response = client.get(url)
    assert response.status_code == 502
    assert set(response.json()) == {"detail"}
    # The detail names the failed check and repeats none of the upstream response.
    assert failed_check in response.json()["detail"]
    assert "synthetic-value" not in response.text
    assert_discovery_metric(upstream_counter, 200, 502)
    mock_proxy_response.close.assert_called_once()


@pytest.mark.parametrize("content_type", ["application/json", "text/event-stream"])
def test_invalid_json_or_stream_discovery_is_safe_failure(
    client, model_cache, mock_proxy_response, aws, content_type, caplog, upstream_counter
):
    url = proxy_route(model_cache, "provider", "v1/models")
    mock_proxy_response.headers = CIMultiDict({"content-type": content_type})
    mock_proxy_response.read = AsyncMock(return_value=b"Authorization: SYNTHETICKEY synthetic-token")
    response = client.get(url)
    assert response.status_code == 502
    assert "SYNTHETICKEY" not in response.text + caplog.text
    # An event stream may never end, so it is refused without reading its body.
    assert mock_proxy_response.read.await_count == (0 if content_type == "text/event-stream" else 1)
    assert_discovery_metric(upstream_counter, 200, 502)
    mock_proxy_response.close.assert_called_once()


def test_empty_discovery_is_valid(client, model_cache, mock_proxy_response, aws, upstream_counter):
    url = proxy_route(model_cache, "provider", "v1/models")
    mock_proxy_response._body = [b'{"object":"list","data":[]}']
    assert client.get(url).json() == {"object": "list", "data": []}
    assert_discovery_metric(upstream_counter, 200, 200)


@pytest.mark.parametrize("route", ["provider", "model", "discovery"])
@pytest.mark.parametrize("status", [302, 400, 401, 403, 404, 429, 500])
def test_safe_errors_preserve_authoritative_http_status(
    client, model_cache, mock_proxy_client, mock_proxy_response, aws, route, status, caplog, upstream_counter
):
    url = proxy_route(
        model_cache,
        "provider" if route == "discovery" else route,
        "v1/models" if route == "discovery" else "v1/chat/completions",
    )
    mock_proxy_response.status = status
    request_id = "12345678-1234-1234-1234-123456789abc"
    mock_proxy_response.headers = CIMultiDict(
        {"x-amzn-errortype": "ThrottlingException", "x-amzn-requestid": request_id, "retry-after": "30"}
    )

    if status == 302:
        mock_proxy_response.headers["Location"] = "https://other.invalid/collect"

    async def echo(*args, **kwargs):
        mock_proxy_response._body = [json.dumps(dict(kwargs["headers"])).encode()]
        return mock_proxy_response

    mock_proxy_client.request.side_effect = echo
    result = (
        client.get(url, follow_redirects=False)
        if route == "discovery"
        else client.post(url, json={}, follow_redirects=False)
    )
    visible = result.text + str(result.headers) + caplog.text
    assert "SYNTHETICKEY" not in visible and "synthetic-token" not in visible and "Signature=" not in visible
    if status == 302:
        assert result.status_code == 502
        assert "location" not in result.headers
        assert result.json()["detail"] == "Upstream provider returned a redirect."
        if route == "discovery":
            assert_discovery_metric(upstream_counter, status, 502)
        return
    assert result.status_code == (424 if status in (401, 403, 404) else status)
    if route == "discovery":
        assert_discovery_metric(upstream_counter, status, result.status_code)
    assert "ThrottlingException" in result.text and request_id in result.text
    if status in (401, 403, 404):
        assert f"[nemo_upstream_status={status}]" in result.text
    assert result.headers["retry-after"] == "30"


@pytest.mark.parametrize("route", ["provider", "model", "discovery"])
@pytest.mark.parametrize("failure", ["network", "payload", "credentials", "internal"])
def test_transport_and_sdk_failures_are_safe(
    client,
    model_cache,
    mock_proxy_client,
    mock_proxy_response,
    aws,
    monkeypatch,
    route,
    failure,
    caplog,
    upstream_counter,
):
    url = proxy_route(
        model_cache,
        "provider" if route == "discovery" else route,
        "v1/models" if route == "discovery" else "v1/chat/completions",
    )
    echo = "Authorization: SYNTHETICKEY synthetic-token"
    if failure == "credentials":
        monkeypatch.setattr(
            aws._get_session(),
            "get_credentials",
            Mock(side_effect=CredentialRetrievalError(provider="test", error_msg=echo)),
        )
    elif failure == "network":
        mock_proxy_client.request.side_effect = aiohttp.ClientConnectionError(echo)
    elif failure == "internal":
        mock_proxy_client.request.side_effect = RuntimeError(echo)
    else:
        mock_proxy_response.read = AsyncMock(side_effect=aiohttp.ClientPayloadError(echo))
        if route == "provider":
            mock_proxy_client.request.side_effect = aiohttp.ClientPayloadError(echo)
    result = client.get(url) if route == "discovery" else client.post(url, json={})
    assert result.status_code == (500 if failure == "internal" else 502)
    assert "SYNTHETICKEY" not in result.text + caplog.text and "synthetic-token" not in result.text + caplog.text
    if route == "discovery":
        if failure == "credentials":
            # Preparation failed before any upstream proxy attempt.
            upstream_counter.add.assert_not_called()
        else:
            assert_discovery_metric(upstream_counter, 200 if failure == "payload" else None, result.status_code)


def test_discovery_response_construction_failure_is_counted_once(
    client, model_cache, mock_proxy_response, aws, upstream_counter
):
    url = proxy_route(model_cache, "provider", "v1/models")
    # json.loads accepts NaN, but JSONResponse cannot serialize it.
    mock_proxy_response._body = [b'{"object":"list","data":[{"id":"model","created":NaN}]}']
    with pytest.raises(ValueError, match="Out of range float values"):
        client.get(url)
    assert_discovery_metric(upstream_counter, 200, 500)


@pytest.mark.parametrize("route", ["provider", "discovery"])
def test_default_partition_error_is_actionable(client, model_cache, aws, route):
    url = proxy_route(
        model_cache, "provider", "v1/models" if route == "discovery" else "v1/chat/completions", region="cn-north-1"
    )
    result = client.get(url) if route == "discovery" else client.post(url, json={})
    assert result.status_code == 502
    assert "no default endpoint for region cn-north-1 in partition aws-cn" in result.text
    assert "backend_config.endpoint_url" in result.text


def test_static_judge_target_fails_closed(model_cache):
    proxy_route(model_cache, "model")
    entity = model_cache.get_from_provider("default", "ollama").model_provider.served_models[0].model_entity_id
    accessor = InferenceMiddlewareCacheAccessorImpl(model_cache, VirtualModelCache())
    view = accessor.get_model_providers_for_model(entity)[0]
    assert view.backend_type == ModelProviderBackendType.AWS_BEDROCK_MANTLE
    assert isinstance(view.backend_config, BedrockMantleBackendConfig)
    with pytest.raises(ValueError, match="authenticated gateway"):
        accessor.get_inference_url_and_model(entity)


def test_openai_models_path_is_not_mantle_discovery(client, model_cache, mock_proxy_client, aws):
    url = proxy_route(model_cache, "provider", "openai/v1/models")
    model_cache.get_from_provider(
        "default", "ollama"
    ).model_provider.request_path_rewrite_rules = RequestPathRewriteRules()
    result = client.get(url)
    assert result.status_code == 200
    assert (
        str(mock_proxy_client.request.call_args.kwargs["url"])
        == "https://bedrock-mantle.us-west-2.api.aws/openai/v1/models"
    )


@pytest.mark.parametrize("endpoint", [None, "https://private.example"])
async def test_sdk_region_validation_precedes_hostname_construction_and_signing(aws, endpoint):
    from botocore.exceptions import InvalidRegionError

    with pytest.raises(InvalidRegionError):
        await aws.mantle_endpoint("us-west-2/unsafe", endpoint)
