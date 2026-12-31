# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discovery endpoints for NeMo Helix configuration."""

import logging
from asyncio import gather
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlencode

from fastapi import APIRouter
from httpx import AsyncClient, HTTPError
from nhx.common.auth.discovery import (
    AuthDiscoveryResponse,
    ConfidentialOidcAdvertisedClient,
    OidcAdvertisedClient,
    OIDCDiscoveryResponse,
    PublicOidcAdvertisedClient,
)
from nhx.common.config import get_auth_config, get_platform_config
from nhx.common.config.base import OIDCClientProfile, OIDCPublicClientConfig
from nhx.core.auth.api.v2.workload_token_exchange import workload_token_endpoint_url

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Discovery"])


@dataclass(frozen=True)
class _IdpDiscoveryCacheEntry:
    fetched_at: float
    metadata: dict[str, object]


_idp_discovery_cache: dict[str, _IdpDiscoveryCacheEntry] = {}


async def _fetch_idp_discovery(issuer: str, cache_ttl: int) -> dict[str, object]:
    """Fetch provider metadata, falling back to cached metadata for the same issuer."""
    cached = _idp_discovery_cache.get(issuer)
    if cached is not None and cache_ttl > 0 and monotonic() - cached.fetched_at < cache_ttl:
        return cached.metadata

    try:
        async with AsyncClient() as client:
            response = await client.get(
                f"{issuer.rstrip('/')}/.well-known/openid-configuration",
                timeout=5.0,
            )
            if response.is_success:
                payload: object = response.json()
                if isinstance(payload, dict):
                    _idp_discovery_cache[issuer] = _IdpDiscoveryCacheEntry(fetched_at=monotonic(), metadata=payload)
                    return payload
    except (HTTPError, ValueError) as exc:
        logger.warning("Failed to fetch OIDC discovery for %s: %s", issuer, exc)

    cached = _idp_discovery_cache.get(issuer)
    if cached is not None:
        logger.info("Returning stale OIDC discovery for %s after fetch failure", issuer)
        return cached.metadata

    return {}


def _clear_idp_discovery_cache() -> None:
    """Reset the module-level IdP discovery cache (for testing)."""
    _idp_discovery_cache.clear()


@router.get(
    "/discovery",
    response_model=AuthDiscoveryResponse,
    summary="Discover auth configuration",
    description="""
Return authentication configuration for CLI/SDK discovery.

This endpoint is unauthenticated and returns the information clients
need to authenticate with this NeMo Helix deployment.

**Response fields:**

- `auth_enabled`: Whether authentication is enabled on this cluster
- `oidc`: OIDC configuration (only present when OIDC is enabled)
  - `issuer`: The OIDC issuer URL
  - `userinfo_endpoint`: UserInfo endpoint
  - `clients`: Configured public and confidential login clients. Each entry represents a selectable issuer and client pair. If present, exactly one is the default.
  - `token_exchange_client_id`: Public client ID for external OIDC token exchange
  - `token_exchange_endpoint`: Endpoint for external OIDC token exchange
  - `workload_token_exchange_enabled`: Whether SDK workload identity token exchange is enabled
  - `workload_client_id`: OAuth client ID to use for workload identity token exchange
  - `workload_token_endpoint`: Token endpoint to use only for workload identity token exchange
  - `workload_audience`: RFC 8693 audience for exchanged workload tokens
  - `workload_scope`: OAuth scopes for exchanged workload tokens
""",
)
async def get_auth_discovery_endpoint() -> AuthDiscoveryResponse:
    """FastAPI route wrapper for auth configuration discovery."""
    return await get_auth_discovery()


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _advertised_client(
    client: OIDCClientProfile,
    *,
    suffix: str,
    default: bool,
    discovery: dict[str, object],
    base_url: str,
    issuer: str,
) -> OidcAdvertisedClient:
    if not isinstance(client, OIDCPublicClientConfig):
        return ConfidentialOidcAdvertisedClient(
            client_id=client.client_id,
            issuer=issuer,
            default=default,
            authorization_start_endpoint=f"{base_url}/apis/auth/v2/authorize{suffix}",
            broker_token_endpoint=f"{base_url}/apis/auth/v2/token{suffix}",
            default_scopes=client.default_scopes,
            scope_prefix=client.scope_prefix,
        )
    if client.server_side_sessions:
        return PublicOidcAdvertisedClient(
            client_id=client.client_id,
            issuer=issuer,
            default=default,
            server_side_sessions=True,
            default_scopes=client.default_scopes,
            scope_prefix=client.scope_prefix,
            authorization_start_endpoint=f"{base_url}/apis/auth/v2/authorize{suffix}",
            broker_token_endpoint=f"{base_url}/apis/auth/v2/token{suffix}",
        )
    return PublicOidcAdvertisedClient(
        client_id=client.client_id,
        issuer=issuer,
        default=default,
        bearer_token_source=client.bearer_token_source,
        default_scopes=client.default_scopes,
        scope_prefix=client.scope_prefix,
        authorization_endpoint=client.authorization_endpoint
        or _optional_string(discovery.get("authorization_endpoint")),
        token_endpoint=client.token_endpoint or _optional_string(discovery.get("token_endpoint")),
        device_authorization_endpoint=client.device_authorization_endpoint
        or _optional_string(discovery.get("device_authorization_endpoint")),
        device_authorization_requires_device_id=client.device_authorization_requires_device_id,
        device_authorization_display_name=client.device_authorization_display_name,
        device_token_request_includes_scope=client.device_token_request_includes_scope,
    )


