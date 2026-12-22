# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Auth helpers exposed to plugins.

Plugins must not import ``nhx_common`` directly. This module wraps the pieces of
the platform auth configuration that plugins need. The underlying auth config
lives in ``nhx_common`` (only present in the platform process image), so it is
imported lazily and failures degrade to "disabled" rather than raising in
environments without it.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from starlette.requests import Request

logger = logging.getLogger(__name__)

_SERVICE_PRINCIPAL_PREFIX = "service:"
_SERVICE_ACCOUNT_PRINCIPAL_PREFIX = "service-account:"

#: Attributes platform services set on what they create, by service name: ``{service: {name: value}}``.
ServiceAttributes = dict[str, dict[str, JsonValue]]
#: Token claim carrying ``ServiceAttributes``, in Scoped Access Keys and workload access tokens alike; each
#: credential type issues and verifies it under its own rules.
SERVICE_ATTRIBUTES_CLAIM = "nhx_service_attributes"
_SERVICE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")


class RuntimePrincipal(Protocol):
    @property
    def id(self) -> str:
        raise NotImplementedError

    @property
    def email(self) -> str | None:
        raise NotImplementedError

    @property
    def account_id(self) -> str | None:
        raise NotImplementedError

    @property
    def groups(self) -> Sequence[str]:
        raise NotImplementedError

    @property
    def authz_aliases(self) -> Sequence[str]:
        raise NotImplementedError

    @property
    def on_behalf_of(self) -> str | None:
        raise NotImplementedError

    @property
    def on_behalf_of_groups(self) -> Sequence[str] | None:
        raise NotImplementedError

    @property
    def on_behalf_of_email(self) -> str | None:
        raise NotImplementedError

    @property
    def on_behalf_of_account_id(self) -> str | None:
        raise NotImplementedError

    @property
    def on_behalf_of_authz_aliases(self) -> Sequence[str]:
        raise NotImplementedError

    @property
    def effective_principal(self) -> RuntimePrincipal:
        raise NotImplementedError


