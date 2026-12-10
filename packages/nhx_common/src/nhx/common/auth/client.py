# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Auth client for NeMo Helix services."""

import asyncio
import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, List, Optional

import httpx
from nemo_helix_plugin.auth import SERVICE_ATTRIBUTES_CLAIM
from nemo_helix_plugin.community_plugins.callback_identity import (
    PLUGIN_INSTALLATION_CLAIM,
    PLUGIN_INSTALLATION_POLICY_FIELD,
    PLUGIN_PRINCIPAL_PREFIX,
    canonical_installation_id,
)
from nhx.common.config import AuthConfig
from nhx.common.platform_endpoint import parse_platform_endpoint, require_authorization_header_endpoint
from pydantic import BaseModel, Field, JsonValue

from .authz_format import validate_permission_strings
from .exceptions import InvalidPermissionFormatError
from .models import Principal
from .principal_identifier import parse_principal_identifier
from .target import AuthorizationTarget
from .token_claims import RESERVED_SERVICE_ATTRIBUTE_NAMESPACES
from .token_resolver import ResolvedBearerToken, ResolvedTokenKind

logger = logging.getLogger(__name__)


@dataclass
class AuthorizationResult:
    """Result of an authorization check.

    Attributes:
        allowed: Whether the request is authorized
        reason: Optional explanation for the decision (e.g., "health_check", "platform_admin")
    """

    allowed: bool
    reason: Optional[str] = None
    actor_account_id: Optional[str] = None
    actor_aliases: list[str] = field(default_factory=list)
    subject_account_id: Optional[str] = None
    subject_aliases: list[str] = field(default_factory=list)

    def apply_to_principal(self, principal: Principal) -> Principal:
        """Return ``principal`` with account context from the PDP response applied."""
        update: dict[str, Any] = {}
        if self.actor_account_id:
            update["account_id"] = self.actor_account_id
        if self.actor_aliases:
            update["authz_aliases"] = self.actor_aliases
        if self.subject_account_id:
            update["on_behalf_of_account_id"] = self.subject_account_id
        if self.subject_aliases:
            update["on_behalf_of_authz_aliases"] = self.subject_aliases
        if not update:
            return principal
        return principal.model_copy(update=update)


