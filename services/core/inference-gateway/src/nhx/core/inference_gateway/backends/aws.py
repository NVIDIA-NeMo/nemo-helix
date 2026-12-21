# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Gateway-owned SDK lifecycle and SigV4 authentication."""

import asyncio
import json
import re
from collections.abc import Mapping
from threading import Lock
from urllib.parse import quote, urlencode

from boto3 import Session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError, NoCredentialsError, NoRegionError
from botocore.utils import validate_region_name
from multidict import CIMultiDict
from nemo_helix_plugin.models.backends import ModelProviderBackendType
from nhx.core.inference_gateway.backends.request import NextRequestInfo
from yarl import URL

_SAFE_ERROR_CODES = frozenset(
    {
        "AccessDeniedException",
        "UnrecognizedClientException",
        "InvalidSignatureException",
        "ExpiredTokenException",
        "ThrottlingException",
        "ServiceUnavailableException",
        "InternalServerException",
        "ValidationException",
        "ResourceNotFoundException",
        "ModelErrorException",
        "ModelNotReadyException",
        "ModelTimeoutException",
        "ServiceQuotaExceededException",
        "IncompleteSignature",
        "InvalidClientTokenId",
        "SignatureDoesNotMatch",
    }
)
_REQUEST_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _error_diagnostics(code: object, request_id: object) -> str:
    parts = []
    if isinstance(code, str) and code in _SAFE_ERROR_CODES:
        parts.append(code)
    if isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id):
        parts.append(f"request ID {request_id}")
    return "; ".join(parts)


def sanitize_error_response(status: int, headers: Mapping[str, str], body: str) -> tuple[str, dict[str, str]]:
    """Only known error codes and UUID request IDs may cross the AWS error boundary."""
    headers = {key.lower(): value for key, value in headers.items()}
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    code = headers.get("x-amzn-errortype", "").split(":", 1)[0] or payload.get("__type", payload.get("code"))
    diagnostics = _error_diagnostics(code, headers.get("x-amzn-requestid", headers.get("x-amz-request-id")))
    detail = f"AWS backend returned HTTP {status}" + (f" ({diagnostics})" if diagnostics else "")
    retry_after = headers.get("retry-after", "")
    safe_headers = {"retry-after": retry_after} if re.fullmatch(r"[0-9]{1,10}", retry_after) else {}
    return detail, safe_headers


class MantleDefaultEndpointUnavailable(Exception):
    """No documented default hostname for the resolved AWS partition."""

    def __init__(self, region: str, partition: str) -> None:
        super().__init__(region, partition)
        self.region = region
        self.partition = partition


def sanitize_exception(exc: Exception) -> str:
    """Never expose SDK/transport messages, which can contain signed request headers."""
    if isinstance(exc, MantleDefaultEndpointUnavailable):
        return (
            f"Mantle has no default endpoint for region {exc.region} in partition {exc.partition}; "
            "configure backend_config.endpoint_url"
        )
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        metadata = exc.response.get("ResponseMetadata", {})
        diagnostics = _error_diagnostics(
            error.get("Code") if isinstance(error, dict) else None,
            metadata.get("RequestId") if isinstance(metadata, dict) else None,
        )
        status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
        if type(status) is int and 100 <= status <= 599:
            diagnostics += ("; " if diagnostics else "") + f"HTTP {status}"
        return diagnostics or "ClientError"
    return type(exc).__name__