class RuntimeAuthPrincipal(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def caller_kind(self) -> str: ...

    @property
    def is_delegated(self) -> bool: ...

    @property
    def effective_caller_kind(self) -> str:
        """``caller_kind`` of the principal the request acts for: the delegated principal, else the caller."""
        ...


class RuntimeAuthClient(Protocol):
    @property
    def auth_enabled(self) -> bool: ...

    @property
    def principal(self) -> RuntimeAuthPrincipal: ...

    async def has_permissions(self, workspace_id: str, permissions: list[str]) -> bool:
        """Whether the caller holds every one of ``permissions`` in the workspace.

        Checks the subject a delegated call acts for, else the actor. With auth off it allows
        everything, so a check that must fail closed reads ``auth_enabled`` first.
        """
        ...

    @property
    def trusted_header_identity(self) -> bool:
        """Whether auth is on, token exchange is off, and trusted headers, not a bearer token, set the caller."""
        ...

    @property
    def caller_service_name(self) -> str | None:
        """The platform service making this request, whether or not it acts for a principal; ``None`` with auth off."""
        ...

    @property
    def workload_job_id(self) -> str | None:
        """The immutable ID of the Job a verified delegated workload access token was exchanged or minted for.

        ``None`` for any other credential, and for a token that doesn't name its Job, such as one the subprocess
        backend minted for a step without a Job ID.
        """
        ...

    @property
    def workload_attempt_id(self) -> str | None:
        """The Job attempt a verified delegated workload access token was exchanged for.

        Comes from the same delegation as :attr:`workload_job_id`, so it is ``None`` whenever that is.
        Also ``None`` for a token minted before Auth started recording the attempt.
        """
        ...

    def workload_service_attributes(self, service: str) -> dict[str, JsonValue] | None:
        """The attributes ``service`` set on the Job a verified delegated workload access token was issued to.

        ``None`` for any other credential, when ``service`` set none or the value isn't a mapping, and for
        the reserved ``auth`` and ``jobs`` namespaces.

        Trust boundary: a grant shows that ``service:<service>`` created the Job for the token's subject,
        because no Job workload holds a service identity that could rewrite a Job's stored auth context.
        The ``secrets`` grant is the exception: the Jobs controller sets it on every step, replacing any other.
        A grant also doesn't prove immediate revocation, one attempt at a time, or the subject's current
        access, so a route that admits one needs its own write rules.
        """
        ...


def current_auth_client(request: Request) -> RuntimeAuthClient:
    from nhx.common.auth.dependencies import get_auth_client

    return get_auth_client(request)


class AuthContext(BaseModel):
    """Auth context captured at resource creation for delegated access."""

    model_config = ConfigDict(from_attributes=True)

    principal_id: str = Field(..., description="The principal's unique identifier")
    principal_account_id: str | None = Field(
        default=None, description="Stable NeMo account identifier for the principal"
    )
    principal_email: str | None = Field(default=None, description="The principal's email address")
    principal_groups: list[str] = Field(default_factory=list, description="Groups the principal belongs to")
    principal_authz_aliases: list[str] = Field(
        default_factory=list,
        description="Alternate trusted identifiers for the principal",
    )
    principal_on_behalf_of: str | None = Field(
        default=None, description="If acting on behalf of another principal, their principal ID"
    )
    principal_on_behalf_of_groups: list[str] | None = Field(
        default=None, description="Groups the on-behalf-of principal belongs to"
    )
    principal_on_behalf_of_email: str | None = Field(
        default=None, description="The on-behalf-of principal's email address"
    )
    principal_on_behalf_of_account_id: str | None = Field(
        default=None,
        description="Stable NeMo account identifier for the on-behalf-of principal",
    )
    principal_on_behalf_of_authz_aliases: list[str] = Field(
        default_factory=list,
        description="Alternate trusted identifiers for the on-behalf-of principal",
    )
    service_attributes: ServiceAttributes = Field(
        default_factory=dict,
        description=(
            "Attributes the creating platform service set, by service name. Signed into the workload access "
            "tokens of the Job it created, in the nhx_service_attributes claim"
        ),
    )

    def __eq__(self, other: object) -> bool:
        if isinstance(other, AuthContext):
            return super().__eq__(other)
        if isinstance(other, BaseModel):
            return self.model_dump(mode="python") == other.model_dump(mode="python")
        if isinstance(other, Mapping):
            return self.model_dump(mode="python") == dict(other)
        return False

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> AuthContext | None:
        """Create an auth context from validated NeMo principal headers."""
        lower = {key.lower(): value for key, value in headers.items()}
        principal_id = lower.get("x-nhx-principal-id", "").strip()
        if not principal_id:
            return None
        on_behalf_of = lower.get("x-nhx-principal-on-behalf-of", "").strip() or None
        return cls(
            principal_id=principal_id,
            principal_account_id=lower.get("x-nhx-actor-account-id", "").strip() or None,
            principal_email=lower.get("x-nhx-principal-email", "").strip() or None,
            principal_groups=_split_groups(lower.get("x-nhx-principal-groups")),
            principal_authz_aliases=_split_groups(lower.get("x-nhx-actor-aliases")),
            principal_on_behalf_of=on_behalf_of,
            principal_on_behalf_of_groups=_split_groups(lower.get("x-nhx-principal-on-behalf-of-groups"))
            if on_behalf_of
            else None,
            principal_on_behalf_of_email=lower.get("x-nhx-principal-on-behalf-of-email", "").strip() or None
            if on_behalf_of
            else None,
            principal_on_behalf_of_account_id=lower.get("x-nhx-subject-account-id", "").strip() or None
            if on_behalf_of
            else None,
            principal_on_behalf_of_authz_aliases=_split_groups(lower.get("x-nhx-subject-aliases"))
            if on_behalf_of
            else [],
        )

    @classmethod
    def from_principal(cls, principal: RuntimePrincipal) -> Self:
        """Create from a runtime Principal-like value."""
        return cls(
            principal_id=principal.id,
            principal_account_id=principal.account_id,
            principal_email=principal.email,
            principal_groups=list(principal.groups or []),
            principal_authz_aliases=list(principal.authz_aliases or []),
            principal_on_behalf_of=principal.on_behalf_of,
            principal_on_behalf_of_groups=list(principal.on_behalf_of_groups or [])
            if principal.on_behalf_of_groups is not None
            else None,
            principal_on_behalf_of_email=principal.on_behalf_of_email,
            principal_on_behalf_of_account_id=principal.on_behalf_of_account_id,
            principal_on_behalf_of_authz_aliases=list(principal.on_behalf_of_authz_aliases or []),
        )

    @classmethod
    def from_runtime_or_headers(cls, headers: Mapping[str, str]) -> AuthContext | None:
        """Create from the resolved auth runtime.

        Raw principal headers are only trusted after the platform auth middleware
        has validated them and installed the runtime auth context.
        """
        del headers
        return current_auth_context()

    def to_principal(self) -> RuntimePrincipal:
        """Convert to the platform Principal model when nhx-common is available."""
        from nhx.common.auth.models import Principal

        return Principal(
            id=self.principal_id,
            account_id=self.principal_account_id,
            email=self.principal_email,
            groups=self.principal_groups,
            authz_aliases=self.principal_authz_aliases,
            on_behalf_of=self.principal_on_behalf_of,
            on_behalf_of_groups=self.principal_on_behalf_of_groups,
            on_behalf_of_email=self.principal_on_behalf_of_email,
            on_behalf_of_account_id=self.principal_on_behalf_of_account_id,
            on_behalf_of_authz_aliases=self.principal_on_behalf_of_authz_aliases,
        )


def _split_groups(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [group.strip() for group in raw.split(",") if group.strip()]


def current_auth_context() -> AuthContext | None:
    """Return the auth context for the current request/task when running in the platform."""
    try:
        from nhx.common.auth.dependencies import auth_client_context
    except ImportError:
        return None
    auth_client = auth_client_context.get()
    if auth_client is None or auth_client.principal is None or not auth_client.principal.id:
        return None
    return AuthContext.from_principal(auth_client.principal)


def platform_auth_enabled() -> bool:
    """Return whether platform authentication is enabled.

    Returns ``False`` on any failure to resolve the auth config. The realistic
    failure is ``ImportError``: ``nhx_common`` ships only in the platform process
    image, so when this package is used standalone (outside the platform) there
    is no auth config and "disabled" is the correct answer.

    Other failures are effectively unreachable in the context that matters here
    (the deployment controller, which runs *inside* the platform image): a
    missing config file resolves to defaults (``enabled=False``) rather than
    raising, and a malformed/invalid config file would have already crashed the
    Helix service at startup before any deployment is reconciled. The config
    read is cached from that successful startup load. We therefore accept the
    narrow, largely theoretical fail-open window rather than propagate and block
    deployments on a transient/unexpected error.
    """
    try:
        from nhx.common.config import get_auth_config

        return bool(get_auth_config().enabled)
    except Exception:
        logger.debug("Could not resolve auth config; assuming auth disabled", exc_info=True)
        return False


def platform_access_keys_enabled() -> bool:
    """Return whether platform Scoped Access Keys are enabled.

    Returns ``False`` outside the platform process or on config resolution failure,
    matching :func:`platform_auth_enabled`.
    """
    try:
        from nhx.common.config import get_auth_config

        return bool(get_auth_config().access_keys.enabled)
    except Exception:
        logger.debug("Could not resolve auth config; assuming access keys disabled", exc_info=True)
        return False


async def verified_access_key_claims(token: str) -> dict[str, Any] | None:
    """The claims of ``token`` if it is a Scoped Access Key this platform signed and it hasn't expired.

    Applies the platform's own checks: the signature against its access-key signing keys, the algorithm, issuer,
    audience and lifetime. It doesn't check revocation. ``None`` for any other token, when access keys are off,
    and outside the platform process.

    Raises:
        httpx.HTTPError: The platform's signing keys couldn't be fetched.
    """
    try:
        from nhx.common.auth.access_keys import validate_access_key_token
        from nhx.common.config import get_auth_config
    except ImportError:
        return None
    claims = await validate_access_key_token(get_auth_config(), token)
    return None if claims is None else dict(claims.raw_claims)


def inference_gateway_credential(headers: Mapping[str, str]) -> str | None:
    """The credential an Inference Gateway call carries: ``Authorization: Bearer``, else ``x-api-key``.

    Read the way the platform's auth reads it on gateway routes. ``None`` when the call carries neither, when its
    ``Authorization`` header uses Bearer but is malformed, and outside the platform process.
    """
    try:
        from nhx.common.auth.bearer import MalformedBearerTokenError
        from nhx.common.auth.middleware import API_KEY_HEADER_PATH_PREFIXES, request_bearer_token
    except ImportError:
        return None
    lowered = {name.lower(): value for name, value in headers.items()}
    try:
        return request_bearer_token(API_KEY_HEADER_PATH_PREFIXES[0], lowered)
    except MalformedBearerTokenError:
        return None


def is_service_principal_id(principal_id: str) -> bool:
    """Return True for a well-formed Helix service principal.

    When running in the platform process this delegates to the shared parser.
    Standalone plugin installs use the same reserved ``service:<name>`` shape
    validation without requiring ``nhx-common`` to be installed.
    """
    try:
        from nhx.common.auth import is_service_principal
    except ImportError:
        principal = principal_id.strip()
        if not principal.startswith(_SERVICE_PRINCIPAL_PREFIX):
            return False
        return bool(_SERVICE_NAME_RE.fullmatch(principal.removeprefix(_SERVICE_PRINCIPAL_PREFIX)))
    return is_service_principal(principal_id)


def is_service_identity_id(principal_id: str) -> bool:
    """Return True for a Helix service principal or service account, neither of which may mint Scoped Access Keys."""
    principal = principal_id.strip()
    if principal.startswith(_SERVICE_ACCOUNT_PRINCIPAL_PREFIX):
        return bool(principal.removeprefix(_SERVICE_ACCOUNT_PRINCIPAL_PREFIX).strip())
    return is_service_principal_id(principal)


__all__ = [
    "AuthContext",
    "RuntimeAuthClient",
    "current_auth_client",
    "current_auth_context",
    "inference_gateway_credential",
    "is_service_identity_id",
    "is_service_principal_id",
    "platform_access_keys_enabled",
    "platform_auth_enabled",
    "verified_access_key_claims",
]