class AuthClient(BaseModel):
    """Client for authorization operations.

    This model provides the complete authorization context including the principal
    and methods for permission and role checks. All PDP (Policy Decision Point)
    calls are centralized here.

    Methods:
        authorize_request: Check if a request (method + path) is allowed
        has_permissions: Check if principal has specific permissions in a workspace
        wait_role: Poll until a principal has (or lacks) a role (PDP ``has_role`` entrypoint)
    """

    principal: "Principal" = Field(..., description="The authenticated principal for this request")
    config: "AuthConfig" = Field(..., description="Authorization configuration")
    http_client: Optional[httpx.AsyncClient] = Field(
        default=None,
        description="HTTP client for PDP calls. Injected by middleware for ASGI transport in tests.",
    )
    service_name: Optional[str] = Field(
        default=None,
        description="Name of the calling service. Used to build service principal headers for PDP requests.",
    )
    resolved_bearer_token: Optional[ResolvedBearerToken] = Field(
        default=None,
        description=(
            "The trusted bearer token this request was authenticated with, when authenticated via a "
            "Bearer token (as opposed to internal principal headers). Lets handlers distinguish a caller "
            "authenticated via a Scoped Access Key from an ordinary OIDC session and read its validated "
            "scope claims, e.g. to prevent a scope-restricted access key from minting a broader one."
        ),
    )
    access_key_workspace_id: str | None = Field(default=None, description="Immutable ID of the authorized workspace.")
    bearer_token: Optional[str] = Field(
        default=None,
        description=(
            "Raw bearer token that authenticated this request. Forwarded when downstream services need "
            "to validate the credential or enforce its scopes."
        ),
    )
    identity_resolution: Optional[dict[str, Any]] = Field(
        default=None,
        description="Trusted identity material used by the PDP to resolve stable account context.",
    )

    model_config = {"arbitrary_types_allowed": True, "validate_assignment": False}

    @property
    def auth_enabled(self) -> bool:
        """Whether authentication is enabled."""
        return self.config.enabled

    @property
    def trusted_header_identity(self) -> bool:
        """Whether auth is on, workload token exchange is off, and trusted headers, not a bearer token, set the caller.

        Middleware already refuses trusted headers under exchange; the exchange check keeps this false there anyway.
        """
        return self.config.enabled and self.config.oidc.workload is None and self.resolved_bearer_token is None

    @property
    def caller_service_name(self) -> Optional[str]:
        """The platform service making this request, whether or not it acts for a principal.

        Read from the authenticated actor. ``None`` for any other caller, and with auth off, where any
        caller can claim a service identity in its headers.
        """
        principal_id = self.principal.id
        if not self.auth_enabled or not principal_id:
            return None
        return parse_principal_identifier(principal_id, validate=False).service_name

    def _verified_workload_delegation_token(self) -> Optional[ResolvedBearerToken]:
        """The request's workload access token when it verifiably delegates this principal, else ``None``."""
        resolved = self.resolved_bearer_token
        if (
            self.principal.verified_workload_delegation
            and resolved is not None
            and resolved.token_kind == ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN
            and resolved.claims.actor is not None
            and self.principal.id == resolved.claims.actor.subject
            and self.principal.on_behalf_of == resolved.claims.subject
        ):
            return resolved
        return None

    @property
    def workload_job_id(self) -> Optional[str]:
        """Implements ``RuntimeAuthClient.workload_job_id``: the ``nhx_workload_job_id`` claim of a verified
        delegated workload access token, else ``None``."""
        resolved = self._verified_workload_delegation_token()
        job_id = resolved.claims.raw_claims.get("nhx_workload_job_id") if resolved is not None else None
        return job_id if isinstance(job_id, str) and job_id else None

    @property
    def workload_attempt_id(self) -> Optional[str]:
        """Implements ``RuntimeAuthClient.workload_attempt_id``: the ``nhx_workload_attempt_id`` claim of a
        verified delegated workload access token that also names its Job, else ``None``."""
        if self.workload_job_id is None:
            return None
        resolved = self._verified_workload_delegation_token()
        attempt_id = resolved.claims.raw_claims.get("nhx_workload_attempt_id") if resolved is not None else None
        return attempt_id if isinstance(attempt_id, str) and attempt_id else None

    def workload_service_attributes(self, service: str) -> Optional[dict[str, JsonValue]]:
        """The attributes ``service`` set on the Job this request's workload access token was issued to.

        Implements ``RuntimeAuthClient.workload_service_attributes``, which states the full contract. Read
        only from a verified delegated workload access token (exchanged, or minted by the subprocess backend),
        never from a Scoped Access Key with the same claim.
        """
        resolved = self._verified_workload_delegation_token()
        if resolved is None or service in RESERVED_SERVICE_ATTRIBUTE_NAMESPACES:
            return None
        attributes = resolved.claims.raw_claims.get(SERVICE_ATTRIBUTES_CLAIM)
        mine = attributes.get(service) if isinstance(attributes, dict) else None
        return mine if isinstance(mine, dict) else None

    @property
    def policy_decision_point_base_url(self) -> Optional[str]:
        """Policy Decision Point (PDP) base URL for permission checks."""
        return self.config.policy_decision_point_base_url

    def _new_pdp_http_client(self) -> httpx.AsyncClient:
        endpoint = parse_platform_endpoint(self.config.policy_decision_point_base_url)
        return endpoint.async_http_client(timeout=self.config.policy_decision_point_request_timeout_seconds)

    async def _pdp_request_headers(self) -> dict[str, str]:
        """Headers sent with every PDP HTTP request.

        Combines the internal-request marker (suppresses access logging) with a
        service credential so the receiving middleware auto-authorises the call
        instead of recursing back into the PDP. In workload token-exchange mode
        this uses a NeMo-minted Bearer token rather than trusted identity headers.
        """
        from nhx.common.observability import MARK_INTERNAL_REQUEST_HEADERS

        headers = MARK_INTERNAL_REQUEST_HEADERS.copy()
        service_name = self.service_name or "unknown"
        if self.config.enabled and self.config.oidc.workload is not None:
            from .workload_tokens import ServiceWorkloadAccessTokenProvider

            if not self.policy_decision_point_base_url:
                raise RuntimeError("Policy Decision Point URL not configured")
            require_authorization_header_endpoint(
                parse_platform_endpoint(self.policy_decision_point_base_url),
                purpose="PDP service workload token",
            )
            token = await ServiceWorkloadAccessTokenProvider(self.config, service_name).get_access_token_async()
            headers["Authorization"] = f"Bearer {token}"
            return headers

        headers["X-NHX-Principal-Id"] = f"service:{service_name}"
        headers["X-NHX-Actor-Aliases"] = f"service:{service_name}"
        return headers

    def _add_principal_context(
        self,
        auth_input: dict[str, Any],
        *,
        principal: Principal,
        include_identity_resolution: bool,
    ) -> None:
        # A service identity string (or a forwarded header) is not evidence of a
        # plugin installation. Only the direct, validated exchange token can bind
        # this request to the registration generation used in the PDP role.
        resolved = self.resolved_bearer_token
        if (
            resolved is not None
            and resolved.token_kind == ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN
            and resolved.claims.actor is None
            and not self.principal.on_behalf_of
            and principal.id == self.principal.id == resolved.claims.subject
            and principal.id.startswith(PLUGIN_PRINCIPAL_PREFIX)
        ):
            installation_id = canonical_installation_id(resolved.claims.raw_claims.get(PLUGIN_INSTALLATION_CLAIM))
            if installation_id:
                auth_input[PLUGIN_INSTALLATION_POLICY_FIELD] = installation_id
        if principal.on_behalf_of:
            if principal.email:
                auth_input["actor_email"] = principal.email
            if principal.groups:
                auth_input["actor_groups"] = list(principal.groups)
        if principal.account_id:
            auth_input["actor_account_id"] = principal.account_id
        if principal.authz_aliases:
            auth_input["actor_aliases"] = list(principal.authz_aliases)
        if principal.on_behalf_of_account_id:
            auth_input["subject_account_id"] = principal.on_behalf_of_account_id
        if principal.on_behalf_of_authz_aliases:
            auth_input["subject_aliases"] = list(principal.on_behalf_of_authz_aliases)
        if include_identity_resolution and self.identity_resolution:
            auth_input["identity_resolution"] = self.identity_resolution

    async def authorize_request(
        self,
        method: str,
        path: str,
        scopes: Optional[List[str]] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        *,
        target: AuthorizationTarget | None = None,
    ) -> AuthorizationResult:
        """Check if the current principal is authorized to make a request.

        This is the main authorization entrypoint, calling the PDP's "allow" endpoint
        to determine if a request should proceed.

        Args:
            method: HTTP method (GET, POST, PUT, DELETE, etc.)
            path: Decoded route path (e.g., "/v2/workspaces/my-ws/models")
            scopes: Optional OAuth2 scopes from the token
            http_client: Optional pre-configured HTTP client (for connection reuse)
            target: Authorization metadata supplied by the matched route

        Returns:
            AuthorizationResult with allowed=True/False and optional reason

        Raises:
            httpx.ConnectError: If PDP cannot be reached
            httpx.TimeoutException: If PDP times out
            httpx.HTTPStatusError: If PDP returns an error response

        Example:
            ```python
            result = await auth_client.authorize_request("GET", "/v2/workspaces/my-ws/models")
            if not result.allowed:
                raise HTTPException(status_code=403, detail="Forbidden")
            ```
        """
        if not self.auth_enabled:
            logger.debug("Auth disabled, allowing request %s %s", method, path)
            return AuthorizationResult(allowed=True, reason="auth_disabled")

        if not self.policy_decision_point_base_url:
            raise RuntimeError("Policy Decision Point URL not configured")

        # Build authorization input (email/groups reflect the acting user when delegating)
        auth_input = {
            "principal_id": self.principal.id,
            "method": method,
            "path": path,
        }
        if target is not None:
            auth_input["target"] = target
        if self.principal.effective_email:
            auth_input["principal_email"] = self.principal.effective_email
        if self.principal.effective_groups:
            auth_input["principal_groups"] = self.principal.effective_groups
        if self.principal.on_behalf_of:
            auth_input["on_behalf_of_principal_id"] = self.principal.on_behalf_of
        resolved = self.resolved_bearer_token
        if resolved is not None and resolved.require_api_scope:
            auth_input["require_api_scope"] = True
            auth_input["scopes"] = resolved.scopes
        elif scopes:
            auth_input["scopes"] = scopes
        self._add_principal_context(auth_input, principal=self.principal, include_identity_resolution=True)

        # This fact belongs to the verified credential, never a caller-supplied snapshot.
        if (delegation := self._verified_workload_delegation_token()) is not None:
            auth_input["verified_workload_delegation"] = True
            for claim in ("nhx_workload_job", "nhx_workload_workspace"):
                value = delegation.claims.raw_claims.get(claim)
                if isinstance(value, str):
                    auth_input[claim] = value

        auth_url = self.config.get_pdp_url("allow")

        logger.debug("Calling PDP: url=%s, input=%s", auth_url, auth_input)

        pdp_headers = await self._pdp_request_headers()

        # Use provided http_client, instance http_client (from middleware), or create a new one
        # See architecture/docs/http-client-injection.md for injection patterns.
        client = http_client or self.http_client
        if client:
            response = await client.post(auth_url, json={"input": auth_input}, headers=pdp_headers)
        else:
            async with self._new_pdp_http_client() as temp_client:
                response = await temp_client.post(auth_url, json={"input": auth_input}, headers=pdp_headers)

        response.raise_for_status()

        result = response.json().get("result", {})
        allowed = result.get("allowed") is True
        reason = result.get("reason")
        actor_aliases = result.get("actor_aliases", [])
        if not isinstance(actor_aliases, list):
            actor_aliases = []
        subject_aliases = result.get("subject_aliases", [])
        if not isinstance(subject_aliases, list):
            subject_aliases = []

        logger.debug(
            "PDP response: method=%s, path=%s, allowed=%s, reason=%s",
            method,
            path,
            allowed,
            reason,
        )

        return AuthorizationResult(
            allowed=allowed,
            reason=reason,
            actor_account_id=result.get("actor_account_id"),
            actor_aliases=[str(alias) for alias in actor_aliases if isinstance(alias, str)],
            subject_account_id=result.get("subject_account_id"),
            subject_aliases=[str(alias) for alias in subject_aliases if isinstance(alias, str)],
        )

    async def _pdp_query(self, pdp_endpoint: str, auth_input: dict[str, Any], check_name: str) -> dict[str, Any]:
        """Send one PDP request and return its extensible JSON result object."""
        from fastapi import HTTPException

        client = self.http_client
        should_close = False
        if client is None:
            client = self._new_pdp_http_client()
            should_close = True

        try:
            response = await client.post(
                self.config.get_pdp_url(pdp_endpoint),
                json={"input": auth_input},
                headers=await self._pdp_request_headers(),
            )
            response.raise_for_status()
            result = response.json().get("result", {})
            if not isinstance(result, dict):
                raise ValueError("PDP result must be an object")
            return result
        except httpx.HTTPError as exc:
            logger.error("Failed to contact auth endpoint for %s: %s", check_name, str(exc))
            raise HTTPException(status_code=503, detail=f"{check_name.capitalize()} service unavailable") from exc
        except Exception as exc:
            logger.error("Unexpected error during %s: %s", check_name, str(exc))
            raise HTTPException(status_code=500, detail=f"Internal {check_name} error") from exc
        finally:
            if should_close:
                await client.aclose()

    async def _pdp_check(self, pdp_endpoint: str, auth_input: dict[str, Any], result_key: str, check_name: str) -> bool:
        """Require a literal true decision from a single-shot PDP query."""
        result = await self._pdp_query(pdp_endpoint, auth_input, check_name)
        return result.get(result_key) is True

    def scoped_workspace_id(self) -> str | None:
        """Return the authorized workspace ID for a restricted key."""
        from fastapi import HTTPException

        token = self.resolved_bearer_token
        if token is None or token.access_key_resources is None:
            return None
        if self.access_key_workspace_id is None:
            raise HTTPException(403, detail="Access key workspace restriction")
        return self.access_key_workspace_id

    async def has_permissions(self, workspace_id: str, permissions: List[str]) -> bool:
        """Check the OBO subject's permissions, or the actor's for direct calls.

        This compatibility adapter selects the request's explicit direct/delegated
        permission branch. Use check_permissions to state independent requirements.
        This method calls the auth endpoint to check if the principal has all the required
        permissions in the specified workspace.

        Args:
            workspace_id: The workspace to check permissions in
            permissions: List of permission strings to check

        Returns:
            True if principal has all required permissions, False otherwise

        Raises:
            InvalidPermissionFormatError: If a permission string uses scope syntax (colons) or is malformed.
            RuntimeError: If auth endpoint is not configured or call fails

        Example:
            ```python
            @router.post("/v2/workspaces/{workspace_id}/models")
            async def create_model(
                workspace_id: str,
                model: ModelCreate,
                auth_client: AuthClient = Depends(get_auth_client)
            ):
                if await auth_client.has_permissions(workspace_id, ["models.create"]):
                    # Allow model creation
                    pass
            ```
        """
        validate_permission_strings(permissions, context="AuthClient.has_permissions")

        # If auth is disabled, allow all permissions
        if not self.auth_enabled:
            logger.debug("Auth disabled, allowing all permissions")
            return True

        if not self.policy_decision_point_base_url:
            raise RuntimeError("Policy Decision Point URL not configured for permission checks")

        auth_input = self._permission_input()
        auth_input["workspace"] = workspace_id
        auth_input["permissions"] = permissions

        allowed = await self._pdp_check("has_permissions", auth_input, "allowed", "permission check")

        logger.info(
            "Permission check for principal=%s workspace=%s permissions=%s: %s",
            self.principal.id,
            workspace_id,
            permissions,
            "ALLOWED" if allowed else "DENIED",
        )

        return allowed

    def _permission_input(self) -> dict[str, Any]:
        """Build permission input from the original verified actor/subject context."""
        auth_input: dict[str, Any] = {"principal_id": self.principal.id}
        if self.principal.effective_email:
            auth_input["principal_email"] = self.principal.effective_email
        if self.principal.effective_groups:
            auth_input["principal_groups"] = self.principal.effective_groups
        if self.principal.on_behalf_of:
            auth_input["on_behalf_of_principal_id"] = self.principal.on_behalf_of
        self._add_principal_context(auth_input, principal=self.principal, include_identity_resolution=False)
        return auth_input

    async def check_permissions(
        self,
        workspace: str,
        *,
        actor: list[str] | None = None,
        subject: list[str] | None = None,
    ) -> bool:
        """Require independent actor and/or strict OBO subject permission lists.

        Omitted actor and actor=[] impose no actor permission requirement.
        A supplied subject list, including [], requires verified nonempty OBO.
        Both omitted is invalid. Existing authentication and caller restrictions
        still apply; neither side's grants can replace the other's requirements.
        """
        auth_input = self._explicit_permission_input(actor=actor, subject=subject)
        if not self.auth_enabled:
            return True
        if not self.policy_decision_point_base_url:
            raise RuntimeError("Policy Decision Point URL not configured for permission checks")
        auth_input["workspace"] = workspace
        return await self._pdp_check("has_permissions", auth_input, "allowed", "permission check")

    def _explicit_permission_input(self, *, actor: list[str] | None, subject: list[str] | None) -> dict[str, Any]:
        """Validate independent requirements before auth-off and empty-query shortcuts."""
        if actor is None and subject is None:
            raise ValueError("At least one actor or subject permission list is required")
        if subject is not None and not (self.principal.on_behalf_of or "").strip():
            raise ValueError("Subject permissions require a nonempty on-behalf-of principal")
        if actor is not None:
            validate_permission_strings(actor, context="AuthClient.check_permissions actor")
        if subject is not None:
            validate_permission_strings(subject, context="AuthClient.check_permissions subject")
        auth_input = self._permission_input()
        if actor is not None:
            auth_input["actor_permissions"] = actor
        if subject is not None:
            auth_input["subject_permissions"] = subject
        return auth_input

    async def filter_workspaces(
        self,
        workspaces: set[str],
        *,
        actor: list[str] | None = None,
        subject: list[str] | None = None,
    ) -> set[str]:
        """Return workspaces satisfying independent actor/subject grants in one PDP query.

        Requirements have the same omitted/empty and strict OBO semantics as
        check_permissions. Malformed results and names outside the candidate set
        fail closed; the PDP must explicitly return the permitted subset.
        """
        from fastapi import HTTPException

        auth_input = self._explicit_permission_input(actor=actor, subject=subject)
        if not self.auth_enabled:
            return set(workspaces)
        if not workspaces:
            return set()
        if not self.policy_decision_point_base_url:
            raise RuntimeError("Policy Decision Point URL not configured for permission checks")
        auth_input["workspaces"] = sorted(workspaces)
        result = await self._pdp_query("has_permissions", auth_input, "workspace permission check")
        allowed = result.get("allowed_workspaces")
        if not isinstance(allowed, list):
            raise HTTPException(status_code=500, detail="Invalid workspace permission response")
        permitted: set[str] = set()
        for workspace in allowed:
            if not isinstance(workspace, str):
                raise HTTPException(status_code=500, detail="Invalid workspace permission response")
            permitted.add(workspace)
        if not permitted.issubset(workspaces):
            raise HTTPException(status_code=500, detail="Invalid workspace permission response")
        return permitted

    async def has_role(self, workspace_id: str, role: str) -> bool:
        """Check whether the current effective principal has a role in a workspace."""
        if not self.auth_enabled:
            return True
        if not self.policy_decision_point_base_url:
            raise RuntimeError("Policy Decision Point URL not configured for role checks")

        if self.principal.id.startswith(PLUGIN_PRINCIPAL_PREFIX):
            # Do not turn a plugin actor into its effective subject for a role lookup.
            return False
        effective_principal = self.principal.effective_principal
        auth_input = {
            "principal_id": effective_principal.id,
            "workspace": workspace_id,
            "role": role,
        }
        if effective_principal.email:
            auth_input["principal_email"] = effective_principal.email
        if effective_principal.groups:
            auth_input["principal_groups"] = effective_principal.groups
        if self.principal.on_behalf_of:
            auth_input["on_behalf_of_principal_id"] = self.principal.on_behalf_of
        self._add_principal_context(auth_input, principal=effective_principal, include_identity_resolution=False)

        return await self._pdp_check("has_role", auth_input, "has_role", "role check")

    async def on_behalf_of_has_permissions(self, workspace_id: str, permissions: List[str]) -> bool:
        """Check if the on-behalf-of principal has specific permissions in a workspace.

        This is a convenience method to check permissions for delegated users
        when the current principal has an on-behalf-of principal field set.

        Args:
            workspace_id: The workspace to check permissions in
            permissions: List of permission strings to check
        Returns:
            True if auth not enabled, or on-behalf-of principal has all required permissions, False otherwise
        """
        validate_permission_strings(permissions, context="AuthClient.on_behalf_of_has_permissions")

        # If auth is disabled, allow all permissions
        if not self.auth_enabled:
            logger.debug("Auth disabled, allowing all permissions on behalf of principal")
            return True

        if self.principal.id.startswith(PLUGIN_PRINCIPAL_PREFIX):
            return False
        delegated_auth_client = AuthClient(
            principal=self.principal.to_on_behalf_of(), config=self.config, http_client=self.http_client
        )
        return await delegated_auth_client.has_permissions(workspace_id, permissions)

    async def wait_permissions(
        self,
        workspace_id: str,
        permissions: List[str],
        timeout: float = 30.0,
        poll_interval: float | None = None,
    ) -> bool:
        """Wait for the principal to have specific permissions in a workspace.

        This method polls the auth endpoint repeatedly until the principal has the required
        permissions or the timeout is reached.

        Args:
            workspace_id: The workspace to check permissions in
            permissions: List of permission strings to check
            timeout: Maximum time to wait in seconds (default: 30.0)
            poll_interval: Time between checks in seconds (default: 1.0)

        Returns:
            True if principal has all required permissions within timeout, False otherwise

        Example:
            ```python
            @router.post("/v2/workspaces")
            async def create_workspace(
                workspace: WorkspaceCreate,
                auth_client: AuthClient = Depends(get_auth_client)
            ):
                # Wait for workspace admin permissions after creation
                if await auth_client.wait_permissions("new-workspace", ["workspaces.manage_members"]):
                    logger.info("Permissions granted for new workspace")
                else:
                    logger.warning("Timeout waiting for workspace permissions")
            ```
        """
        if poll_interval is None:
            poll_interval = self.config.propagation_poll_interval_seconds
        start_time = asyncio.get_event_loop().time()
        end_time = start_time + timeout

        while asyncio.get_event_loop().time() < end_time:
            try:
                if await self.has_permissions(workspace_id, permissions):
                    logger.debug(
                        "Permissions granted after %.2f seconds",
                        asyncio.get_event_loop().time() - start_time,
                    )
                    return True
            except InvalidPermissionFormatError:
                raise
            except Exception as e:
                # Log but continue waiting
                logger.debug("Permission check failed during wait: %s", str(e))

            # Wait before next check
            await asyncio.sleep(poll_interval)

        # Timeout reached
        logger.warning(
            "Timeout (%.2f seconds) reached waiting for permissions",
            timeout,
        )
        return False

    async def wait_role(
        self,
        principal: str,
        workspace_id: str,
        role: str,
        is_present: bool = True,
        timeout: float = 30.0,
        poll_interval: float | None = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> bool:
        """Wait for a principal to have (or not have) a specific role in a workspace.

        This method polls the auth endpoint repeatedly until the principal has the required
        role state or the timeout is reached.

        Args:
            principal: The principal ID to check roles for (e.g., "user@example.com")
            workspace_id: The workspace to check the role in
            role: The role to check for (e.g., "Admin", "Editor", "Viewer")
            is_present: If True, waits for role to be granted. If False, waits for role to be revoked
            timeout: Maximum time to wait in seconds (default: 30.0)
            poll_interval: Time between checks in seconds (default: 1.0)
            http_client: Optional HTTP client for test injection via DependencyProvider.
                        See architecture/docs/http-client-injection.md.

        Returns:
            True if principal has the required role state within timeout, False otherwise

        Example:
            ```python
            # Wait for role to be granted
            if await auth_client.wait_role("user@example.com", workspace_id, "Editor"):
                logger.info("Role granted")

            # Wait for role to be revoked
            if await auth_client.wait_role("user@example.com", workspace_id, "Editor", is_present=False):
                logger.info("Role revoked")
            ```
        """
        if not self.auth_enabled:
            return True

        if not self.policy_decision_point_base_url:
            raise RuntimeError("Policy Decision Point URL not configured for role checks")

        if poll_interval is None:
            poll_interval = self.config.propagation_poll_interval_seconds
        start_time = asyncio.get_event_loop().time()
        end_time = start_time + timeout

        # Use provided http_client, instance http_client (from middleware), or create a new one
        # See architecture/docs/http-client-injection.md for injection patterns.
        client = http_client or self.http_client or self._new_pdp_http_client()
        should_close = http_client is None and self.http_client is None

        try:
            while asyncio.get_event_loop().time() < end_time:
                try:
                    # Query auth endpoint for role check
                    auth_url = self.config.get_pdp_url("has_role")
                    payload = {
                        "input": {
                            "principal_id": principal,
                            "workspace": workspace_id,
                            "role": role,
                        }
                    }

                    response = await client.post(auth_url, json=payload, headers=await self._pdp_request_headers())
                    response.raise_for_status()
                    result = response.json()
                    has_role = result.get("result", {}).get("has_role", False)

                    # Check if the role state matches what we're waiting for
                    if has_role == is_present:
                        action = "granted" if is_present else "revoked"
                        logger.debug(
                            "Role '%s' %s for principal '%s' in workspace '%s' after %.2f seconds",
                            role,
                            action,
                            principal,
                            workspace_id,
                            asyncio.get_event_loop().time() - start_time,
                        )
                        return True
                except Exception as e:
                    # Log but continue waiting
                    logger.debug("Role check failed during wait: %s", str(e))

                # Wait before next check
                await asyncio.sleep(poll_interval)
        finally:
            if should_close:
                await client.aclose()

        # Timeout reached
        action = "granted" if is_present else "revoked"
        logger.warning(
            "Timeout (%.2f seconds) reached waiting for role '%s' to be %s for principal '%s' in workspace '%s'",
            timeout,
            role,
            action,
            principal,
            workspace_id,
        )
        return False

    @contextmanager
    def as_service(self):
        """Temporarily impersonate a service principal for internal operations.

        This context manager temporarily changes the principal ID to a service principal
        (prefixed with "service:") which has unrestricted access in the OPA policy.

        Example:
            ```python
            # Check if namespace exists without requiring user permissions
            with auth_client.as_service():
                existing_obj = await db.get(Namespace, id=namespace_id)
            ```
        """
        # Import here to avoid circular dependency
        from .dependencies import auth_client_context

        # Save the current principal
        original_principal = self.principal
        current_context = auth_client_context.get(None)

        try:
            # Create a service principal (use "unknown" as service name since
            # AuthConfig doesn't track which service is running)
            service_principal = Principal(
                id="service:unknown",
                email=None,
                groups=[],
            )

            # Update the principal in this AuthClient
            self.principal = service_principal

            # Also update the context variable if present
            if current_context is not None:
                current_context.principal = service_principal
                auth_client_context.set(current_context)

            yield

        finally:
            # Restore the original principal
            self.principal = original_principal

            # Restore context if present
            if current_context is not None:
                current_context.principal = original_principal
                auth_client_context.set(current_context)
