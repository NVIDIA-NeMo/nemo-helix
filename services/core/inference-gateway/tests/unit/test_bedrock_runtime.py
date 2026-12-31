# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Synthetic SDK/signature tests. Never resolve ambient AWS credentials or contact AWS."""

import json
import threading
from datetime import datetime, timezone
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials, RefreshableCredentials
from botocore.exceptions import ClientError, NoRegionError
from botocore.stub import Stubber
from multidict import CIMultiDict
from nemo_helix_plugin.inference_middleware import ServedModel, UnsupportedDirectInferenceTargetError
from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig, ModelProviderBackendType
from nemo_helix_plugin.models.types import ModelProvider, ServedModelMapping
from nhx.core.inference_gateway.api.middleware_registry import InferenceMiddlewareCacheAccessorImpl
from nhx.core.inference_gateway.api.virtual_model_cache import VirtualModelCache
from nhx.core.inference_gateway.backends import provider as backend
from nhx.core.inference_gateway.backends.aws import AWSBackendSession
from nhx.core.inference_gateway.backends.bedrock_runtime import BedrockDiscoveryError, discover_served_models
from nhx.core.inference_gateway.backends.request import NextRequestInfo

pytestmark = pytest.mark.usefixtures("aws_signing_clock")


def provider(**config):
    return ModelProvider(
        name="bedrock",
        workspace="default",
        backend_type="aws_bedrock_runtime",
        backend_config=BedrockRuntimeBackendConfig(**config),
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


@pytest.fixture
def aws(monkeypatch):
    # Explicit synthetic credentials/region; boto3 never reads the host's credential chain.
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


@pytest.mark.parametrize("service", ["bedrock", "bedrock-mantle"])
async def test_sign_final_bytes_url_headers_and_refresh_off_loop(aws, monkeypatch, service):
    main_thread = threading.get_ident()
    refreshed = []

    def refresh():
        refreshed.append(threading.get_ident())
        return {
            "access_key": "REFRESHEDKEY",
            "secret_key": "refreshed-secret",
            "token": "refreshed-token",
            "expiry_time": "2099-01-01T00:00:00Z",
        }

    credentials = RefreshableCredentials.create_from_metadata(
        metadata={
            "access_key": "OLDKEY",
            "secret_key": "old-secret",
            "token": "old-token",
            "expiry_time": "2000-01-01T00:00:00Z",
        },
        refresh_using=refresh,
        method="synthetic-irsa",
    )
    session = aws._get_session()
    monkeypatch.setattr(session, "get_credentials", lambda: credentials)
    request = NextRequestInfo(
        method="POST",
        url="https://private.example/a%2Fb/openai/v1/chat/completions",
        query_params=[("q", "one two"), ("q", "/+")],
        body=b'{"model":"final", "value":1}',
        headers=CIMultiDict(
            {
                "Authorization": "caller",
                "Host": "evil",
                "X-Amz-Security-Token": "stale",
                "X-Amz-Date": "stale",
                "X-Amz-Content-Sha256": "stale",
                "X-Provider": "final",
                "Content-Length": "999",
                "X-Nemo-Caller-Context": "secret",
            }
        ),
    )
    signed = await aws.sign(request, "us-west-2", service)
    assert refreshed and all(thread != main_thread for thread in refreshed)
    assert signed.signed and signed.query_params == {}
    assert signed.url.endswith("?q=one%20two&q=%2F%2B")
    assert signed.body == request.body
    assert signed.headers["Host"] == "private.example"
    assert signed.headers["Content-Length"] == str(len(signed.body))
    assert signed.headers["X-Amz-Security-Token"] == "refreshed-token"
    assert signed.headers["X-Amz-Date"] == "20260101T000000Z"
    assert "x-nemo-caller-context" not in signed.headers
    assert "REFRESHEDKEY/" in signed.headers["Authorization"]
    assert f"/us-west-2/{service}/aws4_request" in signed.headers["Authorization"]
    # Recompute from the exact outgoing representation, independently of preparation.
    expected = AWSRequest(method=signed.method, url=signed.url, data=signed.body, headers=dict(signed.headers))
    SigV4Auth(Credentials("REFRESHEDKEY", "refreshed-secret", "refreshed-token"), service, "us-west-2").add_auth(
        expected
    )
    assert expected.headers["Authorization"] == signed.headers["Authorization"]
    second = await aws.sign(request, "us-west-2", service)
    assert "REFRESHEDKEY" in second.headers["Authorization"]
    assert len(refreshed) == 1


async def test_ambient_endpoint_overrides_do_not_change_runtime_or_discovery(aws, monkeypatch):
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://ambient.example")
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK", "http://catalog.example")
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "http://inference.example")
    endpoint, region = await aws.runtime_endpoint(None)
    assert endpoint == "https://bedrock-runtime.us-west-2.amazonaws.com"
    assert region == "us-west-2"
    assert aws.client("bedrock", None).meta.endpoint_url == "https://bedrock.us-west-2.amazonaws.com"


