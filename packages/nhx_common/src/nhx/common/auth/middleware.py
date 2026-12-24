# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authorization middleware for NeMo Helix services."""

import logging
import re
from collections.abc import Awaitable, Mapping
from typing import Any, Callable, NamedTuple, Optional

import httpx
from fastapi import HTTPException, Request, Response
from nemo_helix_plugin.client.errors import NemoClientError, NotFoundError
from nhx.common.config import AuthConfig, get_auth_config
from nhx.common.observability.context import get_app_ctx
from nhx.common.platform_endpoint import parse_platform_endpoint
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

from .access_key_lifecycle import (
    AccessKeyLifecycleAuthenticator,
    AccessKeyLifecycleUnavailableError,
)
from .bearer import MalformedBearerTokenError, parse_bearer_authorization_header
from .client import AuthClient, AuthorizationResult
from .dependencies import auth_client_context
from .exceptions import InvalidPrincipalHeader, InvalidScopeFormatError
from .headers import TRUSTED_IDENTITY_HEADERS
from .models import Principal
from .permissions import ALL_WORKSPACES
from .principal_identifier import InvalidPrincipalIdentifier, is_service_principal, parse_principal_identifier
from .target import match_authorization_target, match_workspace_scoped_route
from .token_resolver import ExtraBearerTokenResolver, ResolvedBearerToken, ResolvedTokenKind, resolve_bearer_token
from .workload_tokens import resolve_workload_access_token, resolve_workload_subject_token

logger = logging.getLogger(__name__)


class PrincipalExtractionError(RuntimeError):
    """Raised when principal extraction returns an impossible success state."""


_ENTITY_WORKSPACE_PREFIX = "/apis/entities/v2/workspaces/"
_ENTITY_ROUTE = re.compile(
    rf"{_ENTITY_WORKSPACE_PREFIX}(?P<workspace>[A-Za-z0-9@.+_-]+)/entities/[^/]+(?P<item>/[^/]+)?/?"
)
# Keyed by (HTTP method, whether the path names a single entity). Collection paths
# (/entities/<type>) create or list; item paths (/entities/<type>/<name>) read, update or delete.
_ENTITY_ACTIONS = {
    ("POST", False): "create",
    ("GET", False): "list",
    ("GET", True): "read",
    ("PUT", True): "update",
    ("DELETE", True): "delete",
}


def _forbidden_detail(method: str, path: str) -> str:
    """Return the 403 detail for a PDP denial.

    Generic entities routes name the denied action and workspace so end users see the same detail
    as the entities handler gives delegated callers. Both come from the request the caller sent,
    so nothing about the denied workspace is disclosed. Every other route keeps the bare detail.
    """
    match = _ENTITY_ROUTE.fullmatch(path)
    action = _ENTITY_ACTIONS.get((method.upper(), bool(match and match["item"]))) if match else None
    if match is None or action is None:
        return "Forbidden"
    if match["workspace"] == ALL_WORKSPACES:
        return f"Not allowed to {action} entities in the requested workspace."
    return f"Not allowed to {action} entities in workspace '{match['workspace']}'"


def _require_principal(principal: Principal | None) -> Principal:
    """Return a principal from a successful extraction result or fail loudly."""
    if principal is None:
        raise PrincipalExtractionError("principal extraction succeeded without returning a principal")
    return principal


def _describe_pdp_failure(exc: BaseException) -> str:
    """Best-effort description for PDP client errors (handles empty str(exc))."""
    msg = str(exc).strip()
    if msg:
        return f"{type(exc).__name__}: {msg}"
    parts = [f"{type(exc).__name__} (empty message)"]
    if exc.__cause__ is not None:
        parts.append(f"cause={type(exc.__cause__).__name__}: {exc.__cause__}")
    if isinstance(exc, httpx.RequestError):
        req = getattr(exc, "request", None)
        if req is not None:
            parts.append(f"request={req.method} {req.url}")
    parts.append(f"repr={exc!r}")
    return "; ".join(parts)


def _embedded_pdp_base_url_hint(config: AuthConfig) -> str:
    """Explain common misconfiguration when embedded PDP cannot be reached."""
    if config.policy_decision_point_provider != "embedded":
        return ""
    base = (config.policy_decision_point_base_url or "").strip()
    return (
        " For embedded PDP, auth.policy_decision_point_base_url must be the typed endpoint where "
        "this process serves /apis/auth (same as platform base_url / NHX_BASE_URL; HTTP(S) or unix://). "
        f"Absolute PDP URLs ignore the injected ASGI client base_url. Current auth.policy_decision_point_base_url={base!r}."
    )


