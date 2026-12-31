# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import logging
import uuid
from typing import Annotated, Any

from aiohttp import ClientSession
from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, status
from fastapi.responses import JSONResponse
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.inference_middleware import InferenceAccessRequest
from nemo_helix_plugin.models.backends import GenericHTTPBackendConfig, ModelProviderBackendType
from nemo_helix_plugin.models.reasoning import REASONING_FIELD
from nhx.common.service.dependencies import get_nemo_client
from nhx.core.inference_gateway.api.authz import (
    PROVIDER_EXEC_PERMISSION,
    PROVIDER_READ_PERMISSION,
    enforce_delegated_workspace_access,
)
from nhx.core.inference_gateway.api.caller_context import context_headers, gateway_seal, refuse_router_keys
from nhx.core.inference_gateway.api.dependencies import (
    global_http_client,
    global_middleware_registry,
    global_model_cache,
)
from nhx.core.inference_gateway.api.errors import raise_unresolved_provider_secret
from nhx.core.inference_gateway.api.images import FILESET_URL_PREFIX, resolve_fileset_images
from nhx.core.inference_gateway.api.metrics import record_upstream_request
from nhx.core.inference_gateway.api.middleware_registry import MiddlewareRegistry, execute_access_checks
from nhx.core.inference_gateway.api.mock_provider import (
    handle_mock_request,
    is_mock_provider,
    is_mock_request,
)
from nhx.core.inference_gateway.api.model_cache import ModelCache, ModelProviderInfo
from nhx.core.inference_gateway.api.proxy import (
    PROXY_OPENAPI_EXTRA,
    UpstreamProviderContext,
    _dependency_failure_detail,
    _upstream_request_labels,
    fetch_proxy_response,
    proxy_request,
)
from nhx.core.inference_gateway.api.reasoning import reasoning_note_headers, translate_reasoning
from nhx.core.inference_gateway.api.request_metrics_middleware import RAW_PROVIDER_PASSTHROUGH
from nhx.core.inference_gateway.api.validation import validate_workspace_and_name
from nhx.core.inference_gateway.backends import bedrock_mantle
from nhx.core.inference_gateway.backends.bedrock_runtime import BedrockDiscoveryError, discover_served_models
from nhx.core.inference_gateway.backends.provider import aws_session, build_provider_request

logger = logging.getLogger(__name__)

router = APIRouter()

_REASONING_KEY = f'"{REASONING_FIELD}"'.encode()


@router.get(
    "/v2/workspaces/{workspace}/provider/{name}/ready",
    summary="Check Provider Readiness",
    response_description="Check if the gateway can route to a provider",
    operation_id="provider_ready",
    status_code=status.HTTP_200_OK,
)
async def provider_ready(
    workspace: str,
    name: str,
    model_cache: Annotated[ModelCache, Depends(global_model_cache)],
) -> dict:
    """
    Check if a model provider is registered in the gateway's cache.

    This is a lightweight endpoint that only checks the gateway's internal state,
    without making any requests to the actual provider backend. Use this to verify
    the gateway is ready to route requests to a provider after deployment.

    Returns:
        200 OK with provider info if the provider is registered
        404 Not Found if the provider is not yet in the gateway's cache
    """
    validate_workspace_and_name(workspace, name)
    await enforce_delegated_workspace_access(workspace, PROVIDER_READ_PERMISSION)
    logger.info(f"Provider ready check: {workspace}/{name}")

    model_info = model_cache.get_from_provider(workspace, name)
    if model_info is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Model provider not found for {workspace}/{name}")

    if model_info.model_provider.status != "READY":
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail=f"Provider not ready for {workspace}/{name}",
        )

    return {
        "ready": True,
        "provider": f"{workspace}/{name}",
        "host_url": model_info.model_provider.configured_endpoint_url,
    }


