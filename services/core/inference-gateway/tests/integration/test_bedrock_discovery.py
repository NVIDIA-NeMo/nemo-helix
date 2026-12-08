# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Synthetic Bedrock discovery through the gateway, reconciler, and entity database."""

import boto3
import pytest
from botocore.stub import Stubber
from nemo_helix_plugin.models.backends import BedrockRuntimeBackendConfig, ModelProviderBackendType
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.models.types import (
    CreateModelEntityRequest,
    CreateModelProviderRequest,
    ModelProviderStatus,
    ServedModelMapping,
    UpdateModelProviderStatusRequest,
)
from nhx.core.inference_gateway.api.dependencies import global_model_cache
from nhx.core.inference_gateway.api.model_cache import ModelProviderInfo
from nhx.core.inference_gateway.backends.aws import AWSBackendSession
from nhx.core.models.config import ControllerConfig
from nhx.core.models.controllers.context import ModelContext
from nhx.core.models.controllers.entity_cache import ModelEntityCache
from nhx.core.models.controllers.provider_reconciler import ModelProviderReconciler

pytestmark = pytest.mark.time_machine("2026-01-01T00:00:00Z", tick=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", ["AccessDeniedException", "ThrottlingException"])
@pytest.mark.parametrize("later_page", [False, True])
async def test_direct_success_profile_failure_preserves_database_catalog(
    test_clients, monkeypatch, error_code, later_page
):
    session = boto3.Session(
        aws_access_key_id="SYNTHETICKEY",
        aws_secret_access_key="synthetic-secret",
        region_name="us-west-2",
    )
    monkeypatch.setattr("nhx.core.inference_gateway.backends.aws.Session", lambda: session)
    aws = AWSBackendSession()
    monkeypatch.setattr("nhx.core.inference_gateway.api.v2.providers.aws_session", aws)
    models_client = AsyncModelsClient.from_client(test_clients.async_client)
    await models_client.create_provider(
        workspace="default",
        body=CreateModelProviderRequest(
            name="bedrock",
            backend_type=ModelProviderBackendType.AWS_BEDROCK_RUNTIME,
            backend_config=BedrockRuntimeBackendConfig(model_discovery={"geographic_profiles": True}),
            enabled_models=[],  # Must not prune even an empty allowlist until discovery succeeds.
        ),
    )
    previous = [
        ServedModelMapping(served_model_name="vendor.old", model_entity_id="default/custom-binding"),
        ServedModelMapping(served_model_name="global.vendor.disabled", model_entity_id="default/disabled"),
    ]
    for mapping in previous:
        await models_client.create_model(
            workspace="default",
            body=CreateModelEntityRequest(
                name=mapping.model_entity_id.split("/")[1], model_providers=["default/bedrock"]
            ),
        )
    provider = (
        await models_client.update_provider_status(
            workspace="default",
            name="bedrock",
            body=UpdateModelProviderStatusRequest(
                served_models=previous, status=ModelProviderStatus.READY, status_message="last successful refresh"
            ),
        )
    ).data()
    # The gateway cache is older than the database. Failure must not republish its empty mapping.
    global_model_cache().update_model_info(
        ModelProviderInfo(model_provider=provider.model_copy(update={"served_models": []}))
    )
    entity_cache = ModelEntityCache(test_clients.async_client, emit_heartbeat=lambda: None)
    await entity_cache.refresh()
    reconciler = ModelProviderReconciler(
        test_clients.async_client,
        ControllerConfig(provider_discovery_max_retries=0),
        entity_cache,
        emit_heartbeat=lambda: None,
    )
    ctx = ModelContext(model_provider=provider, model_deployment=None, model_deployment_config=None, model_entity=None)
    try:
        with Stubber(aws.client("bedrock", None)) as stub:
            stub.add_response(
                "list_foundation_models",
                {
                    "modelSummaries": [
                        {"modelId": "vendor.new", "modelArn": "arn:aws:bedrock:us-west-2::foundation-model/vendor.new"}
                    ]
                },
                {},
            )
            params = {"typeEquals": "SYSTEM_DEFINED"}
            if later_page:
                stub.add_response(
                    "list_inference_profiles", {"inferenceProfileSummaries": [], "nextToken": "next"}, params
                )
                params = {**params, "nextToken": "next"}
            stub.add_client_error(
                "list_inference_profiles",
                error_code,
                http_status_code=403 if error_code == "AccessDeniedException" else 429,
                expected_params=params,
            )
            await reconciler.reconcile_model_providers([ctx])
            await entity_cache.flush()
            stub.assert_no_pending_responses()
    finally:
        await aws.close()
    stored = (await models_client.get_provider(workspace="default", name="bedrock")).data()
    assert stored.served_models == previous
    assert ctx.served_models is None
    if error_code == "AccessDeniedException":
        assert stored.status == ModelProviderStatus.ERROR
        assert stored.status_message.startswith("Provider discovery failed (auth): ")
        assert "Bedrock geographic discovery failed (AccessDeniedException; HTTP 403)" in stored.status_message
    else:
        assert stored.status == ModelProviderStatus.READY
        assert stored.status_message == "last successful refresh"
        assert stored.updated_at == provider.updated_at
    entities = [model async for model in (await models_client.list_models(workspace="default")).items()]
    assert {model.name for model in entities} == {"custom-binding", "disabled"}
    assert all(model.model_providers == ["default/bedrock"] for model in entities)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "malformed", "auth", "missing", "transient"])
