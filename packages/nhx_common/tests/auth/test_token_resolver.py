# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import jwt.algorithms
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa
from nhx.common.auth.access_keys import ACCESS_KEY_TOKEN_TYPE, ACCESS_KEY_TOKEN_TYPE_CLAIM
from nhx.common.auth.jwt import JWTValidator
from nhx.common.auth.models import AuthContext, Principal
from nhx.common.auth.token_claims import ActorClaims, TokenClaims
from nhx.common.auth.token_resolver import ResolvedBearerToken, ResolvedTokenKind, resolve_bearer_token
from nhx.common.config import AuthConfig
from nhx.common.config.base import (
    AccessKeyConfig,
    OIDCConfidentialClientConfig,
    OIDCConfig,
    OIDCPublicClientConfig,
    OIDCPublicClientProfile,
    OIDCServerSessionsConfig,
    OIDCTokenSource,
)


def _claims(subject: str = "alice@example.com") -> TokenClaims:
    return TokenClaims(
        subject=subject,
        email=subject,
        groups=["team-ml"],
        scopes=["models:read"],
        raw_claims={"jti": "ak_example"},
    )


def _claims_with_actor() -> TokenClaims:
    return TokenClaims(
        subject="user:alice",
        email="alice@example.test",
        groups=["researchers"],
        scopes=["models.read"],
        raw_claims={
            "sub": "user:alice",
            "email": "alice@example.test",
            "groups": "researchers",
            "act": {"sub": "service:jobs", "groups": "system:serviceaccounts"},
        },
        actor=ActorClaims(subject="service:jobs", groups=["system:serviceaccounts"]),
    )


def test_resolved_token_maps_actor_claims_to_delegated_principal_headers() -> None:
    claims = _claims_with_actor()
    resolved = ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN)

    assert resolved.principal.id == "service:jobs"
    assert resolved.principal.groups == ["system:serviceaccounts"]
    assert resolved.principal.on_behalf_of == "user:alice"
    assert resolved.principal.on_behalf_of_email == "alice@example.test"
    assert resolved.principal.on_behalf_of_groups == ["researchers"]
    assert resolved.principal.effective_principal.id == "user:alice"
    assert resolved.principal_headers() == {
        "X-NHX-Principal-Id": "service:jobs",
        "X-NHX-Principal-Groups": "system:serviceaccounts",
        "X-NHX-Actor-Aliases": "service:jobs",
        "X-NHX-Principal-On-Behalf-Of": "user:alice",
        "X-NHX-Principal-On-Behalf-Of-Groups": "researchers",
        "X-NHX-Principal-On-Behalf-Of-Email": "alice@example.test",
        "X-NHX-Subject-Aliases": "user:alice,alice@example.test",
        "X-NHX-Scopes": "models.read",
    }


@pytest.mark.parametrize("account_id", ["account-alice", None, 123])
def test_delegated_workload_token_subject_account_id(account_id: object) -> None:
    claims = _claims_with_actor()
    claims.raw_claims["nhx_subject_account_id"] = account_id
    resolved = ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN)
    principal = resolved.principal
    expected = account_id if isinstance(account_id, str) else None
    assert principal.on_behalf_of_account_id == expected
    assert principal.effective_principal.account_id == expected
    assert principal.account_id is None
    assert resolved.principal_headers().get("X-NHX-Subject-Account-Id") == expected


def test_helix_user_access_token_preserves_the_direct_signed_principal() -> None:
    claims = _claims_with_actor()
    claims.raw_claims.update(
        {
            "nhx_actor_account_id": "account-1",
            "nhx_actor_aliases": ["user:alice", "alice@example.test", "legacy-alice"],
        }
    )

    principal = ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.HELIX_USER_ACCESS_TOKEN).principal

    assert principal.id == "user:alice"
    assert principal.email == "alice@example.test"
    assert principal.groups == ["researchers"]
    assert principal.account_id == "account-1"
    assert principal.authz_aliases == ["user:alice", "alice@example.test", "legacy-alice"]
    assert principal.on_behalf_of is None
    assert not principal.verified_workload_delegation


