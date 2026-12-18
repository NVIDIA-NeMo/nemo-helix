# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from nhx.common.config import AuthConfig
from nhx.common.config.base import OIDCPublicClientProfile

from .broker_tokens import EXCHANGED_TOKEN_SOURCE_CLAIM, is_broker_access_token_candidate, validate_broker_access_token
from .jwt import JWTValidator
from .models import Principal
from .token_claims import SUBJECT_ALIASES_CLAIM, TokenClaims


class ResolvedTokenKind(StrEnum):
    ACCESS_KEY = "access_key"
    OIDC_ACCESS_TOKEN = "oidc_access_token"
    HELIX_USER_ACCESS_TOKEN = "helix_user_access_token"
    WORKLOAD_ACCESS_TOKEN = "workload_access_token"
    WORKLOAD_SUBJECT_TOKEN = "workload_subject_token"


def _identity_aliases(subject: str, email: str | None) -> list[str]:
    aliases = [subject]
    if email and email not in aliases:
        aliases.append(email)
    return aliases


def _delegated_subject_aliases(claims: TokenClaims) -> list[str]:
    aliases = _identity_aliases(claims.subject, claims.email)
    stored = claims.raw_claims.get(SUBJECT_ALIASES_CLAIM)
    if isinstance(stored, list):
        aliases.extend(alias for alias in stored if isinstance(alias, str) and alias and alias not in aliases)
    return aliases


def _direct_principal_from_claims(claims: TokenClaims) -> Principal:
    return Principal(
        id=claims.subject,
        email=claims.email,
        groups=claims.groups,
        client_profile_id=claims.client_profile_id,
        authz_aliases=_identity_aliases(claims.subject, claims.email),
    )


def _signed_direct_principal_from_claims(claims: TokenClaims) -> Principal:
    account_id = claims.raw_claims.get("nhx_actor_account_id")
    aliases = claims.raw_claims.get("nhx_actor_aliases")
    if not isinstance(account_id, str) or not account_id or not isinstance(aliases, list):
        return _direct_principal_from_claims(claims)
    verified_aliases = [alias for alias in aliases if isinstance(alias, str)]
    if len(verified_aliases) != len(aliases):
        return _direct_principal_from_claims(claims)
    return Principal(
        id=claims.subject,
        account_id=account_id,
        email=claims.email,
        groups=claims.groups,
        client_profile_id=claims.client_profile_id,
        authz_aliases=verified_aliases,
    )


def _workload_access_principal_from_claims(claims: TokenClaims) -> Principal:
    if claims.actor is None:
        return _signed_direct_principal_from_claims(claims)
    subject_account_id = claims.raw_claims.get("nhx_subject_account_id")
    return Principal(
        verified_workload_delegation=True,
        id=claims.actor.subject,
        groups=claims.actor.groups,
        authz_aliases=[claims.actor.subject],
        on_behalf_of=claims.subject,
        on_behalf_of_email=claims.email,
        on_behalf_of_groups=claims.groups,
        on_behalf_of_account_id=subject_account_id if isinstance(subject_account_id, str) else None,
        on_behalf_of_authz_aliases=_delegated_subject_aliases(claims),
    )


@dataclass(frozen=True)
class ResolvedBearerToken:
    claims: TokenClaims
    token_kind: ResolvedTokenKind
    require_api_scope: bool = False

    @property
    def principal(self) -> Principal:
        if self.token_kind == ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN:
            return _signed_direct_principal_from_claims(self.claims)
        if self.token_kind == ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN:
            return _workload_access_principal_from_claims(self.claims)
        return _direct_principal_from_claims(self.claims)

    @property
    def scopes(self) -> list[str]:
        return self.claims.scopes

    @property
    def access_key_resources(self) -> dict[str, list[str]] | None:
        if self.token_kind != ResolvedTokenKind.ACCESS_KEY:
            return None
        metadata = self.claims.raw_claims.get("nhx_access_key")
        if not isinstance(metadata, dict) or "resources" not in metadata:
            return None
        from .access_keys import validate_access_key_resources

        return validate_access_key_resources(metadata["resources"])

    def principal_headers(self) -> dict[str, str]:
        headers = self.principal.get_headers()
        if self.scopes:
            headers["X-NHX-Scopes"] = " ".join(self.scopes)
        return headers