async def test_session_is_lazy_reuses_clients_and_resolves_sdk_region(aws):
    assert aws._session is None
    endpoint, region = await aws.runtime_endpoint(None)
    assert endpoint == "https://bedrock-runtime.us-west-2.amazonaws.com"
    assert region == "us-west-2"
    assert aws.client("bedrock", None) is aws.client("bedrock", None)
    await aws.close()
    assert not aws._clients and aws._session is None


def _foundation(model_id):
    return {
        "modelArn": f"arn:aws:bedrock:us-west-2::foundation-model/{model_id}",
        "modelId": model_id,
        "inferenceTypesSupported": ["PROVISIONED"],
    }


def _profile(model_id):
    return {
        "inferenceProfileId": model_id,
        "inferenceProfileName": model_id,
        "inferenceProfileArn": f"arn:aws:bedrock:us-west-2:123456789012:inference-profile/{model_id}",
        "models": [{"modelArn": "arn:aws:bedrock:us-west-2::foundation-model/vendor.model"}],
        "status": "ACTIVE",
        "type": "SYSTEM_DEFINED",
    }


async def test_default_discovers_all_foundation_models_without_profiles_or_compatibility_filter(aws):
    p = provider(endpoint_url="https://private.example")
    with Stubber(aws.client("bedrock", None)) as stub:
        stub.add_response(
            "list_foundation_models",
            {"modelSummaries": [_foundation("vendor.embedding:1"), _foundation("vendor.image:2")]},
            {},
        )
        result = await discover_served_models(p, aws)
        stub.assert_no_pending_responses()
    assert result == ["vendor.embedding:1", "vendor.image:2"]
    assert p.connection_config.region is None
    assert aws.client("bedrock", None).meta.endpoint_url == "https://bedrock.us-west-2.amazonaws.com"


async def test_system_profile_pagination_shared_and_verbatim(aws):
    p = provider(model_discovery={"geographic_profiles": True, "global_profiles": True})
    with Stubber(aws.client("bedrock", None)) as stub:
        stub.add_response("list_foundation_models", {"modelSummaries": [_foundation("vendor.model:1")]}, {})
        stub.add_response(
            "list_inference_profiles",
            {"inferenceProfileSummaries": [_profile("us.vendor.model:1")], "nextToken": "next"},
            {"typeEquals": "SYSTEM_DEFINED"},
        )
        stub.add_response(
            "list_inference_profiles",
            {
                "inferenceProfileSummaries": [
                    _profile("in.vendor.model:3"),
                    _profile("global.vendor.model:2"),
                    _profile("custom.application"),
                ]
            },
            {"typeEquals": "SYSTEM_DEFINED", "nextToken": "next"},
        )
        result = await discover_served_models(p, aws)
        stub.assert_no_pending_responses()
    assert result == ["vendor.model:1", "us.vendor.model:1", "in.vendor.model:3", "global.vendor.model:2"]