def test_workload_access_token_preserves_signed_account_context() -> None:
    claims = TokenClaims(
        subject="user:alice",
        email="alice@example.test",
        groups=["researchers"],
        scopes=[],
        raw_claims={
            "sub": "user:alice",
            "nhx_actor_account_id": "account-1",
            "nhx_actor_aliases": ["user:alice", "alice@example.test"],
        },
    )

    principal = ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN).principal

    assert principal.id == "user:alice"
    assert principal.account_id == "account-1"
    assert principal.authz_aliases == ["user:alice", "alice@example.test"]


@pytest.mark.parametrize(
    "aliases,expected",
    [
        (["legacy-alice", "user:alice"], ["user:alice", "alice@example.test", "legacy-alice"]),
        (None, ["user:alice", "alice@example.test"]),
        ("legacy-alice", ["user:alice", "alice@example.test"]),
        (["legacy-alice", 123], ["user:alice", "alice@example.test", "legacy-alice"]),
        (["", "legacy-alice", "legacy-alice"], ["user:alice", "alice@example.test", "legacy-alice"]),
    ],
)
def test_delegated_workload_token_subject_aliases(aliases: object, expected: list[str]) -> None:
    claims = _claims_with_actor()
    claims.raw_claims["nhx_subject_aliases"] = aliases

    principal = ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN).principal

    assert principal.authz_aliases == ["service:jobs"]
    assert principal.on_behalf_of_authz_aliases == expected


@pytest.mark.parametrize(
    "token_kind",
    [ResolvedTokenKind.OIDC_ACCESS_TOKEN, ResolvedTokenKind.ACCESS_KEY, ResolvedTokenKind.WORKLOAD_SUBJECT_TOKEN],
)
def test_non_workload_access_tokens_ignore_actor_claims(token_kind: ResolvedTokenKind) -> None:
    claims = _claims_with_actor()
    claims.raw_claims["nhx_subject_account_id"] = "account-alice"
    claims.raw_claims["nhx_subject_aliases"] = ["legacy-alice"]
    resolved = ResolvedBearerToken(claims=claims, token_kind=token_kind)

    principal = resolved.principal

    assert principal.id == "user:alice"
    assert principal.email == "alice@example.test"
    assert principal.groups == ["researchers"]
    assert principal.on_behalf_of is None
    assert principal.account_id is None
    assert principal.on_behalf_of_account_id is None
    assert principal.on_behalf_of_email is None
    assert principal.on_behalf_of_groups is None
    assert resolved.principal_headers() == {
        "X-NHX-Principal-Id": "user:alice",
        "X-NHX-Principal-Email": "alice@example.test",
        "X-NHX-Principal-Groups": "researchers",
        "X-NHX-Actor-Aliases": "user:alice,alice@example.test",
        "X-NHX-Scopes": "models.read",
    }


@pytest.mark.asyncio
async def test_resolver_skips_access_key_validator_when_access_keys_are_disabled() -> None:
    config = AuthConfig(
        enabled=True,
        access_keys=AccessKeyConfig(enabled=False),
        oidc=OIDCConfig(enabled=False),
    )

    with patch("nhx.common.auth.access_keys.validate_access_key_token") as validate_access_key:
        resolved = await resolve_bearer_token(config, "bearer-token")

    assert resolved is None
    validate_access_key.assert_not_called()


@pytest.mark.asyncio
async def test_resolver_uses_access_key_validator_when_access_keys_are_enabled() -> None:
    config = AuthConfig(
        enabled=True,
        access_keys=AccessKeyConfig(enabled=True),
        oidc=OIDCConfig(enabled=False),
    )
    claims = _claims()

    with patch(
        "nhx.common.auth.access_keys.validate_access_key_token",
        new=AsyncMock(return_value=claims),
    ) as validate_access_key:
        resolved = await resolve_bearer_token(config, "scoped-access-key")

    assert resolved == ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.ACCESS_KEY)
    assert resolved is not None
    assert resolved.principal.id == "alice@example.com"
    assert resolved.principal_headers() == {
        "X-NHX-Principal-Id": "alice@example.com",
        "X-NHX-Principal-Email": "alice@example.com",
        "X-NHX-Principal-Groups": "team-ml",
        "X-NHX-Actor-Aliases": "alice@example.com",
        "X-NHX-Scopes": "models:read",
    }
    validate_access_key.assert_awaited_once_with(config, "scoped-access-key")