ExtraBearerTokenResolver = Callable[[str], Awaitable[ResolvedBearerToken | None]]


async def resolve_bearer_token(
    config: AuthConfig,
    token: str,
    *,
    jwt_validator: JWTValidator | None = None,
    extra_resolvers: Sequence[ExtraBearerTokenResolver] = (),
    skip_access_key_check: bool = False,
) -> ResolvedBearerToken | None:
    if is_broker_access_token_candidate(token):
        claims = await validate_broker_access_token(config, token)
        if claims is None:
            return None
        return ResolvedBearerToken(
            claims=claims,
            token_kind=ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN,
            require_api_scope=claims.raw_claims.get(EXCHANGED_TOKEN_SOURCE_CLAIM) == "access_token",
        )

    if config.access_keys.enabled and not skip_access_key_check:
        from .access_keys import is_access_key_token_candidate, validate_access_key_token

        access_key_claims = await validate_access_key_token(config, token)
        if access_key_claims is not None:
            return ResolvedBearerToken(claims=access_key_claims, token_kind=ResolvedTokenKind.ACCESS_KEY)
        # validate_access_key_token returns None both for tokens that are not access keys and for
        # access keys that fail validation (bad signature, expired, wrong issuer). Only the former
        # should fall through to the workload and OIDC resolvers; a failed access key is rejected
        # here rather than spending their IdP round-trips on a token that can only be refused.
        if is_access_key_token_candidate(token):
            return None

    for extra_resolver in extra_resolvers:
        resolved = await extra_resolver(token)
        if resolved is not None:
            return resolved

    oidc = config.oidc
    public = oidc.public_client
    if not oidc.enabled and not config.allow_unsigned_jwt:
        return None

    validator = jwt_validator or JWTValidator(config)
    if oidc.enabled and oidc.clients:
        candidate = validator.select_token_client(token)
        selected = oidc.clients_by_issuer.get(candidate) if candidate is not None else None
        if selected is not None and candidate is not None:
            issuer, client_id = candidate
            if not isinstance(selected, OIDCPublicClientProfile) or selected.server_side_sessions:
                return None
            if selected.bearer_token_source == "id_token":
                claims = await validator.validate_direct_id_token(token, client_id=client_id, issuer=issuer)
            else:
                claims = await validator.validate_token(token, allow_introspection=False, require_signature=True)
                if claims is not None and not validator.matches_configured_access_client(claims, client_id, issuer):
                    return None
            if claims is None:
                return None
            return ResolvedBearerToken(
                replace(claims, client_profile_id=selected.id),
                ResolvedTokenKind.OIDC_ACCESS_TOKEN,
                require_api_scope=selected.bearer_token_source == "access_token",
            )

    if (public is not None and public.server_side_sessions) or (
        public is None and (oidc.confidential_client is not None or oidc.clients)
    ):
        return None
    if public is not None and public.bearer_token_source == "id_token":
        claims = await validator.validate_direct_id_token(token, client_id=public.client_id)
        return ResolvedBearerToken(claims, ResolvedTokenKind.OIDC_ACCESS_TOKEN) if claims is not None else None

    oidc_claims = await validator.validate_token(token)
    if oidc_claims is None:
        return None
    raw_claims = oidc_claims.raw_claims
    token_use = raw_claims.get("token_use")
    token_type = raw_claims.get("typ")
    if token_use == "id" or token_type == "ID":
        return None

    audience = raw_claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if (
        oidc.enabled
        and oidc.audience not in audiences
        and any(value in oidc.additional_audiences for value in audiences)
        and not oidc_claims.has_access_token_evidence
    ):
        return None

    if public is not None:
        listed_ids = {client.client_id for client in oidc.clients}
        if listed_ids and validator.has_configured_client_claim(raw_claims):
            return None
        has_access_marker = oidc_claims.verified_access_token_header or token_use == "access" or token_type == "Bearer"
        if not has_access_marker and (
            any(isinstance(value, str) and value in listed_ids for value in audiences)
            or ("nonce" in raw_claims and public.client_id in audiences)
        ):
            return None
    return ResolvedBearerToken(
        claims=oidc_claims,
        token_kind=ResolvedTokenKind.OIDC_ACCESS_TOKEN,
        require_api_scope=config.oidc.enabled,
    )