@pytest.mark.parametrize("category", ["geographic", "global"])
async def test_profile_only_discovery_filters_disabled_categories(aws, category):
    p = provider(model_discovery={"direct_models": False, f"{category}_profiles": True})
    with Stubber(aws.client("bedrock", None)) as stub:
        stub.add_response(
            "list_inference_profiles",
            {"inferenceProfileSummaries": [_profile("us.vendor.model"), _profile("global.vendor.model")]},
            {"typeEquals": "SYSTEM_DEFINED"},
        )
        result = await discover_served_models(p, aws)
        stub.assert_no_pending_responses()
    assert result == ["us.vendor.model" if category == "geographic" else "global.vendor.model"]


@pytest.mark.parametrize("direct_fails", [False, True])
async def test_any_enabled_category_failure_rejects_refresh(aws, direct_fails):
    p = provider(model_discovery={"geographic_profiles": True})
    p.served_models = [ServedModelMapping(served_model_name="vendor.old", model_entity_id="default/old")]
    with Stubber(aws.client("bedrock", None)) as stub:
        if direct_fails:
            stub.add_client_error(
                "list_foundation_models", "AccessDeniedException", http_status_code=403, expected_params={}
            )
        else:
            stub.add_response("list_foundation_models", {"modelSummaries": [_foundation("vendor.new")]}, {})
            stub.add_client_error(
                "list_inference_profiles",
                "AccessDeniedException",
                http_status_code=403,
                expected_params={"typeEquals": "SYSTEM_DEFINED"},
            )
        with pytest.raises(BedrockDiscoveryError) as error:
            await discover_served_models(p, aws)
        stub.assert_no_pending_responses()
    assert error.value.auth_error
    assert f"Bedrock {'direct' if direct_fails else 'geographic'} discovery failed" in str(error.value)
    assert not hasattr(error.value, "snapshot")


async def test_all_categories_disabled_avoids_sdk_configuration(aws, monkeypatch):
    sdk_client = MagicMock(side_effect=AssertionError("Disabled discovery must not resolve AWS configuration"))
    monkeypatch.setattr(aws, "client", sdk_client)
    assert await discover_served_models(provider(model_discovery={"direct_models": False}), aws) == []
    sdk_client.assert_not_called()


@pytest.mark.parametrize("route", ["provider", "model", "openai"])
def test_both_proxy_paths_sign_final_request_without_redirects(client, mock_proxy_client, model_cache, aws, route):
    info = model_cache.get_from_provider("default", "ollama")
    original = info.model_provider
    info.model_provider = provider(endpoint_url="https://private.example/deployment")
    info.model_provider.served_models = original.served_models
    info.model_provider.required_extra_body = {"temperature": 0.25}
    info.model_provider.required_extra_headers = {"X-Final": "required", "X-Amz-Security-Token": "wrong"}
    model_cache.rebuild_model_entity_map()
    entity = original.served_models[0].model_entity_id
    upstream_model = original.served_models[0].served_model_name
    if route == "provider":
        url = "/v2/workspaces/default/provider/ollama/-/openai/v1/chat/completions"
        model = "unregistered-model"
    elif route == "model":
        workspace, name = entity.split("/", 1)
        url = f"/v2/workspaces/{workspace}/model/{name}/-/openai/v1/chat/completions"
        model = entity
    else:
        workspace, _ = entity.split("/", 1)
        url = f"/v2/workspaces/{workspace}/openai/-/openai/v1/chat/completions"
        model = entity
    response = client.post(
        url + "?q=a&q=b", json={"model": model, "temperature": 1}, headers={"Authorization": "Bearer caller"}
    )
    assert response.status_code == 200, response.text
    sent = mock_proxy_client.request.call_args.kwargs
    assert str(sent["url"]) == "https://private.example/deployment/openai/v1/chat/completions?q=a&q=b"
    assert sent["allow_redirects"] is False and sent["params"] == {}
    assert json.loads(sent["data"]) == {"model": model if route == "provider" else upstream_model, "temperature": 0.25}
    assert sent["headers"]["X-Final"] == "required"
    assert sent["headers"]["X-Amz-Security-Token"] == "synthetic-token"
    assert "bedrock/aws4_request" in sent["headers"]["Authorization"]
    assert "caller" not in str(sent)


