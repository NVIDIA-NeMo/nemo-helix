# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Gateway-owned SDK lifecycle and SigV4 authentication."""

import asyncio
from threading import Lock
from urllib.parse import quote, urlencode

from boto3 import Session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import NoCredentialsError
from multidict import CIMultiDict
from nhx.core.inference_gateway.backends.request import NextRequestInfo
from yarl import URL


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
                    config=Config(connect_timeout=5, read_timeout=20, retries={"max_attempts": 2}),
                )
            return self._clients[key]

    async def runtime_endpoint(self, region: str | None) -> tuple[str, str]:
        client = await asyncio.to_thread(self.client, "bedrock-runtime", region)
        return client.meta.endpoint_url, client.meta.region_name

    async def sign(self, request: NextRequestInfo, region: str, service: str = "bedrock") -> NextRequestInfo:
        return await asyncio.to_thread(self._sign, request, region, service)

    def _sign(self, request: NextRequestInfo, region: str, service: str) -> NextRequestInfo:
        # Canonicalize exactly once, before signing. The transport uses encoded=True
        # and no separate params so aiohttp cannot re-encode signed path/query bytes.
        base_url = URL(request.url)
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
        )

    async def close(self) -> None:
        await asyncio.to_thread(self._close)

    def _close(self) -> None:
        with self._lock:
            for client in self._clients.values():
                client.close()
            self._clients.clear()
            self._session = None
