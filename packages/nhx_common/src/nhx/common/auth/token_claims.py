# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Auth claim projection from decoded JWT payloads."""

import logging
from dataclasses import dataclass
from typing import cast

from nemo_helix_plugin.auth import ServiceAttributes
from nemo_helix_plugin.client.oidc import strip_scope_prefix
from nhx.common.config import AuthConfig

from .json_payload import JsonObject

SUBJECT_ALIASES_CLAIM = "nhx_subject_aliases"
#: Namespaces no Job grant may use: ``auth`` holds the exchange's own metadata (``auth.delegation_id``), and
#: ``jobs`` is the controller's own identity, which no service creating a Job for a user may vouch as.
RESERVED_SERVICE_ATTRIBUTE_NAMESPACES = frozenset({"auth", "jobs"})


def service_attributes_claim(
    grant: ServiceAttributes, *, delegation_id: str | None = None, verified_job_workspace: str | None = None
) -> ServiceAttributes | None:
    """Combine a stored grant with issuer-owned attributes for a workload token."""
    claim = {name: value for name, value in grant.items() if name not in RESERVED_SERVICE_ATTRIBUTE_NAMESPACES}
    if delegation_id is not None:
        claim["auth"] = {"delegation_id": delegation_id}
    if verified_job_workspace is not None:
        claim["jobs"] = {"workspace": verified_job_workspace}
    return claim or None


logger = logging.getLogger(__name__)


@dataclass
class ActorClaims:
    """Validated RFC 8693 actor claims."""

    subject: str
    groups: list[str]


@dataclass
class TokenClaims:
    """Validated token claims."""

    subject: str
    email: str | None
    groups: list[str]
    scopes: list[str]
    raw_claims: JsonObject
    actor: ActorClaims | None = None
    verified_access_token_header: bool = False
    client_profile_id: str | None = None

    @property
    def has_access_token_evidence(self) -> bool:
        """Check verified token type markers or a scope grant without an ID-token nonce."""
        return (
            self.verified_access_token_header
            or self.raw_claims.get("token_use") == "access"
            or self.raw_claims.get("typ") == "Bearer"
            or (bool(self.scopes) and "nonce" not in self.raw_claims)
        )


def groups_from_claim(value: object) -> list[str]:
    """Parse a groups JWT claim that may be a comma-separated string, list, or role map."""
    if isinstance(value, str):
        return [g.strip() for g in value.split(",") if g.strip()]
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    if isinstance(value, dict):
        return [key.strip() for key in value if isinstance(key, str) and key.strip()]
    return []


def scopes_from_claim(value: object) -> list[str]:
    """Parse a scopes JWT claim that may be whitespace-delimited or a list."""
    if isinstance(value, str):
        return value.split()
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return []


def email_verified_from_claim(value: object) -> bool:
    """Interpret an `email_verified` claim; IdPs send a bool or the strings "true"/"false"."""
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.strip().lower() == "true"


def trusted_email_from_claims(config: AuthConfig, claims: JsonObject) -> str | None:
    """Return the email claim only if it may be used as an identity.

    Email is a role-binding alias, so an unverified (user-editable) value must not become one.
    `email_verified` attests only to the standard `email` claim, so a different configured
    `email_claim` is trusted only when it equals that verified standard value.
    """
    oidc = config.oidc
    email_value = claims.get(oidc.email_claim)
    if not isinstance(email_value, str):
        return None
    if not oidc.require_verified_email:
        return email_value
    if not email_verified_from_claim(claims.get("email_verified")):
        return None
    if oidc.email_claim != "email" and claims.get("email") != email_value:
        return None
    return email_value


def is_unverified_email_subject(config: AuthConfig, subject_claim: str, claims: JsonObject) -> bool:
    """Return True when the claim selected as the subject is an email that is not verified.

    Applies the same rule as `trusted_email_from_claims`: the flag must be set, and a custom claim
    must equal the verified standard `email`.
    """
    oidc = config.oidc
    if not oidc.require_verified_email or subject_claim not in {"email", oidc.email_claim}:
        return False
    if not email_verified_from_claim(claims.get("email_verified")):
        return True
    return subject_claim != "email" and claims.get("email") != claims.get(subject_claim)


class TokenClaimsExtractor:
    """Project decoded JWT claim objects into explicit auth claim types."""

    def __init__(self, config: AuthConfig):
        self.config = config

    def extract(self, claims: JsonObject) -> TokenClaims | None:
        """Extract principal information and scopes from claims."""
        subject = claims.get(self.config.oidc.subject_claim, claims.get("sub"))
        if not isinstance(subject, str) or not subject:
            logger.warning("Token is missing a valid subject claim")
            return None

        email = trusted_email_from_claims(self.config, claims)
        subject_claim = self.config.oidc.subject_claim if self.config.oidc.subject_claim in claims else "sub"
        if is_unverified_email_subject(self.config, subject_claim, claims):
            logger.warning("Token subject is an unverified email claim; rejecting")
            return None

        scopes = scopes_from_claim(claims.get("scope") or claims.get("scp"))
        prefix = self.config.oidc.effective_scope_prefix
        if prefix:
            scopes = [strip_scope_prefix(scope, prefix) for scope in scopes]

        return TokenClaims(
            subject=subject,
            email=email,
            groups=self.groups_from_claims(claims),
            scopes=scopes,
            raw_claims=claims,
            actor=self.actor_from_claims(claims),
        )

    def groups_from_claims(self, claims: JsonObject) -> list[str]:
        """Extract normalized groups from configured or legacy fallback claims."""
        for claim_name in [self.config.oidc.groups_claim, "cognito:groups"]:
            if claim_name not in claims:
                continue
            return groups_from_claim(claims[claim_name])
        return []

    def actor_from_claims(self, claims: JsonObject) -> ActorClaims | None:
        """Extract RFC 8693 act claims when a valid actor subject is present."""
        actor_claims_value = claims.get("act")
        if not isinstance(actor_claims_value, dict):
            return None
        actor_claims = cast(JsonObject, actor_claims_value)

        actor_subject = actor_claims.get("sub")
        if not isinstance(actor_subject, str):
            return None

        actor_subject = actor_subject.strip()
        if not actor_subject:
            return None

        return ActorClaims(
            subject=actor_subject,
            groups=self.groups_from_claims(actor_claims),
        )