@pytest.mark.asyncio
async def test_resolver_uses_extra_resolvers_before_oidc() -> None:
    config = AuthConfig(
        enabled=True,
        access_keys=AccessKeyConfig(enabled=False),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=OIDCPublicClientConfig(client_id="nemo-helix-cli"),
        ),
    )
    workload_claims = _claims("system:serviceaccount:nemo:job")
    extra_resolver = AsyncMock(
        return_value=ResolvedBearerToken(
            claims=workload_claims,
            token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN,
        )
    )
    jwt_validator = MagicMock()

    resolved = await resolve_bearer_token(
        config,
        "workload-token",
        jwt_validator=jwt_validator,
        extra_resolvers=[extra_resolver],
    )

    assert resolved == ResolvedBearerToken(claims=workload_claims, token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN)
    extra_resolver.assert_awaited_once_with("workload-token")
    jwt_validator.validate_token.assert_not_called()


@pytest.mark.asyncio
async def test_resolver_falls_back_to_oidc_validator() -> None:
    config = AuthConfig(
        enabled=True,
        access_keys=AccessKeyConfig(enabled=True),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=OIDCPublicClientConfig(client_id="nemo-helix-cli"),
        ),
    )
    oidc_claims = _claims("bob@example.com")
    jwt_validator = MagicMock()
    jwt_validator.validate_token = AsyncMock(return_value=oidc_claims)

    with patch(
        "nhx.common.auth.access_keys.validate_access_key_token",
        new=AsyncMock(return_value=None),
    ):
        resolved = await resolve_bearer_token(config, "oidc-token", jwt_validator=jwt_validator)

    assert resolved == ResolvedBearerToken(
        claims=oidc_claims, token_kind=ResolvedTokenKind.OIDC_ACCESS_TOKEN, require_api_scope=True
    )
    jwt_validator.validate_token.assert_awaited_once_with("oidc-token")


@pytest.mark.parametrize(
    "client_claims",
    [
        {},
        {"client_id": "nemo-helix-cli"},
        {"client_id": "nemo-setup"},
        {"client_id": "nemo-helix-web"},
        {"azp": "nemo-helix-web"},
        {"appid": "nemo-helix-web"},
        {"client_id": None},
    ],
)
@pytest.mark.parametrize("mixed_profiles", [False, True])
@pytest.mark.asyncio
async def test_direct_access_token_authorization_does_not_depend_on_client_claims(
    client_claims: dict[str, str | None], mixed_profiles: bool
) -> None:
    config = AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=OIDCPublicClientConfig(client_id="nemo-helix-cli"),
        ),
    )
    if mixed_profiles:
        config.oidc.confidential_client = OIDCConfidentialClientConfig(
            client_id="nemo-helix-web",
            client_secret_env_var="OIDC_CLIENT_SECRET",
            login_redirect_uri="https://helix.example.com/apis/auth/v2/login/callback",
        )
        config.oidc.server_sessions = OIDCServerSessionsConfig(encryption_key_env_var="OIDC_SESSION_KEY")

    oidc_claims = _claims()
    oidc_claims.raw_claims.update(client_claims)
    validator = AsyncMock(spec=JWTValidator)
    validator.validate_token.return_value = oidc_claims

    resolved = await resolve_bearer_token(config, "oidc-token", jwt_validator=validator)

    assert resolved == ResolvedBearerToken(
        claims=oidc_claims, token_kind=ResolvedTokenKind.OIDC_ACCESS_TOKEN, require_api_scope=True
    )