def _dedupe_non_empty(values: list[str | None]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value is None:
            continue
        stripped = value.strip()
        if stripped and stripped not in result:
            result.append(stripped)
    return result


def _service_identity_descriptor(principal_id: str) -> dict[str, Any] | None:
    principal_id = principal_id.strip()
    if not principal_id:
        return None
    parsed = parse_principal_identifier(principal_id, validate=False)
    if not parsed.is_service_principal():
        return None
    service_name = parsed.service_name
    if service_name is None:
        raise InvalidPrincipalIdentifier("service principal is missing a service name")
    return {
        "kind": "service_principal",
        "issuer": "nemo:service",
        "subject": service_name,
        "subject_claim": "service",
        "account_type": "service",
        "display_name": service_name,
        "authz_aliases": [principal_id],
    }


def _trusted_header_identity_descriptor(principal: Principal) -> dict[str, Any] | None:
    service_descriptor = _service_identity_descriptor(principal.id)
    if service_descriptor is not None:
        return service_descriptor
    if not principal.id:
        return None
    return {
        "kind": "trusted_header",
        "issuer": "nemo:trusted-header",
        "subject": principal.id,
        "subject_claim": "x-nhx-principal-id",
        "account_type": "user",
        "display_name": principal.email or principal.id,
        "primary_email": principal.email,
        "authz_aliases": _dedupe_non_empty([principal.id, principal.email]),
    }


def _identity_resolution_from_principal_headers(principal: Principal) -> dict[str, Any] | None:
    descriptor = _trusted_header_identity_descriptor(principal)
    if descriptor is None:
        return None
    resolution: dict[str, Any] = {"principal": descriptor}
    if principal.on_behalf_of:
        obo = Principal(
            id=principal.on_behalf_of,
            email=principal.on_behalf_of_email,
            groups=list(principal.on_behalf_of_groups or []),
        )
        obo_descriptor = _trusted_header_identity_descriptor(obo)
        if obo_descriptor is not None:
            resolution["on_behalf_of"] = obo_descriptor
    return resolution


def _issuer_from_claims(resolved: ResolvedBearerToken, config: AuthConfig) -> str:
    issuer = resolved.claims.raw_claims.get("iss")
    if isinstance(issuer, str) and issuer.strip():
        return issuer.strip()
    if (
        resolved.token_kind in (ResolvedTokenKind.OIDC_ACCESS_TOKEN, ResolvedTokenKind.WORKLOAD_SUBJECT_TOKEN)
        and config.oidc.issuer
    ):
        return config.oidc.issuer
    return f"nemo:{resolved.token_kind}"


def _token_subject_claim(resolved: ResolvedBearerToken, config: AuthConfig) -> str:
    if resolved.token_kind in (ResolvedTokenKind.OIDC_ACCESS_TOKEN, ResolvedTokenKind.WORKLOAD_SUBJECT_TOKEN):
        return config.oidc.subject_claim
    return "sub"


def _identity_resolution_from_resolved_token(resolved: ResolvedBearerToken, config: AuthConfig) -> dict[str, Any]:
    principal = resolved.principal
    service_descriptor = _service_identity_descriptor(principal.id)
    if service_descriptor is not None:
        descriptor = service_descriptor
    else:
        descriptor = {
            "kind": resolved.token_kind,
            "issuer": _issuer_from_claims(resolved, config),
            "subject": principal.id,
            "subject_claim": "act.sub" if resolved.claims.actor is not None else _token_subject_claim(resolved, config),
            "account_type": "user",
            "display_name": principal.email or principal.id,
            "primary_email": principal.email,
            "authz_aliases": _dedupe_non_empty([principal.id, principal.email]),
            "claims_snapshot": {},
        }

    resolution: dict[str, Any] = {"principal": descriptor}
    if principal.on_behalf_of:
        resolution["on_behalf_of"] = {
            "kind": resolved.token_kind,
            "issuer": _issuer_from_claims(resolved, config),
            "subject": principal.on_behalf_of,
            "subject_claim": _token_subject_claim(resolved, config),
            "account_type": "user",
            "display_name": principal.on_behalf_of_email or principal.on_behalf_of,
            "primary_email": principal.on_behalf_of_email,
            "authz_aliases": _dedupe_non_empty(
                [principal.on_behalf_of, principal.on_behalf_of_email, *principal.on_behalf_of_authz_aliases]
            ),
            "claims_snapshot": {},
        }
    return resolution


class AuthMiddlewareExcludedRoute(NamedTuple):
    path: str
    include_subpaths: bool = False

    def matches(self, request_path: str) -> bool:
        return request_path == self.path or (self.include_subpaths and request_path.startswith(f"{self.path}/"))


# Endpoints handled outside this middleware's normal authn/authz flow.
AUTH_MIDDLEWARE_EXCLUDED_ROUTES = (
    AuthMiddlewareExcludedRoute("/status"),
    AuthMiddlewareExcludedRoute("/cluster-info"),
    AuthMiddlewareExcludedRoute("/health/live"),
    AuthMiddlewareExcludedRoute("/health/ready"),
    AuthMiddlewareExcludedRoute("/metrics"),
    AuthMiddlewareExcludedRoute("/apis/auth/discovery"),  # Discovery endpoint for CLI/SDK
    AuthMiddlewareExcludedRoute("/apis/auth/v2/login"),
    AuthMiddlewareExcludedRoute("/apis/auth/v2/login/callback"),
    AuthMiddlewareExcludedRoute("/apis/auth/v2/logout"),
    AuthMiddlewareExcludedRoute("/apis/auth/v2/session"),
    AuthMiddlewareExcludedRoute("/apis/auth/v2/authorize", include_subpaths=True),
    AuthMiddlewareExcludedRoute("/apis/auth/v2/token"),
    AuthMiddlewareExcludedRoute("/apis/auth/authenticate"),  # Direct bearer-token validation JSON API
    AuthMiddlewareExcludedRoute("/apis/auth/ext-authz", include_subpaths=True),  # Envoy callout
    AuthMiddlewareExcludedRoute("/apis/auth/plugin-jwks"),  # Public verification key, not a credential endpoint
    AuthMiddlewareExcludedRoute("/apis/auth/jwks"),  # NeMo-minted bearer-token signing keys
    AuthMiddlewareExcludedRoute("/apis/auth/token"),  # Workload token exchange validates the subject token itself
    AuthMiddlewareExcludedRoute("/studio", include_subpaths=True),  # Studio UI static files
    AuthMiddlewareExcludedRoute("/plugin-ui", include_subpaths=True),  # Studio plugin bundles
)

# GET requests to these paths bypass authentication (e.g. / -> /studio redirect).
PUBLIC_GET_PATHS = {
    "/",
    "/docs",  # Interactive API documentation
    "/openapi.json",  # OpenAPI schema consumed by the documentation UI and client generators
    "/apis/plugins",  # Studio plugin manifest — fetched by the SPA before login completes
}


#: Model clients on these routes may send their key as ``x-api-key`` (Anthropic's convention) instead of a bearer
#: token. The gateway never forwards either header upstream.
API_KEY_HEADER_PATH_PREFIXES = ("/apis/inference-gateway/",)


def request_bearer_token(path: str, headers: Mapping[str, str]) -> str | None:
    """The bearer token a request carries: ``Authorization: Bearer``, else ``x-api-key`` on a model route.

    Raises:
        MalformedBearerTokenError: The ``Authorization`` header uses Bearer but is malformed.
    """
    token = parse_bearer_authorization_header(headers.get("authorization"))
    if token is None and path.startswith(API_KEY_HEADER_PATH_PREFIXES):
        token = headers.get("x-api-key", "").strip() or None
    return token


def is_auth_middleware_excluded_path(path: str) -> bool:
    return any(route.matches(path) for route in AUTH_MIDDLEWARE_EXCLUDED_ROUTES)


class AuthorizationMiddleware(BaseHTTPMiddleware):
    """Middleware to enforce authorization for all endpoints.

    This middleware:
    1. Intercepts requests to all endpoints
    2. Checks authorization with policy decision point endpoint
    3. Creates a Principal object from headers
    4. Sets up auth_client_context for dependency injection via get_auth_client()

    Configuration is read from the shared AuthConfig (auth: key in config.yaml).

    Usage:
        Services access the principal via AuthClient dependency:
        ```python
        @router.get("/example")
        async def example(auth_client: AuthClient = Depends(get_auth_client)):
            principal = auth_client.principal
        ```
    """

    def __init__(
        self,
        app: ASGIApp,
        service_name: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        access_key_lifecycle_http_client: Optional[httpx.AsyncClient] = None,
        session_bearer: Callable[[Request], Awaitable[str | None]] | None = None,
    ):
        """Initialize the authorization middleware.

        Args:
            app: The FastAPI/Starlette application.
            service_name: Name of this service (used for logging). Default: None.
            http_client: Optional HTTP client for PDP calls. If not provided,
                        one will be created lazily on first use. This is used for
                        testing with ASGI transport - see architecture/docs/http-client-injection.md.
            access_key_lifecycle_http_client: Optional HTTP client for access-key
                        lifecycle calls. If not provided, a client using the platform
                        endpoint transport is created lazily.
        """
        super().__init__(app)
        self.session_bearer = session_bearer
        self.config: AuthConfig = get_auth_config()
        self.service_name = service_name
        self._client: Optional[httpx.AsyncClient] = http_client
        self._access_key_lifecycle = AccessKeyLifecycleAuthenticator(
            self.config,
            http_client=access_key_lifecycle_http_client,
        )
        self._jwt_validator: Optional[Any] = None

        if self.config.allow_unsigned_jwt:
            logger.warning(
                "auth.allow_unsigned_jwt is enabled. Unsigned JWTs (`alg=none`) are accepted; use only for local/testing."
            )

    @staticmethod
    def _principal_from_headers(headers_dict: dict) -> tuple[Principal, None] | tuple[None, JSONResponse]:
        """Extract and validate a Principal from request headers.

        Returns (principal, None) on success or (None, error_response) on validation failure.
        """
        try:
            principal = Principal.from_headers(headers_dict) or Principal()
        except InvalidPrincipalHeader as e:
            logger.warning("Invalid principal header: %s", e)
            return None, JSONResponse(status_code=400, content={"detail": str(e)})
        return principal, None

    def _get_jwt_validator(self) -> Optional[Any]:
        """Get JWT validator if OIDC is configured or unsigned JWTs are allowed."""
        if not self.config.oidc.enabled and not self.config.allow_unsigned_jwt:
            return None
        if self._jwt_validator is None:
            from .jwt import JWTValidator

            self._jwt_validator = JWTValidator(self.config)
        return self._jwt_validator

    def _get_client(self, request: Request) -> httpx.AsyncClient:
        """Get or create the HTTP client for PDP calls.

        Uses lazy initialization to avoid creating connections until needed.
        The client is reused across requests for connection pooling.

        Args:
            request: The current request (unused, kept for potential future use)

        Returns:
            An async HTTP client configured with auth.policy_decision_point_request_timeout_seconds
        """
        if self._client is None:
            endpoint = parse_platform_endpoint(self.config.policy_decision_point_base_url)
            self._client = endpoint.async_http_client(timeout=self.config.policy_decision_point_request_timeout_seconds)
        return self._client

    def _update_auth_context(self, principal: Principal) -> None:
        """Update the observability AuthContext with principal info.

        This is called after extracting principal info from Bearer tokens
        to ensure logging and tracing include the authenticated user info.
        """
        app_ctx = get_app_ctx()
        if app_ctx is not None and app_ctx.auth_ctx is not None:
            auth_ctx = app_ctx.auth_ctx
            auth_ctx.principal_id = principal.id
            auth_ctx.account_id = principal.account_id
            auth_ctx.email = principal.email
            auth_ctx.groups = ",".join(principal.groups) if principal.groups else None
            auth_ctx.authz_aliases = ",".join(principal.authz_aliases) if principal.authz_aliases else None
            auth_ctx.on_behalf_of = principal.on_behalf_of
            auth_ctx.on_behalf_of_groups = (
                ",".join(principal.on_behalf_of_groups) if principal.on_behalf_of_groups else None
            )
            auth_ctx.on_behalf_of_email = principal.on_behalf_of_email
            auth_ctx.on_behalf_of_account_id = principal.on_behalf_of_account_id
            auth_ctx.on_behalf_of_authz_aliases = (
                ",".join(principal.on_behalf_of_authz_aliases) if principal.on_behalf_of_authz_aliases else None
            )
            # Invalidate the cached_property so updated values are used in logs
            if "_fields" in auth_ctx.__dict__:
                del auth_ctx.__dict__["_fields"]

    def _reject_trusted_headers_in_token_exchange_mode(self, headers_dict: dict[str, str]) -> JSONResponse | None:
        if not (self.config.enabled and self.config.oidc.workload is not None):
            return None
        blocked_headers = sorted(header for header in TRUSTED_IDENTITY_HEADERS if header in headers_dict)
        if not blocked_headers:
            return None
        logger.warning("Rejecting trusted identity headers in workload token-exchange mode")
        return JSONResponse(
            status_code=400,
            content={"detail": "Trusted identity headers are not accepted when workload token exchange is enabled"},
        )

    async def _call_next_with_auth_client(
        self, request: Request, call_next: Callable, auth_client: AuthClient
    ) -> Response:
        """Call downstream handler with auth context set."""
        context_token = auth_client_context.set(auth_client)
        try:
            return await call_next(request)
        finally:
            auth_client_context.reset(context_token)

    async def _call_pdp(
        self,
        auth_client: AuthClient,
        request: Request,
        scopes: list[str] | None,
        *,
        anonymous_denial_is_401: bool,
    ) -> Response | None:
        """Call PDP and return an error response, or None when authorized."""
        try:
            path = request.scope["path"]
            target = None
            # Entity Store writes are the only routes that provide a mutation target.
            if path.startswith(_ENTITY_WORKSPACE_PREFIX) and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
                target = match_authorization_target(request)
            result = await auth_client.authorize_request(
                method=request.method,
                path=path,
                scopes=scopes,
                http_client=auth_client.http_client,
                target=target,
            )
        except httpx.ConnectError as e:
            logger.error(
                "Cannot connect to PDP at %s: %s (service: %s)%s",
                self.config.auth_url,
                _describe_pdp_failure(e),
                self.service_name or "unknown",
                _embedded_pdp_base_url_hint(self.config),
            )
            return JSONResponse(
                status_code=503,
                content={"detail": "Authorization service unavailable"},
            )
        except httpx.TimeoutException as e:
            logger.error(
                "PDP timeout at %s: %s (service: %s)",
                self.config.auth_url,
                _describe_pdp_failure(e),
                self.service_name or "unknown",
            )
            return JSONResponse(
                status_code=504,
                content={"detail": "Authorization service timeout"},
            )
        except httpx.HTTPStatusError as e:
            logger.error(
                "PDP error response from %s: HTTP %s (service: %s) body=%r",
                self.config.auth_url,
                e.response.status_code,
                self.service_name or "unknown",
                (e.response.text or "")[:500],
            )
            return JSONResponse(
                status_code=502,
                content={"detail": "Authorization service error"},
            )
        except InvalidScopeFormatError as e:
            logger.warning(
                "Invalid OAuth scope format (service: %s): %s",
                self.service_name or "unknown",
                str(e),
            )
            return JSONResponse(
                status_code=400,
                content={"detail": str(e)},
            )
        except Exception as e:
            logger.exception(
                "Unexpected error during authorization (service: %s): %s",
                self.service_name or "unknown",
                _describe_pdp_failure(e),
            )
            return JSONResponse(
                status_code=500,
                content={"detail": "Internal authorization error"},
            )

        if result.allowed:
            if isinstance(result, AuthorizationResult):
                auth_client.principal = result.apply_to_principal(auth_client.principal)
                self._update_auth_context(auth_client.principal)
            return None

        principal_id = auth_client.principal.id
        status_code = 401 if anonymous_denial_is_401 and not principal_id else 403
        logger.warning(
            "Authorization denied for %s %s (principal: %s, service: %s, reason: %s)",
            request.method,
            request.url.path,
            principal_id or "anonymous",
            self.service_name or "unknown",
            result.reason,
        )
        detail = "Unauthorized" if status_code == 401 else _forbidden_detail(request.method, request.url.path)
        return JSONResponse(status_code=status_code, content={"detail": detail})

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Main entry point - routes requests through the appropriate authorization flow.

        The authorization decision follows this priority order:

        1. Middleware-excluded endpoints (/health, /apis/auth, Studio assets, etc.) - always allowed, no auth
        2. Auth disabled (config.enabled=false) - allow all, extract principal
        3. Auth enabled - call PDP for authorization decision

        In all cases where the request proceeds, this method sets up auth_client_context
        for dependency injection via get_auth_client().

        Args:
            request: The incoming HTTP request
            call_next: The next middleware/handler in the chain

        Returns:
            The response, either from downstream handlers or an error response
        """
        path = request.url.path

        if is_auth_middleware_excluded_path(path):
            return await call_next(request)

        if request.method in ("GET", "HEAD") and path in PUBLIC_GET_PATHS:
            return await call_next(request)

        headers_dict = dict(request.headers)
        if error_response := self._reject_trusted_headers_in_token_exchange_mode(headers_dict):
            return error_response

        # PDP HTTP entrypoints: only service principals may call them, and the middleware
        # must not recurse into authorize_request for these paths (AuthClient uses
        # a service credential; see AuthClient._pdp_request_headers).
        if path.startswith("/apis/auth/v2/authz/"):
            principal_id = headers_dict.get("x-nhx-principal-id", "")
            if is_service_principal(principal_id):
                return await self._handle_service_principal_request(request, call_next, headers_dict)
            try:
                bearer_token = parse_bearer_authorization_header(headers_dict.get("authorization"))
            except MalformedBearerTokenError:
                return JSONResponse(status_code=401, content={"detail": "Invalid bearer token"})
            if bearer_token is not None:
                resolved = await resolve_workload_access_token(self.config, bearer_token)
                if resolved is not None and is_service_principal(resolved.principal.id):
                    return await self._handle_service_bearer_pdp_request(request, call_next, resolved)
            status_code = 401 if not principal_id else 403
            return JSONResponse(
                status_code=status_code,
                content={"detail": "Unauthorized" if status_code == 401 else "Forbidden"},
            )

        # HF-compatible endpoints: huggingface-hub clients authenticate with a Bearer token (HF_TOKEN).
        if path.startswith("/apis/files/v2/hf/"):
            return await self._handle_hf_compatible_request(request, call_next, headers_dict)

        # X-NHX-Principal-* headers (includes service principals — evaluated by PDP)
        if headers_dict.get("x-nhx-principal-id"):
            return await self._handle_principal_headers_request(request, call_next, headers_dict)

        # Skip authorization if auth is disabled, but still extract principal
        if not self.config.enabled:
            return await self._handle_auth_disabled_request(request, call_next)

        # Try to extract principal from the bearer token (native OIDC or unsigned JWT)
        try:
            bearer_token = request_bearer_token(path, headers_dict)
        except MalformedBearerTokenError:
            return JSONResponse(status_code=401, content={"detail": "Invalid bearer token"})
        # Only protected API routes can use a browser session. Never retry an explicit
        # credential as a session, including malformed/unsupported authorization schemes.
        if (
            self.session_bearer is not None
            and path.startswith("/apis/")
            and "authorization" not in headers_dict
            and "x-api-key" not in headers_dict
        ):
            try:
                bearer_token = await self.session_bearer(request)
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        if bearer_token is not None:
            return await self._handle_bearer_token_request(request, call_next, bearer_token)

        # Perform authorization check with auth endpoint (allows PDP to decide for anonymous access)
        return await self._handle_auth_check(request, call_next)

    async def _handle_hf_compatible_request(
        self, request: Request, call_next: Callable, headers_dict: dict
    ) -> Response:
        """Handle requests to HuggingFace-compatible endpoints.

        huggingface-hub clients can only send a Bearer token (HF_TOKEN). When auth is
        disabled, a bare "service:<name>" token is accepted as that service principal
        so local setups keep working. When auth is enabled the raw token string is
        never trusted as an identity: the request must carry a credential that
        verifies (workload access token, access key or OIDC JWT) or trusted principal
        headers set by an in-platform caller (the edge strips those from external
        traffic).

        Args:
            request: The incoming HTTP request
            call_next: The next middleware/handler in the chain
            headers_dict: Pre-extracted request headers dictionary

        Returns:
            Response from downstream handlers, or 401 if no valid credential was provided
        """
        try:
            bearer_token = parse_bearer_authorization_header(headers_dict.get("authorization"))
        except MalformedBearerTokenError:
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

        if not self.config.enabled:
            if bearer_token is not None and is_service_principal(bearer_token):
                headers_dict["x-nhx-principal-id"] = bearer_token
                return await self._handle_principal_headers_request(request, call_next, headers_dict)
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

        if headers_dict.get("x-nhx-principal-id"):
            return await self._handle_principal_headers_request(request, call_next, headers_dict)
        if bearer_token is not None:
            return await self._handle_bearer_token_request(request, call_next, bearer_token)

        return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

    async def _handle_service_principal_request(
        self, request: Request, call_next: Callable, headers_dict: dict
    ) -> Response:
        """Handle service-principal requests to PDP entrypoints only (`/apis/auth/v2/authz/`).

        These paths must not call `authorize_request`, which would POST to the same
        authz routes and recurse. All other routes use the PDP when `authorize_request` runs.

        Args:
            request: The incoming HTTP request
            call_next: The next middleware/handler in the chain
            headers_dict: Pre-extracted request headers dictionary

        Returns:
            The response from downstream handlers (always proceeds, never denies)
        """
        logger.debug(
            "PDP entrypoint request for %s %s (principal: %s)",
            request.method,
            request.url.path,
            headers_dict.get("x-nhx-principal-id"),
        )

        principal, error_response = self._principal_from_headers(headers_dict)
        if error_response is not None:
            return error_response
        principal = _require_principal(principal)
        auth_client = AuthClient(
            principal=principal,
            config=self.config,
            http_client=self._client,
            service_name=self.service_name,
            identity_resolution=_identity_resolution_from_principal_headers(principal),
        )
        return await self._call_next_with_auth_client(request, call_next, auth_client)

    async def _handle_service_bearer_pdp_request(
        self,
        request: Request,
        call_next: Callable,
        resolved: ResolvedBearerToken,
    ) -> Response:
        """Handle service-principal Bearer tokens on PDP entrypoints without PDP recursion."""
        principal = resolved.principal
        if not is_service_principal(principal.id):
            return JSONResponse(status_code=403, content={"detail": "Forbidden"})
        try:
            identity_resolution = _identity_resolution_from_resolved_token(resolved, self.config)
        except InvalidPrincipalIdentifier as exc:
            logger.warning("Bearer token rejected on PDP entrypoint: %s", exc)
            return JSONResponse(status_code=401, content={"detail": "Invalid or expired token"})
        auth_client = AuthClient(
            principal=principal,
            config=self.config,
            http_client=self._client,
            service_name=self.service_name,
            resolved_bearer_token=resolved,
            identity_resolution=identity_resolution,
        )
        return await self._call_next_with_auth_client(request, call_next, auth_client)

    async def _handle_principal_headers_request(
        self, request: Request, call_next: Callable, headers_dict: dict
    ) -> Response:
        """Handle requests that include X-NHX-Principal-* headers.

        1. Creates a Principal from the headers
        2. If auth is disabled, proceeds without PDP check
        3. If auth is enabled, performs PDP authorization check

        Args:
            request: The incoming HTTP request
            call_next: The next middleware/handler in the chain
            headers_dict: Pre-extracted request headers dictionary

        Returns:
            The response from downstream handlers or an error response
        """
        principal, error_response = self._principal_from_headers(headers_dict)
        if error_response is not None:
            return error_response
        principal = _require_principal(principal)

        if not self.config.enabled:
            # Auth disabled - just extract principal and proceed
            auth_client = AuthClient(
                principal=principal,
                config=self.config,
                http_client=self._client,
                service_name=self.service_name,
                identity_resolution=_identity_resolution_from_principal_headers(principal),
            )
            return await self._call_next_with_auth_client(request, call_next, auth_client)

        # Auth enabled - perform PDP check with the parsed principal headers. The HF-compatible
        # flow synthesizes the header from a bare service token only when auth is disabled.
        return await self._handle_auth_check(request, call_next, headers_dict)

    async def _handle_bearer_token_request(self, request: Request, call_next: Callable, token: str) -> Response:
        """Handle requests with Authorization: Bearer tokens through the shared resolver."""
        if self.config.access_keys.enabled:
            from .access_keys import is_access_key_token_candidate

            if is_access_key_token_candidate(token):
                resolved_or_error = await self._authenticate_access_key_lifecycle(token)
                if isinstance(resolved_or_error, Response):
                    return resolved_or_error
                return await self._handle_resolved_bearer_token(
                    request,
                    call_next,
                    resolved_or_error,
                    token=token,
                )

        jwt_validator = self._get_jwt_validator()
        if jwt_validator is None and not self.config.access_keys.enabled:
            logger.warning("Bearer token provided but bearer token authentication is not configured")
            return JSONResponse(
                status_code=401,
                content={"detail": "Bearer token authentication not configured"},
            )

        from .jwt import UnsignedJWTRejectedError

        try:
            extra_resolvers: tuple[ExtraBearerTokenResolver, ...] = ()
            if self.config.oidc.workload is not None:

                async def resolve_workload_access(candidate: str) -> ResolvedBearerToken | None:
                    return await resolve_workload_access_token(self.config, candidate)

                async def resolve_workload_subject(candidate: str) -> ResolvedBearerToken | None:
                    return await resolve_workload_subject_token(self.config, candidate)

                extra_resolvers = (resolve_workload_access, resolve_workload_subject)
            resolved = await resolve_bearer_token(
                self.config,
                token,
                jwt_validator=jwt_validator,
                extra_resolvers=extra_resolvers,
                skip_access_key_check=self.config.access_keys.enabled,
            )
        except UnsignedJWTRejectedError as exc:
            return JSONResponse(
                status_code=401,
                content={"detail": str(exc)},
            )

        if resolved is None:
            if jwt_validator is None:
                logger.warning(
                    "Bearer token rejected: OIDC is not configured and the token did not pass "
                    "the Scoped Access Key candidate check (service: %s)",
                    self.service_name or "unknown",
                )
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid or expired token"},
            )

        return await self._handle_resolved_bearer_token(request, call_next, resolved, token=token)

    def _access_key_lifecycle_error_response(
        self,
        status_code: int,
        detail: str,
        *,
        retry_after: int | None = None,
    ) -> JSONResponse:
        headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
        return JSONResponse(status_code=status_code, content={"detail": detail}, headers=headers)

    async def _authenticate_access_key_lifecycle(
        self,
        token: str,
    ) -> ResolvedBearerToken | Response:
        try:
            resolved = await self._access_key_lifecycle.authenticate(token)
        except AccessKeyLifecycleUnavailableError as exc:
            return self._access_key_lifecycle_error_response(
                exc.status_code,
                exc.detail,
                retry_after=exc.retry_after,
            )
        if resolved is None:
            return JSONResponse(status_code=401, content={"detail": "Invalid or expired token"})
        return resolved

    async def _authorize_scoped_workspace(self, request: Request, workspace_ids: list[str]) -> str | None:
        from nemo_helix_plugin.workspaces.client import AsyncWorkspacesClient
        from nhx.common.client_factory import get_async_nemo_client

        if not self.config.enabled or not self.service_name:
            return None
        workspace = match_workspace_scoped_route(request)
        if workspace is None:
            return None
        try:
            async with get_async_nemo_client(as_service=self.service_name, internal=True) as client:
                active = (await AsyncWorkspacesClient.from_client(client).get_workspace(name=workspace)).data()
        except NotFoundError:
            return None
        return active.id if active.id in workspace_ids else None

    async def _handle_resolved_bearer_token(
        self,
        request: Request,
        call_next: Callable,
        resolved: ResolvedBearerToken,
        *,
        token: str | None = None,
    ) -> Response:
        """Authorize a request after a bearer token has produced trusted claims."""
        resources = resolved.access_key_resources
        scoped_workspace_id = None
        if resources is not None:
            try:
                scoped_workspace_id = await self._authorize_scoped_workspace(request, resources["workspace"])
            except (NemoClientError, httpx.HTTPError) as exc:
                logger.warning("Access key workspace lookup failed (%s)", type(exc).__name__)
                return JSONResponse(status_code=503, content={"detail": "Access key workspace lookup unavailable"})
            if scoped_workspace_id is None:
                return JSONResponse(status_code=403, content={"detail": "Access key workspace restriction"})
        principal = resolved.principal

        # Update the observability context with principal info for logging
        self._update_auth_context(principal)

        logger.debug(
            "Authenticated via Bearer token: principal=%s, email=%s, groups=%s",
            principal.id,
            principal.email,
            principal.groups,
        )

        try:
            identity_resolution = _identity_resolution_from_resolved_token(resolved, self.config)
        except InvalidPrincipalIdentifier as exc:
            logger.warning("Bearer token rejected: %s", exc)
            return JSONResponse(status_code=401, content={"detail": "Invalid or expired token"})

        # If auth is disabled, just proceed with the principal
        if not self.config.enabled:
            auth_client = AuthClient(
                principal=principal,
                config=self.config,
                http_client=self._client,
                service_name=self.service_name,
                resolved_bearer_token=resolved,
                bearer_token=token,
                identity_resolution=identity_resolution,
            )
            return await self._call_next_with_auth_client(request, call_next, auth_client)

        # Perform authorization check with PDP
        auth_client = AuthClient(
            principal=principal,
            config=self.config,
            http_client=self._get_client(request),
            service_name=self.service_name,
            resolved_bearer_token=resolved,
            bearer_token=token,
            identity_resolution=identity_resolution,
            access_key_workspace_id=scoped_workspace_id,
        )

        # Extract scopes from token claims
        scopes = resolved.scopes if resolved.scopes else None

        if error_response := await self._call_pdp(
            auth_client,
            request,
            scopes,
            anonymous_denial_is_401=False,
        ):
            return error_response

        return await self._call_next_with_auth_client(request, call_next, auth_client)

    async def _handle_auth_disabled_request(self, request: Request, call_next: Callable) -> Response:
        """Handle requests when authorization is globally disabled (auth.enabled=false).

        When auth is disabled, all requests are allowed through without PDP checks.
        This method still:

        1. Extracts any Principal from headers (if present) for observability
        2. Creates an empty Principal if none provided (for backward compatibility)
        3. Sets up the AuthClient context so handlers can still access principal info

        This is useful for development, testing, or deployments where auth is
        handled externally.

        Args:
            request: The incoming HTTP request
            call_next: The next middleware/handler in the chain

        Returns:
            The response from downstream handlers (always proceeds, never denies)
        """
        headers_dict = dict(request.headers)

        principal, error_response = self._principal_from_headers(headers_dict)
        if error_response is not None:
            return error_response
        principal = _require_principal(principal)

        logger.debug(
            "Auth disabled - principal for %s %s: id=%s, email=%s, groups=%s",
            request.method,
            request.url.path,
            principal.id,
            principal.email,
            principal.groups,
        )

        auth_client = AuthClient(
            principal=principal,
            config=self.config,
            http_client=self._client,
            service_name=self.service_name,
            identity_resolution=_identity_resolution_from_principal_headers(principal),
        )
        return await self._call_next_with_auth_client(request, call_next, auth_client)

    async def _handle_auth_check(
        self, request: Request, call_next: Callable, headers_dict: dict | None = None
    ) -> Response:
        """Perform authorization check by calling the Policy Decision Point (PDP).

        This is the main authorization flow when auth is enabled and no bypass
        conditions apply. It delegates to AuthClient.authorize_request() for the
        actual PDP call, then handles the response appropriately.

        Args:
            request: The incoming HTTP request
            call_next: The next middleware/handler in the chain
            headers_dict: Optional preprocessed headers. HF-compatible requests use this
                to pass the service principal synthesized from their Bearer token.

        Returns:
            - 401 Unauthorized: If no principal and request is denied
            - 403 Forbidden: If principal exists but lacks permission
            - 503 Service Unavailable: If PDP cannot be reached
            - 504 Gateway Timeout: If PDP times out
            - 502 Bad Gateway: If PDP returns an error response
            - 500 Internal Server Error: For unexpected PDP errors
            - Response from downstream: If authorized
        """
        if not headers_dict:
            headers_dict = dict(request.headers)

        principal, error_response = self._principal_from_headers(headers_dict)
        if error_response is not None:
            return error_response
        principal = _require_principal(principal)

        # Extract scopes from headers (space-separated list per OAuth2 standard)
        scopes_header = headers_dict.get("x-nhx-scopes", "")
        scopes = [s.strip() for s in scopes_header.split() if s.strip()] if scopes_header else None

        # Create AuthClient for the authorization check
        # Pass http_client for ASGI transport in tests - see architecture/docs/http-client-injection.md
        auth_client = AuthClient(
            principal=principal,
            config=self.config,
            http_client=self._get_client(request),
            service_name=self.service_name,
            identity_resolution=_identity_resolution_from_principal_headers(principal),
        )

        # Perform authorization check - only catch errors from the PDP call itself.
        # Errors from downstream handlers (call_next) should propagate normally.
        if error_response := await self._call_pdp(
            auth_client,
            request,
            scopes,
            anonymous_denial_is_401=True,
        ):
            return error_response

        # Authorization successful - set up context for downstream handlers.
        # This is outside the try/except so endpoint errors propagate normally
        # to FastAPI's exception handlers (not converted to "Internal authorization error").
        return await self._call_next_with_auth_client(request, call_next, auth_client)