async def test_mantle_discovery_gateway_reconciler_database_contract(test_clients, monkeypatch, outcome):
    import json
    from unittest.mock import AsyncMock, Mock

    from multidict import CIMultiDict
    from nemo_helix_plugin.models.backends import BedrockMantleBackendConfig

    session = boto3.Session(
        aws_access_key_id="SYNTHETICKEY", aws_secret_access_key="synthetic-secret", region_name="us-west-2"
    )
    monkeypatch.setattr("nhx.core.inference_gateway.backends.aws.Session", lambda: session)
    aws = AWSBackendSession()
    monkeypatch.setattr("nhx.core.inference_gateway.api.v2.providers.aws_session", aws)
    response = Mock(
        status={"auth": 403, "missing": 404, "transient": 500}.get(outcome, 200),
        headers=CIMultiDict({"content-type": "application/json"}),
        closed=False,
    )
    catalog = {"object": "list", "data": [{"id": "vendor.new"}, {"id": "vendor.excluded"}]}
    if outcome == "malformed":
        catalog["data"].append({"id": ""})
    response.read = AsyncMock(return_value=json.dumps(catalog).encode())
    transport = Mock(request=AsyncMock(return_value=response))
    monkeypatch.setattr("nhx.core.inference_gateway.api.dependencies._HTTP_CLIENT", transport)
    models_client = AsyncModelsClient.from_client(test_clients.async_client)
    await models_client.create_provider(
        workspace="default",
        body=CreateModelProviderRequest(
            name="mantle",
            backend_type=ModelProviderBackendType.AWS_BEDROCK_MANTLE,
            backend_config=BedrockMantleBackendConfig(endpoint_url="https://private.example/openai/v1"),
            enabled_models=["vendor.new"],
        ),
    )
    previous = [ServedModelMapping(served_model_name="vendor.old", model_entity_id="default/custom-binding")]
    await models_client.create_model(
        workspace="default", body=CreateModelEntityRequest(name="custom-binding", model_providers=["default/mantle"])
    )
    provider = (
        await models_client.update_provider_status(
            workspace="default",
            name="mantle",
            body=UpdateModelProviderStatusRequest(served_models=previous, status=ModelProviderStatus.READY),
        )
    ).data()
    global_model_cache().update_model_info(ModelProviderInfo(model_provider=provider))
    entity_cache = ModelEntityCache(test_clients.async_client, emit_heartbeat=lambda: None)
    await entity_cache.refresh()
    reconciler = ModelProviderReconciler(
        test_clients.async_client,
        ControllerConfig(provider_discovery_max_retries=0),
        entity_cache,
        emit_heartbeat=lambda: None,
    )
    ctx = ModelContext(model_provider=provider, model_deployment=None, model_deployment_config=None, model_entity=None)
    try:
        await reconciler.reconcile_model_providers([ctx])
        await entity_cache.flush()
    finally:
        await aws.close()
    transport.request.assert_awaited_once()
    sent = transport.request.call_args.kwargs
    assert str(sent["url"]) == "https://private.example/v1/models"
    assert "/us-west-2/bedrock-mantle/aws4_request" in sent["headers"]["Authorization"]
    stored = (await models_client.get_provider(workspace="default", name="mantle")).data()
    entities = [model async for model in (await models_client.list_models(workspace="default")).items()]
    if outcome == "success":
        assert stored.served_models is not None
        assert [mapping.served_model_name for mapping in stored.served_models] == ["vendor.new"]
        assert stored.status == ModelProviderStatus.READY
        assert any(model.name == "vendor-new" for model in entities)
        assert all(model.name != "vendor-excluded" for model in entities)
    else:
        assert stored.served_models == previous and ctx.served_models is None
        assert {model.name for model in entities} == {"custom-binding"}
        assert stored.status == (ModelProviderStatus.ERROR if outcome == "auth" else ModelProviderStatus.READY)
        if outcome == "auth":
            assert "[nemo_upstream_status=403]" in stored.status_message