@pytest.mark.parametrize(
    ("claims", "accepted"),
    [
        ({"aud": "test-audience", "nonce": "signin-nonce"}, True),
        ({"aud": ["nemo-helix-cli", "test-audience"], "nonce": "signin-nonce", "typ": "Bearer"}, True),
        ({"aud": "nemo-helix-cli", "nonce": "signin-nonce", "token_use": "access"}, True),
        ({"aud": ["nemo-helix-cli", "test-audience"], "nonce": "signin-nonce"}, False),
        ({"aud": "nemo-helix-cli", "nonce": "signin-nonce"}, False),
        ({"aud": "test-audience", "token_use": "id"}, False),
        ({"aud": "test-audience", "typ": "ID"}, False),
    ],
)
@pytest.mark.asyncio
async def test_direct_public_access_token_checks_nonce_with_the_client_audience(
    claims: dict[str, str | list[str]], accepted: bool
) -> None:
    config = AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            additional_audiences=["nemo-helix-cli"],
            issuer="https://sso.example.com",
            public_client=OIDCPublicClientConfig(client_id="nemo-helix-cli"),
        ),
    )
    oidc_claims = _claims()
    oidc_claims.raw_claims.update(claims)
    validator = AsyncMock(spec=JWTValidator)
    validator.validate_token.return_value = oidc_claims

    resolved = await resolve_bearer_token(config, "oidc-token", jwt_validator=validator)
    assert (resolved is not None) is accepted


@pytest.mark.asyncio
async def test_mixed_oidc_rejects_a_signed_broker_login_id_token_and_accepts_a_nonce_bearing_access_token() -> None:
    config = AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            jwks_uri="https://sso.example.com/jwks",
            public_client=OIDCPublicClientConfig(client_id="nemo-helix-cli"),
            confidential_client=OIDCConfidentialClientConfig(
                client_id="nemo-helix-web",
                client_secret_env_var="OIDC_CLIENT_SECRET",
                login_redirect_uri="https://helix.example.com/apis/auth/v2/login/callback",
                bearer_token_source="id_token",
            ),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="OIDC_SESSION_KEY"),
        ),
    )
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    jwk["kid"] = "test-signing-key"
    now = int(time.time())
    claims = {"iss": config.oidc.issuer, "sub": "alice", "iat": now, "exp": now + 60, "nonce": "signin-nonce"}
    access_token = jwt.encode(
        dict(claims, aud="test-audience", azp="nemo-helix-cli", typ="Bearer"),
        signing_key,
        algorithm="RS256",
        headers={"kid": jwk["kid"]},
    )
    broker_id_token = jwt.encode(
        dict(claims, aud=["nemo-helix-web", "test-audience"]),
        signing_key,
        algorithm="RS256",
        headers={"kid": jwk["kid"]},
    )

    with respx.mock:
        respx.get("https://sso.example.com/jwks").respond(200, json={"keys": [jwk]})
        validator = JWTValidator(config)
        assert await validator.validate_token(broker_id_token) is None
        assert await resolve_bearer_token(config, broker_id_token, jwt_validator=validator) is None
        resolved = await resolve_bearer_token(config, access_token, jwt_validator=validator)
        for invalid_claim in ({"aud": "other-api"}, {"iss": "https://other.example.com"}):
            invalid_access_token = jwt.encode(
                dict(claims, aud="test-audience", typ="Bearer") | invalid_claim,
                signing_key,
                algorithm="RS256",
                headers={"kid": jwk["kid"]},
            )
            assert await resolve_bearer_token(config, invalid_access_token, jwt_validator=validator) is None

    assert resolved is not None
    assert resolved.token_kind == ResolvedTokenKind.OIDC_ACCESS_TOKEN


@pytest.mark.parametrize("scope_claim", ["scope", "scp"])
@pytest.mark.asyncio
async def test_direct_id_mode_rejects_a_signed_scoped_access_jwt(scope_claim: str) -> None:
    public = OIDCPublicClientConfig(client_id="public-client", bearer_token_source="id_token")
    config = AuthConfig(
        oidc=OIDCConfig(
            enabled=True,
            issuer="https://sso.example.com",
            audience=public.client_id,
            jwks_uri="https://sso.example.com/jwks",
            public_client=public,
        )
    )
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = dict(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True), kid="signing-key")
    now = int(time.time())
    claims = {"iss": config.oidc.issuer, "sub": "alice", "aud": public.client_id, "iat": now, "exp": now + 60}
    headers = {"kid": "signing-key", "typ": "JWT"}
    id_token = jwt.encode(claims, signing_key, algorithm="RS256", headers=headers)
    access_token = jwt.encode({**claims, scope_claim: "platform:read"}, signing_key, algorithm="RS256", headers=headers)

    with respx.mock:
        respx.get("https://sso.example.com/jwks").respond(200, json={"keys": [jwk]})
        validator = JWTValidator(config)
        assert await resolve_bearer_token(config, id_token, jwt_validator=validator) is not None
        assert await resolve_bearer_token(config, access_token, jwt_validator=validator) is None

        public.bearer_token_source = "access_token"
        resolved = await resolve_bearer_token(config, access_token, jwt_validator=validator)
        assert resolved is not None
        assert resolved.scopes == ["platform:read"]


