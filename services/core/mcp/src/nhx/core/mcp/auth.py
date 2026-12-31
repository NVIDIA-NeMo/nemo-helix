# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authentication for the MCP streamable-http transport.

The HTTP transport must not accept anonymous callers. Two modes:

- Per caller (``--per-caller-auth``): each caller sends their own platform credential. The platform
  checks it, and the tools call the platform with it, so the caller's own permissions apply.
- Shared token (deprecated): one bearer token from ``NHX_MCP_AUTH_TOKEN`` gates every request, and
  the tools act as the server.

The stdio transport is a local pipe to the parent process and is not affected.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os

from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.utilities.token_cache import TokenCache
from nemo_helix_plugin.auth.client import AsyncAuthenticationClient
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import AuthenticationError
from nhx.common.mcp.caller_client import as_caller

logger = logging.getLogger(__name__)

AUTH_TOKEN_ENV_VAR = "NHX_MCP_AUTH_TOKEN"
MIN_AUTH_TOKEN_LENGTH = 16

# Workload tokens belong to platform services, not to people using an MCP client
CALLER_TOKEN_KINDS = frozenset({"access_key", "oidc_access_token"})
# The platform re-checks the forwarded token on every call, so a stale hit only delays the 401 here
VERIFIED_TOKEN_CACHE_SECONDS = 30


class MCPAuthConfigError(ValueError):
    """The requested transport/auth combination is not allowed."""


class SharedBearerTokenVerifier(TokenVerifier):
    """Accept requests that present one preconfigured bearer token."""

    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token.encode()

    async def verify_token(self, token: str) -> AccessToken | None:
        if not hmac.compare_digest(token.encode(), self._token):
            return None
        return AccessToken(token=token, client_id="nemo-mcp-shared-token", scopes=[])


class PlatformTokenVerifier(TokenVerifier):
    """Accept a bearer token only if the platform authenticates it.

    The platform's ``/apis/auth/authenticate`` is the one place that validates every credential kind,
    including access key revocation. A platform outage raises, so clients see a 5xx and not a 401.
    """

    def __init__(self, platform_client: AsyncNemoClient) -> None:
        super().__init__()
        self._platform_client = platform_client
        self._cache = TokenCache(ttl_seconds=VERIFIED_TOKEN_CACHE_SECONDS)

    async def verify_token(self, token: str) -> AccessToken | None:
        is_cached, cached = self._cache.get(token)
        if is_cached:
            return cached
        auth_client = AsyncAuthenticationClient.from_client(as_caller(self._platform_client, token, retry=None))
        try:
            result = (await auth_client.authenticate_bearer_token_get()).data()
        except AuthenticationError:
            return None
        if result.token_kind not in CALLER_TOKEN_KINDS:
            logger.debug("Rejected a %s token: not a caller credential", result.token_kind)
            return None
        access_token = AccessToken(
            token=token,
            client_id=result.principal,
            scopes=[],
            subject=result.principal,
            claims={"token_kind": result.token_kind, "jti": result.jti},
        )
        self._cache.set(token, access_token)
        return access_token


def require_authorization_endpoint(platform_client: AsyncNemoClient) -> None:
    """Raise MCPAuthConfigError if the client cannot send ``Authorization`` to the platform (cleartext remote)."""
    runtime = platform_client.nemo_client_runtime
    url = platform_client.base_url
    try:
        runtime.require_authorization_endpoint(
            raw_url=url, resolved_url=runtime.resolve_url(url), purpose="Per-caller authentication"
        )
    except ValueError as e:
        raise MCPAuthConfigError(str(e)) from e


def is_loopback_host(host: str) -> bool:
    """Return True for ``localhost`` and loopback IP literals; other hostnames are not trusted."""
    host = host.lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.removeprefix("[").removesuffix("]")).is_loopback
    except ValueError:
        return False


def resolve_http_auth(host: str, *, allow_unauthenticated: bool) -> SharedBearerTokenVerifier | None:
    """Pick the auth provider for the HTTP transport, or refuse the combination.

    Returns a verifier when ``NHX_MCP_AUTH_TOKEN`` is set. Returns ``None`` only for
    an explicit ``allow_unauthenticated`` opt-in on a loopback host.
    """
    token = os.environ.get(AUTH_TOKEN_ENV_VAR, "")
    if token:
        if token != token.strip():
            raise MCPAuthConfigError(f"{AUTH_TOKEN_ENV_VAR} must not start or end with whitespace")
        # HTTP headers carry ASCII; any other character could never match a presented token
        if not (token.isascii() and token.isprintable()):
            raise MCPAuthConfigError(f"{AUTH_TOKEN_ENV_VAR} must contain only printable ASCII characters")
        if len(token) < MIN_AUTH_TOKEN_LENGTH:
            raise MCPAuthConfigError(f"{AUTH_TOKEN_ENV_VAR} must be at least {MIN_AUTH_TOKEN_LENGTH} characters")
        return SharedBearerTokenVerifier(token)
    if not allow_unauthenticated:
        raise MCPAuthConfigError(
            "The HTTP transport requires authentication: pass --per-caller-auth, "
            f"or set {AUTH_TOKEN_ENV_VAR} (deprecated), "
            "or pass --allow-unauthenticated for local debugging on a loopback host."
        )
    if not is_loopback_host(host):
        raise MCPAuthConfigError(f"--allow-unauthenticated is only permitted on a loopback host, not {host!r}.")
    return None