@router.get(
    "/v2/workspaces/{workspace}/provider/{name}/-/{trailing_uri:path}",
    summary="Provider Inference Proxy GET",
    response_description="Proxy GET request to provider inference endpoint",
    operation_id="provider_proxy_get",
    status_code=status.HTTP_200_OK,
)
@router.post(
    "/v2/workspaces/{workspace}/provider/{name}/-/{trailing_uri:path}",
    summary="Provider Inference Proxy POST",
    response_description="Proxy POST request to provider inference endpoint",
    operation_id="provider_proxy_post",
    status_code=status.HTTP_200_OK,
    openapi_extra=PROXY_OPENAPI_EXTRA,
)
@router.put(
    "/v2/workspaces/{workspace}/provider/{name}/-/{trailing_uri:path}",
    summary="Provider Inference Proxy PUT",
    response_description="Proxy PUT request to provider inference endpoint",
    operation_id="provider_proxy_put",
    status_code=status.HTTP_200_OK,
    openapi_extra=PROXY_OPENAPI_EXTRA,
)
@router.delete(
    "/v2/workspaces/{workspace}/provider/{name}/-/{trailing_uri:path}",
    summary="Provider Inference Proxy DELETE",
    response_description="Proxy DELETE request to provider inference endpoint",
    operation_id="provider_proxy_delete",
    status_code=status.HTTP_200_OK,
)
@router.patch(
    "/v2/workspaces/{workspace}/provider/{name}/-/{trailing_uri:path}",
    summary="Provider Inference Proxy PATCH",
    response_description="Proxy PATCH request to provider inference endpoint",
    operation_id="provider_proxy_patch",
    status_code=status.HTTP_200_OK,
    openapi_extra=PROXY_OPENAPI_EXTRA,
)
async def provider_proxy(
    request: Request,
    workspace: str,
    name: str,
    trailing_uri: Annotated[str, Path(examples=["v1/chat/completions"])],
    http_client: Annotated[ClientSession, Depends(global_http_client)],
    nemo_client: Annotated[AsyncNemoClient, Depends(get_nemo_client)],
    model_cache: Annotated[ModelCache, Depends(global_model_cache)],
    registry: Annotated[MiddlewareRegistry, Depends(global_middleware_registry)],
) -> Response:
    """
    Proxy requests to provider inference endpoints.
    """
    # Scope delegated (on-behalf-of) service-principal calls to the target
    # workspace before any routing — including the mock short-circuit — so a
    # delegated workload cannot reach a workspace its creator cannot.
    validate_workspace_and_name(workspace, name)
    await enforce_delegated_workspace_access(workspace, PROVIDER_EXEC_PERMISSION)

    # If mock mode enabled and request has explicit mock response, skip provider lookup
    if is_mock_request(request):
        return await handle_mock_request(request=request, trailing_uri=trailing_uri)

    refuse_router_keys(request.headers, model_cache.router_keys())
    await execute_access_checks(
        registry.plugins,
        InferenceAccessRequest(
            request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
            workspace=workspace,
            path=trailing_uri,
            method=request.method,
            headers=dict(request.headers),
            provider_name=name,
        ),
    )
    model_info = model_cache.get_from_provider(workspace, name)
    if model_info is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Model provider not found for {workspace}/{name}")

    # Cache refresh mutates model_info while body/fileset reads await; keep one request snapshot.
    provider = model_info.model_provider
    secret_value = model_info.current_secret_value
    connection = provider.connection_config
    if isinstance(connection, GenericHTTPBackendConfig) and connection.api_key_secret_name and not secret_value:
        raise_unresolved_provider_secret(workspace, name)

    # Check if this specific provider is a mock provider based on name prefix
    if is_mock_provider(name):
        return await handle_mock_request(
            request=request,
            trailing_uri=trailing_uri,
            default_extra_headers=provider.default_extra_headers,
        )

    if (
        provider.backend_type == ModelProviderBackendType.AWS_BEDROCK_RUNTIME
        and request.method == "GET"
        and trailing_uri.strip("/") == "v1/models"
    ):
        try:
            catalog = await discover_served_models(provider, aws_session)
        except BedrockDiscoveryError as exc:
            detail = (
                _dependency_failure_detail(exc.auth_status, str(exc), None) if exc.auth_status is not None else str(exc)
            )
            raise HTTPException(
                status.HTTP_424_FAILED_DEPENDENCY if exc.auth_error else status.HTTP_502_BAD_GATEWAY,
                detail=detail,
            ) from exc
        return JSONResponse(
            {
                "object": "list",
                "data": [{"id": model_id, "object": "model", "owned_by": "amazon-bedrock"} for model_id in catalog],
            }
        )

    if (
        provider.backend_type == ModelProviderBackendType.AWS_BEDROCK_MANTLE
        and request.method == "GET"
        and trailing_uri.strip("/") == "v1/models"
    ):
        prepared = await bedrock_mantle.build_discovery_request(request, provider, aws_session)
        upstream_context = UpstreamProviderContext(
            model_provider_name=name,
            provider_host_url=provider.configured_endpoint_url,
            workspace=workspace,
            purpose="discovering models",
        )
        # Transport failures are already counted by fetch_proxy_response. Finalize only
        # returned responses here, after catalog validation determines the client status.
        catalog_response, _, upstream_status = await fetch_proxy_response(
            http_client, prepared, upstream_context=upstream_context, allow_streaming=False
        )
        metric_labels = _upstream_request_labels(upstream_context)
        try:
            response = JSONResponse(bedrock_mantle.validate_catalog(catalog_response))
        except HTTPException as exc:
            record_upstream_request(metric_labels, upstream_status, exc.status_code)
            raise
        except Exception:
            record_upstream_request(metric_labels, upstream_status, 500)
            raise
        record_upstream_request(metric_labels, upstream_status, response.status_code)
        return response

    # The body is forwarded as sent, except that fileset image references are inlined and a unified
    # reasoning setting is translated, as on the model routes. Only bodies that mention one are parsed.
    body = None
    reasoning_notes: list[str] = []
    raw_body = await request.body() if request.method in ("POST", "PUT", "PATCH") else b""
    mentions_fileset = FILESET_URL_PREFIX.encode() in raw_body
    if mentions_fileset or _REASONING_KEY in raw_body:
        try:
            parsed = json.loads(raw_body)
        except json.JSONDecodeError:
            parsed = None  # Not JSON: forwarded unchanged.
        if isinstance(parsed, dict):
            if mentions_fileset:
                await resolve_fileset_images(parsed, workspace=workspace, request_nemo_client=nemo_client)
            reasoning_notes = _translate_provider_reasoning(parsed, trailing_uri, model_info, model_cache)
            body = parsed

    secret_value = model_info.current_secret_value
    if not model_info.matches_request(provider) or (
        isinstance(connection, GenericHTTPBackendConfig) and connection.api_key_secret_name and not secret_value
    ):
        raise_unresolved_provider_secret(workspace, name)
    next_request_info = await build_provider_request(
        request,
        provider,
        trailing_uri,
        body=body,
        secret_value=secret_value,
        context_headers=context_headers(provider, request.headers, gateway_seal()),
    )

    response = await proxy_request(
        http_client,
        next_request_info,
        upstream_context=UpstreamProviderContext(
            model_provider_name=name,
            provider_host_url=provider.configured_endpoint_url,
            workspace=workspace,
            purpose=f"proxying {trailing_uri!r}",
        ),
    )
    request.scope.setdefault("state", {})[RAW_PROVIDER_PASSTHROUGH] = True
    response.headers.update(reasoning_note_headers(reasoning_notes))
    return response


def _translate_provider_reasoning(
    body: dict[str, Any], trailing_uri: str, model_info: ModelProviderInfo, model_cache: ModelCache
) -> list[str]:
    provider = model_info.model_provider
    served_model_name = body.get("model")
    metadata = (
        model_cache.metadata_for_served_model(provider, served_model_name)
        if isinstance(served_model_name, str)
        else None
    )
    return translate_reasoning(
        body,
        trailing_uri,
        metadata,
        f"{provider.workspace}/{provider.name}:{served_model_name}",
        provider.default_extra_body,
        provider.host_url,
    )