def test_provider_proxy_preserves_encoded_model_arn_path(client, mock_proxy_client, model_cache, aws):
    model_cache.get_from_provider("default", "ollama").model_provider = provider()
    suffix = "model/arn%3Aaws%3Abedrock%3Aus-west-2%3A%3Afoundation-model%2Fvendor.model/invoke"
    response = client.post(f"/v2/workspaces/default/provider/ollama/-/{suffix}", json={"prompt": "hello"})
    assert response.status_code == 200
    sent = mock_proxy_client.request.call_args.kwargs
    assert "%2Fvendor.model/invoke" in str(sent["url"])
    assert "foundation-model/vendor.model" not in str(sent["url"])
    assert "Authorization" in sent["headers"]


def test_rewritten_path_does_not_reuse_original_encoding():
    from starlette.requests import Request

    request = Request(
        {"type": "http", "path": "/provider/p/-/model/a/b/invoke", "raw_path": b"/provider/p/-/model/a%2Fb/invoke"}
    )
    assert backend._encoded_request_path(request, "model/a/b/invoke") == "model/a%2Fb/invoke"
    assert backend._encoded_request_path(request, "v1/chat/completions") == "v1/chat/completions"


def test_provider_discovery_route_uses_catalog_not_inference_http(client, mock_proxy_client, model_cache, aws):
    info = model_cache.get_from_provider("default", "ollama")
    info.model_provider = provider()
    with Stubber(aws.client("bedrock", None)) as stub:
        stub.add_response("list_foundation_models", {"modelSummaries": [_foundation("vendor.model")]}, {})
        response = client.get("/v2/workspaces/default/provider/ollama/-/v1/models")
    assert response.status_code == 200
    assert response.json() == {
        "object": "list",
        "data": [{"id": "vendor.model", "object": "model", "owned_by": "amazon-bedrock"}],
    }
    mock_proxy_client.request.assert_not_called()


def test_aws_static_middleware_target_fails_closed_and_preserves_backend_identity(model_cache):
    info = model_cache.get_from_provider("default", "ollama")
    old = info.model_provider
    info.model_provider = provider()
    info.model_provider.served_models = old.served_models
    model_cache.rebuild_model_entity_map()
    accessor = InferenceMiddlewareCacheAccessorImpl(model_cache, VirtualModelCache())
    entity_id = old.served_models[0].model_entity_id
    view = accessor.get_model_providers_for_model(entity_id)[0]
    assert view.backend_type == ModelProviderBackendType.AWS_BEDROCK_RUNTIME
    assert view.host_url is None
    assert isinstance(view.backend_config, BedrockRuntimeBackendConfig)
    with pytest.raises(UnsupportedDirectInferenceTargetError, match="authenticated gateway"):
        accessor.get_inference_url_and_model(entity_id)
    served = accessor.get_served_model(entity_id)
    assert served == ServedModel(served_model_name=old.served_models[0].served_model_name, calls_back_as_caller=False)


@pytest.mark.parametrize(
    ("error_code", "status_code"),
    [("AccessDeniedException", 424), ("ExpiredTokenException", 424), ("ThrottlingException", 502)],
)
def test_provider_profile_failure_returns_ordinary_error_after_direct_success(
    client, model_cache, aws, error_code, status_code
):
    model_cache.get_from_provider("default", "ollama").model_provider = provider(
        model_discovery={"geographic_profiles": True}
    )
    with Stubber(aws.client("bedrock", None)) as stub:
        stub.add_response("list_foundation_models", {"modelSummaries": [_foundation("vendor.new")]}, {})
        stub.add_client_error(
            "list_inference_profiles",
            error_code,
            service_message="sensitive upstream payload",
            http_status_code=403 if status_code == 424 else 429,
            expected_params={"typeEquals": "SYSTEM_DEFINED"},
        )
        response = client.get("/v2/workspaces/default/provider/ollama/-/v1/models")
        stub.assert_no_pending_responses()
    assert response.status_code == status_code
    assert set(response.json()) == {"detail"}
    detail = response.json()["detail"]
    assert f"Bedrock geographic discovery failed ({error_code}; HTTP" in detail
    assert "sensitive" not in detail
    if status_code == 424:
        assert "rejected the request" in detail and "[nemo_upstream_status=403]" in detail