class AWSBackendSession:
    """Lazy, reusable SDK session. SDK resolution/refresh and client creation stay off-loop.

    Boto3 sessions are not thread-safe. Serialize session access, including credential
    refresh, while SDK clients can run catalog calls independently after construction.
    No credentials or region are resolved until an AWS provider is actually used.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._session: Session | None = None
        self._clients: dict[tuple[str, str | None], BaseClient] = {}

    def _get_session(self) -> Session:
        if self._session is None:
            self._session = Session()
        return self._session

    def client(self, service: str, region: str | None) -> BaseClient:
        """Called from worker threads only. Custom inference URLs never affect discovery."""
        with self._lock:
            key = (service, region)
            if key not in self._clients:
                self._clients[key] = self._get_session().client(
                    service,
                    region_name=region,
                    config=Config(
                        connect_timeout=5,
                        read_timeout=20,
                        retries={"max_attempts": 2},
                        # Botocore supports this option; the installed botocore-stubs signature omits it.
                        ignore_configured_endpoint_urls=True,  # ty: ignore[unknown-argument]
                    ),
                )
            return self._clients[key]

    async def runtime_endpoint(self, region: str | None) -> tuple[str, str]:
        client = await asyncio.to_thread(self.client, "bedrock-runtime", region)
        return client.meta.endpoint_url, client.meta.region_name

    async def mantle_endpoint(self, region: str | None, endpoint_url: str | None = None) -> tuple[str, str]:
        return await asyncio.to_thread(self._mantle_endpoint, region, endpoint_url)

    def _mantle_endpoint(self, region: str | None, endpoint_url: str | None) -> tuple[str, str]:
        # Mantle has no botocore service model. Resolve region/partition through the SDK,
        # but never consult ambient endpoint overrides or invent partition DNS suffixes.
        with self._lock:
            session = self._get_session()
            region = region or session.region_name
            if not region:
                raise NoRegionError()
            validate_region_name(region)
            if endpoint_url:
                return endpoint_url, region
            # AWS documents this origin for commercial and GovCloud regions:
            # https://docs.aws.amazon.com/bedrock/latest/userguide/endpoints.html
            # https://docs.aws.amazon.com/bedrock/latest/userguide/endpoints-region-availability.html
            partition = session.get_partition_for_region(region)
            if partition not in ("aws", "aws-us-gov"):
                raise MantleDefaultEndpointUnavailable(region, partition)
            return f"https://bedrock-mantle.{region}.api.aws", region

    async def sign(self, request: NextRequestInfo, region: str, service: str = "bedrock") -> NextRequestInfo:
        return await asyncio.to_thread(self._sign, request, region, service)

    def _sign(self, request: NextRequestInfo, region: str, service: str) -> NextRequestInfo:
        # Canonicalize exactly once, before signing. The transport uses encoded=True
        # and no separate params so aiohttp cannot re-encode signed path/query bytes.
        base_url = URL(request.url, encoded=True)
        parameters = list(base_url.query.items())
        parameters.extend(
            request.query_params.items() if isinstance(request.query_params, dict) else request.query_params
        )
        query = urlencode(parameters, quote_via=quote, safe="~")
        url = URL(str(base_url.with_query(None)) + (f"?{query}" if query else ""), encoded=True)
        headers = CIMultiDict(request.headers)
        for name in list(headers):
            if name.lower() in {
                "authorization",
                "host",
                "x-amz-date",
                "x-amz-security-token",
                "x-amz-content-sha256",
                "x-api-key",
                "cookie",
                "transfer-encoding",
                "connection",
                "content-length",
                "x-nemo-caller-context",
            }:
                headers.popall(name, None)
        if url.host_port_subcomponent is None:
            raise ValueError("AWS request URL must have a host")
        headers["Host"] = url.host_port_subcomponent
        headers["Content-Length"] = str(len(request.body or b""))
        if request.body is not None and "Content-Type" not in headers:
            headers["Content-Type"] = "application/json"
        aws_request = AWSRequest(method=request.method, url=str(url), data=request.body, headers=dict(headers))
        with self._lock:
            credentials = self._get_session().get_credentials()
            if credentials is None:
                raise NoCredentialsError()
            # Freezing refreshes temporary credentials via the SDK (IRSA, profiles, etc.).
            SigV4Auth(credentials.get_frozen_credentials(), service, region).add_auth(aws_request)
        return NextRequestInfo(
            url=str(url),
            method=request.method,
            headers=CIMultiDict(aws_request.headers),
            body=request.body,
            query_params={},
            signed=True,
            backend_type=(
                ModelProviderBackendType.AWS_BEDROCK_MANTLE
                if service == "bedrock-mantle"
                else ModelProviderBackendType.AWS_BEDROCK_RUNTIME
            ),
        )

    async def close(self) -> None:
        await asyncio.to_thread(self._close)

    def _close(self) -> None:
        with self._lock:
            for client in self._clients.values():
                client.close()
            self._clients.clear()
            self._session = None