async def get_auth_discovery() -> AuthDiscoveryResponse:
    """Return auth configuration for CLI/SDK discovery.

    This endpoint is unauthenticated and returns the information
    clients need to authenticate with this NeMo Helix deployment.
    """
    config = get_auth_config()

    oidc_config = config.oidc
    oidc = None
    if oidc_config.enabled and oidc_config.issuer:
        login_clients = oidc_config.login_clients
        issuers = {oidc_config.issuer}
        issuers.update(
            issuer
            for (issuer, _), client in login_clients.items()
            if isinstance(client, OIDCPublicClientConfig)
            and not client.server_side_sessions
            and not all((client.authorization_endpoint, client.token_endpoint, client.device_authorization_endpoint))
        )
        discovery_issuers = tuple(issuers)
        documents = await gather(
            *(_fetch_idp_discovery(issuer, oidc_config.discovery_cache_ttl) for issuer in discovery_issuers)
        )
        discovery_by_issuer = dict(zip(discovery_issuers, documents, strict=True))

        base_url = get_platform_config().effective_advertised_base_url.rstrip("/")
        aliases = {client.client_id: alias for alias, client in oidc_config.client_aliases.items()}
        clients: list[OidcAdvertisedClient] = []
        for (issuer, client_id), client in login_clients.items():
            alias = aliases.get(client_id)
            if alias is None:
                suffix = "?" + urlencode({"client_id": client_id, "issuer": issuer})
            else:
                suffix = "?client=public" if alias == "public" else ""
            clients.append(
                _advertised_client(
                    client,
                    suffix=suffix,
                    default=not clients,
                    discovery=discovery_by_issuer.get(issuer, {}),
                    base_url=base_url,
                    issuer=issuer,
                )
            )
        workload = oidc_config.workload
        exchange_client_id = oidc_config.token_exchange_client_id if config.enabled else None

        oidc = OIDCDiscoveryResponse(
            issuer=oidc_config.issuer,
            userinfo_endpoint=oidc_config.userinfo_endpoint
            or _optional_string(discovery_by_issuer[oidc_config.issuer].get("userinfo_endpoint")),
            clients=clients,
            token_exchange_client_id=exchange_client_id,
            token_exchange_endpoint=workload_token_endpoint_url() if exchange_client_id is not None else None,
            workload_token_exchange_enabled=workload is not None,
            workload_client_id=workload.client_id if workload is not None else None,
            workload_token_endpoint=(workload.token_endpoint or workload_token_endpoint_url())
            if workload is not None
            else None,
            workload_audience=workload.audience if workload is not None else None,
            workload_scope=workload.scope if workload is not None else None,
        )

    return AuthDiscoveryResponse(
        auth_enabled=config.enabled,
        oidc=oidc,
    )