@pytest.mark.asyncio
async def test_access_token_audience_does_not_select_a_named_id_token_profile() -> None:
    issuer = "https://sso.example.com"
    jwks_url = f"{issuer}/jwks"
    config = AuthConfig(
        oidc=OIDCConfig(
            enabled=True,
            issuer=issuer,
            audience="reporting-cli",
            jwks_uri=jwks_url,
            public_client=OIDCPublicClientConfig(client_id="helix-cli"),
            clients=[
                OIDCPublicClientProfile(
                    type="public", client_id="reporting-cli", bearer_token_source="id_token", id="reporting"
                )
            ],
        )
    )
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = dict(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True), kid="signing-key")
    now = int(time.time())
    claims = {"iss": issuer, "aud": "reporting-cli", "sub": "alice", "iat": now, "exp": now + 60}

    with respx.mock:
        respx.get(jwks_url).respond(200, json={"keys": [jwk]})
        validator = JWTValidator(config)
        for headers, markers in (
            ({"typ": "at+jwt"}, {}),
            ({"typ": "application/at+jwt"}, {}),
            ({}, {"token_use": "access"}),
            ({}, {"typ": "Bearer"}),
        ):
            signed_headers = {"kid": "signing-key", **headers}
            access_claims = {**claims, **markers, "scp": "platform:read"}
            token = jwt.encode(access_claims, signing_key, algorithm="RS256", headers=signed_headers)
            resolved = await resolve_bearer_token(config, token, jwt_validator=validator)
            assert resolved is not None and resolved.require_api_scope
            assert resolved.principal.client_profile_id is None

            explicit_client_token = jwt.encode(
                {**access_claims, "azp": "reporting-cli"}, signing_key, algorithm="RS256", headers=signed_headers
            )
            assert await resolve_bearer_token(config, explicit_client_token, jwt_validator=validator) is None

        id_token = jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "signing-key"})
        resolved = await resolve_bearer_token(config, id_token, jwt_validator=validator)
        assert resolved is not None and not resolved.require_api_scope
        assert resolved.principal.client_profile_id == "reporting"