async def test_missing_sdk_configuration_returns_catalog_error(aws, monkeypatch):
    p = provider(endpoint_url="https://changed.example")
    p.served_models = [ServedModelMapping(served_model_name="vendor.old", model_entity_id="default/retained")]
    monkeypatch.setattr(aws, "client", lambda *args: (_ for _ in ()).throw(NoRegionError()))
    with pytest.raises(BedrockDiscoveryError) as error:
        await discover_served_models(p, aws)
    assert "Bedrock catalog discovery failed (NoRegionError)" in str(error.value)
    assert not error.value.auth_error


async def test_later_page_failure_does_not_publish_partial_profile_fetch(aws):
    p = provider(model_discovery={"direct_models": False, "geographic_profiles": True})
    p.served_models = [ServedModelMapping(served_model_name="us.vendor.old", model_entity_id="default/old")]
    with Stubber(aws.client("bedrock", None)) as stub:
        stub.add_response(
            "list_inference_profiles",
            {"inferenceProfileSummaries": [_profile("us.vendor.new")], "nextToken": "next"},
            {"typeEquals": "SYSTEM_DEFINED"},
        )
        stub.add_client_error(
            "list_inference_profiles",
            "ThrottlingException",
            expected_params={"typeEquals": "SYSTEM_DEFINED", "nextToken": "next"},
        )
        with pytest.raises(BedrockDiscoveryError) as error:
            await discover_served_models(p, aws)
        stub.assert_no_pending_responses()
    assert "Bedrock geographic discovery failed (ThrottlingException; HTTP 400)" in str(error.value)
    assert not error.value.auth_error


@pytest.mark.parametrize("category", ["direct", "geographic"])
@pytest.mark.parametrize("summaries", [None, {}, [None], [{}], [{"id": None}], [{"id": 123}], [{"id": ""}]])
async def test_malformed_sdk_response_rejects_entire_catalog(aws, monkeypatch, category, summaries):
    sdk_client = MagicMock()
    monkeypatch.setattr(aws, "client", lambda *args: sdk_client)
    key, id_key = (
        ("modelSummaries", "modelId") if category == "direct" else ("inferenceProfileSummaries", "inferenceProfileId")
    )
    if isinstance(summaries, list):
        summaries = [{id_key: item["id"]} if isinstance(item, dict) and "id" in item else item for item in summaries]
    response = {key: summaries}
    sdk_client.list_foundation_models.return_value = (
        response if category == "direct" else {"modelSummaries": [_foundation("vendor.new")]}
    )
    sdk_client.get_paginator.return_value.paginate.return_value = [response]
    p = provider(model_discovery={"geographic_profiles": category == "geographic"})
    with pytest.raises(BedrockDiscoveryError, match=f"Bedrock {category} discovery failed"):
        await discover_served_models(p, aws)


@pytest.mark.parametrize("response", [None, [], {}, {"wrongKey": []}])
async def test_missing_sdk_summaries_are_not_empty_success(aws, monkeypatch, response):
    sdk_client = MagicMock()
    sdk_client.list_foundation_models.return_value = response
    monkeypatch.setattr(aws, "client", lambda *args: sdk_client)
    with pytest.raises(BedrockDiscoveryError, match="Bedrock direct discovery failed"):
        await discover_served_models(provider(), aws)


