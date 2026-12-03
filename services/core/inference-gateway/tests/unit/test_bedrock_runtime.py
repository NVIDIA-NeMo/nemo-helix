# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Synthetic SDK/signature tests. Never resolve ambient AWS credentials or contact AWS."""

import json
import threading
from datetime import datetime, timezone

import boto3
import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials, RefreshableCredentials
from botocore.stub import Stubber
from multidict import CIMultiDict
from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig, ModelProviderBackendType
from nemo_helix_plugin.models.types import ModelProvider, ServedModelMapping
from nhx.core.inference_gateway.api.middleware_registry import InferenceMiddlewareCacheAccessorImpl
from nhx.core.inference_gateway.api.virtual_model_cache import VirtualModelCache
from nhx.core.inference_gateway.backends import provider as backend
from nhx.core.inference_gateway.backends.aws import AWSBackendSession
from nhx.core.inference_gateway.backends.bedrock_runtime import BedrockDiscoveryError, discover_served_models
from nhx.core.inference_gateway.backends.request import NextRequestInfo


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


async def test_sign_final_bytes_url_headers_and_refresh_off_loop(aws, monkeypatch):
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
    signed = await aws.sign(request, "us-west-2")
    assert refreshed and all(thread != main_thread for thread in refreshed)
    assert signed.signed and signed.query_params == {}
    assert signed.url.endswith("?q=one%20two&q=%2F%2B")
    assert signed.body == request.body
    assert signed.headers["Host"] == "private.example"
    assert signed.headers["Content-Length"] == str(len(signed.body))
    assert signed.headers["X-Amz-Security-Token"] == "refreshed-token"
    assert "x-nemo-caller-context" not in signed.headers
    assert "REFRESHEDKEY/" in signed.headers["Authorization"]
    assert "/us-west-2/bedrock/aws4_request" in signed.headers["Authorization"]
    # Recompute from the exact outgoing representation, independently of preparation.
    expected = AWSRequest(method=signed.method, url=signed.url, data=signed.body, headers=dict(signed.headers))
    SigV4Auth(Credentials("REFRESHEDKEY", "refreshed-secret", "refreshed-token"), "bedrock", "us-west-2").add_auth(
        expected
    )
    assert expected.headers["Authorization"] == signed.headers["Authorization"]
    second = await aws.sign(request, "us-west-2")
    assert "REFRESHEDKEY" in second.headers["Authorization"]
    assert len(refreshed) == 1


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
    assert result.model_ids == ["vendor.embedding:1", "vendor.image:2"]
    assert not result.diagnostics
    assert p.connection_config.region is None
    assert aws.client("bedrock", None).meta.endpoint_url == "https://bedrock.us-west-2.amazonaws.com"


async def test_system_profile_pagination_shared_and_verbatim(aws):
    p = provider(model_discovery={"direct": False, "geographic": True, "global": True})
    with Stubber(aws.client("bedrock", None)) as stub:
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
    assert result.model_ids == ["us.vendor.model:1", "in.vendor.model:3", "global.vendor.model:2"]


@pytest.mark.parametrize("direct_fails", [False, True])
async def test_partial_failure_preserves_only_failed_enabled_categories(aws, direct_fails):
    p = provider(model_discovery={"geographic": True})
    p.served_models = [
        ServedModelMapping(served_model_name=name, model_entity_id=f"default/custom-{i}")
        for i, name in enumerate(["vendor.old", "us.vendor.old", "global.vendor.disabled"])
    ]
    with Stubber(aws.client("bedrock", None)) as stub:
        if direct_fails:
            stub.add_client_error("list_foundation_models", "AccessDeniedException", expected_params={})
            stub.add_response(
                "list_inference_profiles", {"inferenceProfileSummaries": []}, {"typeEquals": "SYSTEM_DEFINED"}
            )
        else:
            stub.add_response("list_foundation_models", {"modelSummaries": []}, {})
            stub.add_client_error(
                "list_inference_profiles", "AccessDeniedException", expected_params={"typeEquals": "SYSTEM_DEFINED"}
            )
        result = await discover_served_models(p, aws)
    retained = "vendor.old" if direct_fails else "us.vendor.old"
    assert result.model_ids == [retained]
    assert result.retained_models == {retained: f"default/custom-{0 if direct_fails else 1}"}
    assert result.diagnostics and result.auth_error and not result.failed


async def test_total_failure_has_explicit_snapshot_and_disabled_categories_are_removed(aws):
    p = provider()
    p.served_models = [ServedModelMapping(served_model_name="us.vendor.disabled", model_entity_id="default/old")]
    with Stubber(aws.client("bedrock", None)) as stub:
        stub.add_client_error("list_foundation_models", "AccessDeniedException", expected_params={})
        with pytest.raises(BedrockDiscoveryError) as error:
            await discover_served_models(p, aws)
    assert error.value.snapshot.failed
    assert error.value.snapshot.model_ids == []
    assert error.value.snapshot.auth_error
    p.backend_config = BedrockRuntimeBackendConfig(model_discovery={"direct": False})
    assert (await discover_served_models(p, aws)).model_ids == []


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


def test_provider_discovery_route_uses_catalog_not_inference_http(client, mock_proxy_client, model_cache, aws):
    info = model_cache.get_from_provider("default", "ollama")
    info.model_provider = provider()
    with Stubber(aws.client("bedrock", None)) as stub:
        stub.add_response("list_foundation_models", {"modelSummaries": [_foundation("vendor.model")]}, {})
        response = client.get("/v2/workspaces/default/provider/ollama/-/v1/models")
    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == "vendor.model"
    assert not response.json()["bedrock_discovery"]["failed"]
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
    with pytest.raises(ValueError, match="authenticated gateway"):
        accessor.get_inference_url_and_model(entity_id)


def test_provider_discovery_total_failure_returns_typed_snapshot(client, model_cache, aws):
    model_cache.get_from_provider("default", "ollama").model_provider = provider()
    with Stubber(aws.client("bedrock", None)) as stub:
        stub.add_client_error("list_foundation_models", "AccessDeniedException", expected_params={})
        response = client.get("/v2/workspaces/default/provider/ollama/-/v1/models")
    assert response.status_code == 424
    assert response.json()["bedrock_discovery"]["model_ids"] == []
    assert response.json()["bedrock_discovery"]["failed"]
    assert "AccessDeniedException" in response.json()["detail"]


async def test_missing_sdk_configuration_retains_previous_catalog(aws, monkeypatch):
    from botocore.exceptions import NoRegionError

    p = provider(endpoint_url="https://changed.example")
    p.served_models = [ServedModelMapping(served_model_name="vendor.old", model_entity_id="default/retained")]
    monkeypatch.setattr(aws, "client", lambda *args: (_ for _ in ()).throw(NoRegionError()))
    with pytest.raises(BedrockDiscoveryError) as error:
        await discover_served_models(p, aws)
    assert error.value.snapshot.model_ids == ["vendor.old"]
    assert "NoRegionError" in str(error.value)


async def test_later_page_failure_does_not_publish_partial_profile_fetch(aws):
    p = provider(model_discovery={"direct": False, "geographic": True})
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
    assert error.value.snapshot.model_ids == ["us.vendor.old"]
    assert not error.value.snapshot.auth_error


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