@pytest.mark.parametrize("public_source", ["id_token", "access_token"])
async def test_named_id_token_client_coexists_with_public_client_shorthand(public_source: OIDCTokenSource) -> None:
    public = OIDCPublicClientConfig(client_id="helix-cli", bearer_token_source=public_source)
    additional_issuer = "https://sso.example.com/alternate"
    config = AuthConfig(
        oidc=OIDCConfig(
            enabled=True,
            issuer="https://sso.example.com",
            audience="s:helix",
            additional_audiences=["external-cli"],
            clients=[
                OIDCPublicClientProfile(
                    type="public",
                    client_id="reporting-cli",
                    bearer_token_source="id_token",
                    id="reporting",
                    audiences=["s:reporting"],
                    issuers=["https://sso.example.com"],
                ),
                OIDCPublicClientProfile(
                    type="public",
                    client_id="reporting-cli",
                    bearer_token_source="id_token",
                    id="reporting-alternate",
                    audiences=["s:reporting-alternate"],
                    issuers=[additional_issuer],
                ),
                OIDCPublicClientProfile(
                    type="public",
                    client_id="other-cli",
                    bearer_token_source="id_token",
                    audiences=["s:other"],
                ),
                OIDCPublicClientProfile(type="public", client_id="integration-cli", id="integration"),
            ],
            additional_issuers=[additional_issuer],
            jwks_uri="https://sso.example.com/jwks",
            public_client=public,
        )
    )
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = dict(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True), kid="signing-key")
    now = int(time.time())
    base = {"iss": config.oidc.issuer, "sub": "alice", "iat": now, "exp": now + 60}

    def id_token(**claims: object) -> str:
        return jwt.encode({**base, **claims}, signing_key, algorithm="RS256", headers={"kid": "signing-key"})

    helix = id_token(aud=["helix-cli", "s:helix"], azp="helix-cli")
    reporting = id_token(aud=["reporting-cli", "s:reporting"], azp="reporting-cli")
    refused = {
        "unlisted issuer": id_token(iss="https://sso.example.com/unlisted", aud="helix-cli"),
        "client only in additional audiences": id_token(aud="external-cli", azp="external-cli", token_use="id"),
        "unmarked ID token in additional audiences": id_token(aud="external-cli", azp="external-cli"),
        "cross-issuer service": id_token(
            iss=additional_issuer, aud=["reporting-cli", "s:reporting"], azp="reporting-cli"
        ),
        "cross-client service": id_token(aud=["reporting-cli", "s:other"], azp="reporting-cli"),
        "ambiguous client": id_token(aud=["reporting-cli", "other-cli"]),
        "access client with wrong audience": id_token(aud="external-cli", azp="integration-cli", scp="platform:read"),
        "unlisted extra audience": id_token(aud=["reporting-cli", "s:reporting", "s:other"], azp="reporting-cli"),
        "azp names another client": id_token(aud=["reporting-cli", "s:reporting"], azp="other-cli"),
        "azp names a client not in aud": id_token(aud=["reporting-cli"], azp="helix-cli"),
        "carries a grant": id_token(aud=["reporting-cli", "s:reporting"], azp="reporting-cli", scope="openid"),
        "client claims disagree": id_token(
            aud=["reporting-cli", "s:reporting"], client_id="reporting-cli", appid="s:reporting"
        ),
    }

    with respx.mock:
        respx.get("https://sso.example.com/jwks").respond(200, json={"keys": [jwk]})
        validator = JWTValidator(config)
        for token, profile_id in (
            (reporting, "reporting"),
            (
                id_token(iss=additional_issuer, aud=["reporting-cli", "s:reporting-alternate"], azp="reporting-cli"),
                "reporting-alternate",
            ),
            (id_token(aud=["reporting-cli", "s:reporting"], client_id="reporting-cli"), "reporting"),
            (id_token(aud=["reporting-cli", "s:reporting"], appid="reporting-cli"), "reporting"),
        ):
            resolved = await resolve_bearer_token(config, token, jwt_validator=validator)
            assert resolved is not None
            assert resolved.claims.subject == "alice"
            principal = Principal.from_headers(resolved.principal_headers())
            assert principal is not None
            context = AuthContext.from_principal(principal)
            assert context.client_profile_id == profile_id
            assert context.to_principal().client_profile_id == profile_id
        for reason, token in refused.items():
            assert await resolve_bearer_token(config, token, jwt_validator=validator) is None, reason

        login_nonce = "browser-login"
        primary_login = id_token(aud="helix-cli", nonce=login_nonce)
        additional_login = id_token(iss=additional_issuer, aud="helix-cli", nonce=login_nonce)
        assert await validator.validate_login_id_token(primary_login, client_id="helix-cli", nonce=login_nonce)
        assert (
            await validator.validate_login_id_token(additional_login, client_id="helix-cli", nonce=login_nonce) is None
        )

        if public_source == "access_token":
            extra_audience_access = id_token(aud="external-cli", azp="external-cli", scp="platform:read")
            resolved = await resolve_bearer_token(config, extra_audience_access, jwt_validator=validator)
            assert resolved is not None and resolved.require_api_scope
            assert resolved.scopes == ["platform:read"]

        named_access = id_token(aud="s:helix", azp="integration-cli", scp="platform:read")
        resolved = await resolve_bearer_token(config, named_access, jwt_validator=validator)
        assert resolved is not None and resolved.require_api_scope
        assert resolved.principal.client_profile_id == "integration"

        public_token = helix if public_source == "id_token" else id_token(aud="s:helix", scp="platform:read")
        resolved = await resolve_bearer_token(config, public_token, jwt_validator=validator)
        assert resolved is not None
        assert resolved.require_api_scope == (public_source == "access_token")
        assert resolved.principal.client_profile_id is None
        config.oidc.clients = []
        assert await resolve_bearer_token(config, reporting, jwt_validator=validator) is None