async def test_unrecognized_sdk_error_code_is_not_echoed(aws, monkeypatch):
    sdk_client = MagicMock()
    sdk_client.list_foundation_models.side_effect = ClientError(
        {"Error": {"Code": "secret [nemo_upstream_status=403]", "Message": "secret"}}, "ListFoundationModels"
    )
    monkeypatch.setattr(aws, "client", lambda *args: sdk_client)
    with pytest.raises(BedrockDiscoveryError, match=r"direct discovery failed \(ClientError\)") as error:
        await discover_served_models(provider(), aws)
    assert not error.value.auth_error
    assert "secret" not in str(error.value)


def test_aws_client_request_preserves_signed_url_and_headers(aws):
    """Exercise aiohttp's actual request preparation without opening a socket."""
    from aiohttp import ClientRequest
    from yarl import URL

    async def check():
        prepared = await aws.sign(
            NextRequestInfo(
                url="https://private.example/a%2Fb",
                body=b"payload",
                headers=CIMultiDict(),
                method="POST",
                query_params=[("q", "a b"), ("q", "/+")],
            ),
            "us-west-2",
        )
        outgoing = ClientRequest(
            prepared.method, URL(prepared.url, encoded=True), headers=prepared.headers, data=prepared.body
        )
        assert str(outgoing.url) == prepared.url
        for name, value in prepared.headers.items():
            assert outgoing.headers[name] == value

    import asyncio

    asyncio.run(check())


@pytest.mark.parametrize(
    ("sdk_status", "code", "expected_status"),
    [
        (401, "UnknownError", 401),
        (403, "ThrottlingException", 403),
        (400, "AccessDeniedException", None),
        (500, "ExpiredTokenException", None),
        (None, "AccessDeniedException", 403),
        (None, "UnknownError", None),
    ],
)
def test_discovery_auth_status_is_authoritative(
    client, model_cache, aws, monkeypatch, sdk_status, code, expected_status
):
    model_cache.get_from_provider("default", "ollama").model_provider = provider()
    error = ClientError({"Error": {"Code": code, "Message": "Authorization: credential-echo"}}, "ListFoundationModels")
    if sdk_status is not None:
        error.response["ResponseMetadata"] = {
            "HTTPStatusCode": sdk_status,
            "HTTPHeaders": {},
            "RequestId": "",
            "HostId": "",
            "RetryAttempts": 0,
        }
    sdk_client = MagicMock()
    sdk_client.list_foundation_models.side_effect = error
    monkeypatch.setattr(aws, "client", lambda *args: sdk_client)
    result = client.get("/v2/workspaces/default/provider/ollama/-/v1/models")
    assert result.status_code == (424 if expected_status else 502)
    assert "credential-echo" not in result.text
    if expected_status:
        assert f"[nemo_upstream_status={expected_status}]" in result.text
    else:
        assert "nemo_upstream_status" not in result.text


def _aws_proxy_route(model_cache, route):
    info = model_cache.get_from_provider("default", "ollama")
    original = info.model_provider
    info.model_provider = provider()
    info.model_provider.served_models = original.served_models
    model_cache.rebuild_model_entity_map()
    if route == "provider":
        return "/v2/workspaces/default/provider/ollama/-/v1/chat/completions"
    entity = original.served_models[0].model_entity_id
    workspace, name = entity.split("/", 1)
    return f"/v2/workspaces/{workspace}/model/{name}/-/v1/chat/completions"


@pytest.mark.parametrize("route", ["provider", "model"])
@pytest.mark.parametrize("status", [302, 400, 401, 403, 429, 500])
def test_proxy_error_diagnostics_never_echo_aws_credentials(
    client, model_cache, aws, mock_proxy_response, mock_proxy_client, monkeypatch, route, status
):
    from unittest.mock import Mock

    url = _aws_proxy_route(model_cache, route)
    logger = Mock()
    monkeypatch.setattr("nhx.core.inference_gateway.api.proxy.logger", logger)
    request_id = "12345678-1234-1234-1234-123456789abc"
    mock_proxy_response.status = status
    mock_proxy_response.headers = CIMultiDict(
        {
            "x-amzn-errortype": "InvalidSignatureException",
            "x-amzn-requestid": request_id,
            "retry-after": "30",
            "x-credential-echo": "synthetic-token",
        }
    )

    if status == 302:
        mock_proxy_response.headers["Location"] = "https://other.invalid/collect"

    async def echo_credentials(*args, **kwargs):
        mock_proxy_response._body = [json.dumps(dict(kwargs["headers"])).encode()]
        return mock_proxy_response

    mock_proxy_client.request.side_effect = echo_credentials
    result = client.post(url, json={"model": "anything"}, follow_redirects=False)
    visible = result.text + str(result.headers) + str(logger.mock_calls)
    assert "SYNTHETICKEY" not in visible and "synthetic-token" not in visible
    assert "Signature=" not in visible and "x-credential-echo" not in visible
    if status == 302:
        assert result.status_code == 502
        assert "location" not in result.headers
        assert result.json()["detail"] == "Upstream provider returned a redirect."
        return
    assert result.status_code == (424 if status in (401, 403) else status)
    assert f"HTTP {status}" in result.text
    assert "InvalidSignatureException" in result.text and request_id in result.text
    assert result.headers["retry-after"] == "30"


@pytest.mark.parametrize("route", ["provider", "model"])
def test_proxy_untrusted_error_diagnostic_headers_are_not_echoed(
    client, model_cache, aws, mock_proxy_response, monkeypatch, route
):
    from unittest.mock import Mock

    url = _aws_proxy_route(model_cache, route)
    logger = Mock()
    monkeypatch.setattr("nhx.core.inference_gateway.api.proxy.logger", logger)
    mock_proxy_response.status = 500
    mock_proxy_response._body = [b'{"__type":"credential-echo","message":"credential-echo"}']
    mock_proxy_response.headers = CIMultiDict(
        {
            "x-amzn-errortype": "credential-echo",
            "x-amzn-requestid": "credential-echo",
            "retry-after": "credential-echo",
        }
    )
    result = client.post(url, json={"model": "anything"})
    assert result.status_code == 500
    assert "credential-echo" not in result.text + str(result.headers) + str(logger.mock_calls)


@pytest.mark.parametrize("route", ["provider", "model"])
@pytest.mark.parametrize("failure", ["network", "internal", "payload", "json"])
def test_proxy_exceptions_never_echo_aws_credentials(
    client, model_cache, aws, mock_proxy_response, mock_proxy_client, monkeypatch, route, failure
):
    from unittest.mock import AsyncMock, Mock

    import aiohttp

    url = _aws_proxy_route(model_cache, route)
    logger = Mock()
    monkeypatch.setattr("nhx.core.inference_gateway.api.proxy.logger", logger)
    echo = "Authorization: SYNTHETICKEY Signature=secret X-Amz-Security-Token: synthetic-token"
    if failure == "network":
        mock_proxy_client.request.side_effect = aiohttp.ClientConnectionError(echo)
    elif failure == "internal":
        mock_proxy_client.request.side_effect = RuntimeError(echo)
    elif failure == "payload":
        mock_proxy_response.read = AsyncMock(side_effect=aiohttp.ClientPayloadError(echo))

        async def broken_stream(*args):
            raise aiohttp.ClientPayloadError(echo)
            yield b""

        mock_proxy_response.content.iter_chunked = broken_stream
    else:
        monkeypatch.setattr(
            "nhx.core.inference_gateway.api.proxy.json",
            Mock(loads=Mock(side_effect=ValueError(echo)), JSONDecodeError=json.JSONDecodeError),
        )
        if route == "provider":
            mock_proxy_client.request.side_effect = ValueError(echo)
    if failure == "payload" and route == "provider":
        with pytest.raises(Exception) as error:
            client.post(url, content=b"{}", headers={"content-type": "application/json"})
        visible = str(error.value) + str(logger.mock_calls)
    else:
        result = client.post(url, content=b"{}", headers={"content-type": "application/json"})
        assert result.status_code in (500, 502)
        visible = result.text + str(logger.mock_calls)
    assert "SYNTHETICKEY" not in visible and "synthetic-token" not in visible and "Signature=" not in visible