@pytest.mark.parametrize(
    ("header_type", "marker_claims"),
    [
        ("at+jwt", {}),
        ("application/at+jwt", {}),
        ("at+JWT", {}),
        ("JWT", {"typ": "Bearer"}),
        ("JWT", {"token_use": "access"}),
    ],
)
@pytest.mark.asyncio
async def test_signed_access_token_handles_overlapping_login_audiences(
    header_type: str, marker_claims: dict[str, str]
) -> None:
    public = OIDCPublicClientConfig(client_id="nemo-helix-cli")
    broker = OIDCConfidentialClientConfig(
        client_id="nemo-helix-web",
        client_secret_env_var="OIDC_CLIENT_SECRET",
        login_redirect_uri="https://helix.example.com/apis/auth/v2/login/callback",
        bearer_token_source="id_token",
    )
    config = AuthConfig(
        enabled=True,
        allow_unsigned_jwt=True,
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            jwks_uri="https://sso.example.com/jwks",
            public_client=public,
            confidential_client=broker,
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="OIDC_SESSION_KEY"),
        ),
    )
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    jwk["kid"] = "test-signing-key"
    now = int(time.time())
    claims = {"iss": config.oidc.issuer, "sub": "alice", "iat": now, "exp": now + 60, "nonce": "signin-nonce"}
    headers = {"kid": "test-signing-key", "typ": header_type}
    public_token = jwt.encode(
        dict(claims, aud=["test-audience", public.client_id], **marker_claims),
        signing_key,
        algorithm="RS256",
        headers=headers,
    )
    broker_claims = dict(claims, aud=["test-audience", broker.client_id], **marker_claims)
    broker_audience_token = jwt.encode(broker_claims, signing_key, algorithm="RS256", headers=headers)
    unsigned = jwt.encode(broker_claims, "", algorithm="none", headers=headers)
    explicitly_id = jwt.encode({**broker_claims, "token_use": "id"}, signing_key, algorithm="RS256", headers=headers)
    tampered_token = ".".join([*broker_audience_token.split(".")[:2], public_token.split(".")[-1]])

    with respx.mock:
        respx.get("https://sso.example.com/jwks").respond(200, json={"keys": [jwk]})
        validator = JWTValidator(config)
        with patch.object(validator, "_resolve_opaque_token", AsyncMock(return_value=_claims())) as introspect:
            assert await resolve_bearer_token(config, tampered_token, jwt_validator=validator) is None
            assert await resolve_bearer_token(config, unsigned, jwt_validator=validator) is None
            assert await resolve_bearer_token(config, explicitly_id, jwt_validator=validator) is None
            introspect.assert_not_awaited()

        assert await resolve_bearer_token(config, public_token, jwt_validator=validator) is not None
        assert await resolve_bearer_token(config, broker_audience_token, jwt_validator=validator) is not None
        public.bearer_token_source = "id_token"
        assert await resolve_bearer_token(config, public_token, jwt_validator=validator) is None


@pytest.mark.asyncio
async def test_resolver_rejects_an_invalid_access_key_without_trying_other_issuers() -> None:
    """A token that names itself an access key is rejected outright when it fails validation.

    Falling through costs the workload and OIDC resolvers' IdP round-trips, which pushed the
    gateway's ext-authz callout past its timeout and turned a 401 into a 503.
    """
    config = AuthConfig(
        enabled=True,
        access_keys=AccessKeyConfig(enabled=True),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=OIDCPublicClientConfig(client_id="nemo-helix-cli"),
        ),
    )
    tampered_access_key = jwt.encode(
        {ACCESS_KEY_TOKEN_TYPE_CLAIM: ACCESS_KEY_TOKEN_TYPE, "jti": "ak_" + "a" * 32, "sub": "alice@example.com"},
        key="",
        algorithm="none",
    )
    extra_resolver = AsyncMock(return_value=None)
    jwt_validator = MagicMock()
    jwt_validator.validate_token = AsyncMock(return_value=_claims())

    with patch(
        "nhx.common.auth.access_keys.validate_access_key_token",
        new=AsyncMock(return_value=None),
    ):
        resolved = await resolve_bearer_token(
            config,
            tampered_access_key,
            jwt_validator=jwt_validator,
            extra_resolvers=[extra_resolver],
        )

    assert resolved is None
    extra_resolver.assert_not_called()
    jwt_validator.validate_token.assert_not_called()