@pytest.mark.parametrize("route", ["provider", "model"])
def test_sdk_preparation_exception_never_echoes_credentials(client, model_cache, aws, monkeypatch, route):
    from botocore.exceptions import CredentialRetrievalError

    url = _aws_proxy_route(model_cache, route)

    def fail(*args):
        raise CredentialRetrievalError(provider="synthetic", error_msg="SYNTHETICKEY synthetic-token")

    monkeypatch.setattr(aws, "client", fail)
    result = client.post(url, json={"model": "anything"})
    assert result.status_code == 502
    assert "CredentialRetrievalError" in result.text
    assert "SYNTHETICKEY" not in result.text and "synthetic-token" not in result.text


@pytest.mark.parametrize("suffix", ["model/a%252Fb/invoke", "model/a%25b%2Fc/invoke", "model/a%2fb/invoke"])
def test_proxy_preserves_encoded_percent_and_slash(client, model_cache, mock_proxy_client, aws, suffix):
    model_cache.get_from_provider("default", "ollama").model_provider = provider()
    result = client.post(f"/v2/workspaces/default/provider/ollama/-/{suffix}", json={"prompt": "hi"})
    assert result.status_code == 200
    assert str(mock_proxy_client.request.call_args.kwargs["url"]).endswith("/" + suffix)


def test_model_proxy_uses_middleware_replacement_path(client, model_cache, mock_proxy_client, aws, monkeypatch):
    url = _aws_proxy_route(model_cache, "model").replace("v1/chat/completions", "model/a%2Fb/invoke")

    async def rewrite(calls, plugins, ctx, request):
        request.path = "model/replaced%2Fmodel/invoke"
        return request

    monkeypatch.setattr("nhx.core.inference_gateway.api.proxy.execute_request_middleware", rewrite)
    result = client.post(url, json={"prompt": "hi"})
    assert result.status_code == 200
    assert str(mock_proxy_client.request.call_args.kwargs["url"]).endswith("/model/replaced%2Fmodel/invoke")


@pytest.mark.parametrize("metadata", [None, [], {"HTTPStatusCode": None}, {"HTTPStatusCode": "403"}])
def test_malformed_sdk_status_does_not_enable_error_code_fallback(metadata):
    error = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "credential-echo"}}, "ListFoundationModels"
    )
    error.response.update(ResponseMetadata=metadata)
    failure = BedrockDiscoveryError("direct", error)
    assert not failure.auth_error
    assert "credential-echo" not in str(failure)


async def test_profile_endpoint_overrides_are_ignored_and_explicit_provider_endpoint_is_used(aws, monkeypatch):
    from starlette.requests import Request

    aws._get_session()._session.set_config_variable("endpoint_url", "http://profile-endpoint.example")
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "http://ambient.example")
    prepared = await backend.build_provider_request(
        Request({"type": "http", "method": "GET", "headers": [], "query_string": b""}),
        provider(endpoint_url="https://explicit.example/deployment"),
        "v1/chat/completions",
    )
    assert prepared.url == "https://explicit.example/deployment/v1/chat/completions"
    assert prepared.headers["Host"] == "explicit.example"
    assert aws.client("bedrock", None).meta.endpoint_url == "https://bedrock.us-west-2.amazonaws.com"


def test_model_sse_transport_exception_is_sanitized(client, model_cache, aws, mock_proxy_response):
    import traceback

    import aiohttp

    url = _aws_proxy_route(model_cache, "model")
    mock_proxy_response.headers = CIMultiDict({"content-type": "text/event-stream"})

    async def broken_stream():
        raise aiohttp.ClientPayloadError("SYNTHETICKEY synthetic-token")
        yield b""

    mock_proxy_response.content.iter_any = broken_stream
    with pytest.raises(Exception) as error:
        client.post(url, json={"stream": True})
    # The server can log an exception after headers have already been sent.
    rendered = "".join(traceback.format_exception(error.value))
    assert "SYNTHETICKEY" not in rendered and "synthetic-token" not in rendered
