# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import nhx.common.auth.signing_keys as signing_keys_mod
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import ECAlgorithm, RSAAlgorithm
from nemo_helix_plugin.auth import AuthContext as PluginAuthContext
from nhx.common.auth import Principal
from nhx.common.auth.signing_keys import RSASigningKeyCache
from nhx.common.auth.token_resolver import resolve_bearer_token
from nhx.common.auth.workload_delegations import (
    DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE,
    WorkloadDelegationEntity,
    WorkloadDelegationScope,
    create_opaque_docker_proof_token,
    docker_delegation_name,
    docker_workload_delegation_name,
    kubernetes_pod_uid_delegation_name,
    reference_delegation_name,
)
from nhx.common.auth.workload_tokens import resolve_workload_access_token
from nhx.common.config import AuthConfig, Configuration
from nhx.common.config.base import (
    AccessKeyConfig,
    OIDCConfidentialClientConfig,
    OIDCConfig,
    OIDCPublicClientConfig,
    OIDCServerSessionsConfig,
    OIDCWorkloadConfig,
    TokenSigningConfig,
)
from nhx.common.entities import SYSTEM_WORKSPACE, EntityNotFoundError
from nhx.core.auth.api.v2 import workload_token_exchange as exchange
from nhx.core.auth.app.embedded_pdp import evaluate, set_policy_data
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.auth.service import AuthService
from nhx.core.entities.app.repository import AccountIdentityStore
from nhx.core.entities.app.repository.account_identity import AccountIdentityRecord
from pydantic import ValidationError


@pytest.fixture(autouse=True)
def _clear_config_overrides():
    yield
    Configuration.clear_overrides()


@pytest.fixture
def oidc_exchange_identity_store(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    store = AsyncMock(spec=AccountIdentityStore)

    async def resolve_identity(*, issuer: str, subject: str, **kwargs: object) -> AccountIdentityRecord:
        return AccountIdentityRecord(
            account_id=f"account-for-{issuer}-{subject}",
            account_type="user",
            identity_id="provider-identity",
            issuer=issuer,
            subject=subject,
        )

    store.resolve_or_materialize.side_effect = resolve_identity
    monkeypatch.setattr(exchange, "get_account_session_maker", AsyncMock())
    monkeypatch.setattr(exchange, "AccountIdentityStore", lambda _session_maker: store)
    return store


@pytest.fixture
def exchange_service() -> exchange.WorkloadTokenExchangeService:
    return exchange.WorkloadTokenExchangeService()


class _FakeEntityClient:
    def __init__(self) -> None:
        self.entities: dict[str, WorkloadDelegationEntity] = {}
        self.get_calls: list[str] = []

    async def get(
        self,
        entity_type: type[WorkloadDelegationEntity],
        name: str,
        *,
        workspace: str,
    ) -> WorkloadDelegationEntity:
        self.get_calls.append(name)
        assert entity_type is WorkloadDelegationEntity
        assert workspace == SYSTEM_WORKSPACE
        try:
            return self.entities[name]
        except KeyError as exc:
            raise EntityNotFoundError(f"Entity '{name}' not found") from exc


@pytest.fixture
def entity_client() -> _FakeEntityClient:
    return _FakeEntityClient()


@pytest.fixture
def workload_signing_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _private_key_pem(private_key: rsa.RSAPrivateKey) -> str:
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


def _workload(config: AuthConfig) -> OIDCWorkloadConfig:
    assert config.oidc.workload is not None
    return config.oidc.workload


def _openapi(client: TestClient) -> dict[str, Any]:
    app = client.app
    assert isinstance(app, FastAPI)
    return app.openapi()


def _exchange_form(
    subject_token: str,
    *,
    subject_token_type: str = exchange.JWT_TOKEN_TYPE,
    audience: str | None = None,
    scope: str | None = None,
) -> dict[str, str]:
    data = {
        "grant_type": exchange.TOKEN_EXCHANGE_GRANT_TYPE,
        "client_id": "nemo-helix-workload",
        "subject_token": subject_token,
        "subject_token_type": subject_token_type,
    }
    if audience is not None:
        data["audience"] = audience
    if scope is not None:
        data["scope"] = scope
    return data


def _post_form_items(client: TestClient, items: list[tuple[str, str]]) -> Any:
    return client.post(
        "/token",
        content=urlencode(items),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


def _decode_access_token(
    token: str,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    *,
    audience: str = "nemo-helix",
) -> dict[str, Any]:
    signing_key = exchange_service.workload_signing_key(exchange_config)
    return exchange.jwt.decode(token, signing_key.public_key, algorithms=["RS256"], audience=audience)


def _docker_delegation_name() -> str:
    return docker_delegation_name(
        workload_workspace="default",
        job_id="job-123",
        attempt_id="attempt-1",
        step_id="step-a",
    )


def _delegation_entity(**overrides: Any) -> WorkloadDelegationEntity:
    delegation_name = _docker_delegation_name()
    entity = WorkloadDelegationEntity(
        name=delegation_name,
        workspace=SYSTEM_WORKSPACE,
        workload_subject=delegation_name,
        workload_audience="nemo-helix",
        workload_workspace="default",
        job_id="job-123",
        job_uid="immutable-job-id",
        attempt_id="attempt-1",
        step_id="step-a",
        auth_context=PluginAuthContext.from_principal(
            Principal(id="creator@example.com", email="creator@example.com", groups=["workspace-editors"])
        ),
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
    )
    entity._id = "workload_delegation-test-id"
    return entity.model_copy(update=overrides)


def _deployment_docker_delegation_name() -> str:
    return docker_workload_delegation_name(
        scope=WorkloadDelegationScope(
            workload_workspace="default",
            workload_kind="deployment",
            workload_instance_id="deployment-123",
        ),
        workload_generation="container-abc",
    )


def _deployment_delegation_entity(**overrides: Any) -> WorkloadDelegationEntity:
    delegation_name = _deployment_docker_delegation_name()
    entity = WorkloadDelegationEntity(
        name=delegation_name,
        workspace=SYSTEM_WORKSPACE,
        workload_subject=delegation_name,
        workload_audience="nemo-helix",
        workload_workspace="default",
        workload_kind="deployment",
        workload_id="deployment-123",
        workload_generation="container-abc",
        auth_context=PluginAuthContext.from_principal(
            Principal(id="creator@example.com", email="creator@example.com", groups=["workspace-editors"])
        ),
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
    )
    entity._id = "workload_delegation-test-id"
    return entity.model_copy(update=overrides)


def _reference_delegation_entity(**overrides: Any) -> WorkloadDelegationEntity:
    values = {
        "name": reference_delegation_name(
            workload_audience="nemo-helix",
            workload_subject="system:serviceaccount:nemo-runs:job-runner",
            bound_reference_name=exchange.KUBERNETES_POD_UID_REFERENCE_NAME,
            bound_reference_value="pod-uid-123",
        ),
        "workload_subject": "system:serviceaccount:nemo-runs:job-runner",
        "bound_reference_name": exchange.KUBERNETES_POD_UID_REFERENCE_NAME,
        "bound_reference_value": "pod-uid-123",
    }
    values.update(overrides)
    return _delegation_entity(**values)


def _deployment_reference_delegation_entity(**overrides: Any) -> WorkloadDelegationEntity:
    workload_subject = "system:serviceaccount:nemo-deployments:deployment-runner"
    pod_uid = "deployment-pod-uid-123"
    entity = WorkloadDelegationEntity(
        name=kubernetes_pod_uid_delegation_name(
            workload_audience="nemo-helix",
            workload_subject=workload_subject,
            pod_uid=pod_uid,
        ),
        workspace=SYSTEM_WORKSPACE,
        workload_subject=workload_subject,
        workload_audience="nemo-helix",
        workload_workspace="default",
        workload_kind="deployment",
        workload_id="deployment-123",
        workload_generation=pod_uid,
        auth_context=PluginAuthContext.from_principal(
            Principal(id="creator@example.com", email="creator@example.com", groups=["workspace-editors"])
        ),
        bound_reference_name=exchange.KUBERNETES_POD_UID_REFERENCE_NAME,
        bound_reference_value=pod_uid,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
    )
    entity._id = "workload_delegation-test-id"
    return entity.model_copy(update=overrides)


def _pod_uid_bound_reference(value: str = "pod-uid-123") -> exchange.VerifiedWorkloadReference:
    return exchange.VerifiedWorkloadReference(name=exchange.KUBERNETES_POD_UID_REFERENCE_NAME, value=value)


def _decoded_subject_token(
    claims: dict[str, Any],
    *,
    bound_reference: exchange.VerifiedWorkloadReference | None = None,
) -> exchange.DecodedSubjectToken:
    return exchange.DecodedSubjectToken(claims=claims, bound_reference=bound_reference)


@pytest.fixture
def exchange_config(workload_signing_key: rsa.RSAPrivateKey, tmp_path) -> AuthConfig:
    private_key_file = tmp_path / "workload-token-private-key.pem"
    private_key_file.write_text(_private_key_pem(workload_signing_key), encoding="utf-8")
    return AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://idp.example.com/application/o/nemo-cli/",
            additional_issuers=["https://idp.example.com/application/o/nemo/"],
            workload=OIDCWorkloadConfig(
                client_id="nemo-helix-workload",
                audience="nemo-helix",
                scope="openid email groups",
                subject_jwks_uri="https://idp.example.com/application/o/nemo-workload/jwks/",
                subject_issuers=["https://idp.example.com/application/o/nemo-workload/"],
                token_private_key_file=str(private_key_file),
            ),
        ),
    )


def _exchange_app(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
) -> FastAPI:
    Configuration.set_override(exchange_config)
    app = FastAPI()
    app.dependency_overrides[exchange.get_workload_token_exchange_service] = lambda: exchange_service
    app.dependency_overrides[exchange.get_entity_client] = lambda: entity_client
    app.include_router(exchange.router)
    return app


@pytest.fixture
def client(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
) -> TestClient:
    return TestClient(_exchange_app(exchange_config, exchange_service, entity_client), raise_server_exceptions=False)


def _jwks_test_client(config: AuthConfig, exchange_service: exchange.WorkloadTokenExchangeService) -> TestClient:
    Configuration.set_override(config)
    app = FastAPI()
    app.dependency_overrides[exchange.get_workload_token_exchange_service] = lambda: exchange_service
    app.include_router(exchange.router)
    return TestClient(app, raise_server_exceptions=False)


def test_jwks_publishes_workload_exchange_signing_key(client: TestClient) -> None:
    response = client.get("/jwks")

    assert response.status_code == 200
    keys = response.json()["keys"]
    assert keys[0]["kid"] == "nemo-helix-signing"
    assert keys[0]["use"] == "sig"
    assert keys[0]["alg"] == "RS256"


def test_jwks_returns_empty_key_set_when_workload_exchange_and_access_keys_are_disabled(
    exchange_service: exchange.WorkloadTokenExchangeService,
) -> None:
    config = AuthConfig(enabled=True)
    client = _jwks_test_client(config, exchange_service)

    response = client.get("/jwks")

    assert response.status_code == 200
    assert response.json() == {"keys": []}


def test_auth_disabled_allows_workload_profile_without_key_and_disables_exchange_and_jwks(
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
) -> None:
    config = AuthConfig(
        enabled=False,
        access_keys=AccessKeyConfig(enabled=True),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            workload=OIDCWorkloadConfig(client_id="nemo-helix-workload"),
        ),
    )
    Configuration.set_override(config)
    app = FastAPI()
    app.dependency_overrides[exchange.get_workload_token_exchange_service] = lambda: exchange_service
    app.dependency_overrides[exchange.get_entity_client] = lambda: entity_client
    app.include_router(exchange.router)
    client = TestClient(app, raise_server_exceptions=False)

    jwks_response = client.get("/jwks")
    assert jwks_response.status_code == 200
    assert jwks_response.json() == {"keys": []}

    token_response = client.post(
        "/token",
        data={
            "grant_type": exchange.TOKEN_EXCHANGE_GRANT_TYPE,
            "client_id": "nemo-helix-workload",
            "subject_token": "unused",
            "subject_token_type": exchange.JWT_TOKEN_TYPE,
        },
    )
    assert token_response.status_code == 400
    assert token_response.json() == {
        "error": "invalid_request",
        "error_description": "Token exchange is not enabled",
    }


def test_jwks_publishes_workload_key_when_broker_has_no_platform_signing_key(
    tmp_path: Path, exchange_service: exchange.WorkloadTokenExchangeService
) -> None:
    workload_key = tmp_path / "workload.pem"
    workload_key.write_text(_private_key_pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)))
    config = AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            public_client=OIDCPublicClientConfig(client_id="public", server_side_sessions=True),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="SESSION_KEY"),
            workload=OIDCWorkloadConfig(client_id="workload", token_private_key_file=str(workload_key)),
        ),
    )
    response = _jwks_test_client(config, exchange_service).get("/jwks")
    assert response.status_code == 200
    assert [key["kid"] for key in response.json()["keys"]] == [config.token_signing.key_id]


def test_jwks_returns_only_access_key_signing_key_when_workload_exchange_is_disabled(
    tmp_path: Path,
    exchange_service: exchange.WorkloadTokenExchangeService,
) -> None:
    access_key_private_key_file = tmp_path / "access-key-private.pem"
    access_key_private_key_file.write_text(
        _private_key_pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)),
        encoding="utf-8",
    )
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            key_id="access-key-signing",
            private_key_file=str(access_key_private_key_file),
        ),
        access_keys=AccessKeyConfig(enabled=True),
    )
    client = _jwks_test_client(config, exchange_service)

    response = client.get("/jwks")

    assert response.status_code == 200
    assert [key["kid"] for key in response.json()["keys"]] == ["access-key-signing"]


def test_jwks_includes_distinct_workload_and_access_key_signing_keys(
    tmp_path: Path,
    exchange_service: exchange.WorkloadTokenExchangeService,
) -> None:
    workload_private_key_file = tmp_path / "workload-private.pem"
    access_key_private_key_file = tmp_path / "access-key-private.pem"
    workload_private_key_file.write_text(
        _private_key_pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)),
        encoding="utf-8",
    )
    access_key_private_key_file.write_text(
        _private_key_pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)),
        encoding="utf-8",
    )
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            key_id="access-key-signing",
            private_key_file=str(access_key_private_key_file),
        ),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            workload=OIDCWorkloadConfig(
                client_id="nemo-helix-workload",
                token_key_id="workload-signing",
                token_private_key_file=str(workload_private_key_file),
            ),
        ),
        access_keys=AccessKeyConfig(enabled=True),
    )
    client = _jwks_test_client(config, exchange_service)

    response = client.get("/jwks")

    assert response.status_code == 200
    assert [key["kid"] for key in response.json()["keys"]] == ["workload-signing", "access-key-signing"]


def test_jwks_deduplicates_shared_workload_and_access_key_signing_key(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
) -> None:
    config = exchange_config.model_copy(
        update={
            "token_signing": exchange_config.token_signing.model_copy(
                update={"private_key_file": _workload(exchange_config).token_private_key_file}
            ),
            "access_keys": AccessKeyConfig(enabled=True),
        }
    )
    client = _jwks_test_client(config, exchange_service)

    response = client.get("/jwks")

    assert response.status_code == 200
    assert [key["kid"] for key in response.json()["keys"]] == ["nemo-helix-signing"]


def test_jwks_openapi_documents_jwks_response(client: TestClient) -> None:
    openapi = _openapi(client)
    operation = openapi["paths"]["/jwks"]["get"]

    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/JsonWebKeySetResponse"
    }
    jwks_schema = openapi["components"]["schemas"]["JsonWebKeySetResponse"]
    assert jwks_schema["required"] == ["keys"]
    assert jwks_schema["properties"]["keys"]["type"] == "array"
    assert jwks_schema["properties"]["keys"]["items"] == {"$ref": "#/components/schemas/JsonWebKey"}
    assert openapi["components"]["schemas"]["JsonWebKey"] == {
        "additionalProperties": True,
        "properties": {},
        "type": "object",
        "title": "JsonWebKey",
        "description": "JSON Web Key object.",
    }


def test_token_exchange_openapi_documents_form_request_and_token_response(client: TestClient) -> None:
    openapi = _openapi(client)
    operation = openapi["paths"]["/token"]["post"]

    request_schema = operation["requestBody"]["content"]["application/x-www-form-urlencoded"]["schema"]
    if "$ref" in request_schema:
        request_schema = openapi["components"]["schemas"][request_schema["$ref"].rsplit("/", 1)[-1]]

    assert {
        "grant_type",
        "client_id",
        "subject_token",
        "subject_token_type",
        "requested_token_type",
        "audience",
        "resource",
        "actor_token",
        "actor_token_type",
        "scope",
    } <= set(request_schema["properties"])
    assert DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE in request_schema["properties"]["subject_token_type"]["enum"]
    assert exchange.ID_TOKEN_TYPE in request_schema["properties"]["subject_token_type"]["enum"]
    for unsupported_property in ("resource", "actor_token", "actor_token_type"):
        assert request_schema["properties"][unsupported_property] == {
            "type": "string",
            "description": "Unsupported for the jobs workload token exchange profile.",
            "not": {},
        }
    assert set(operation["responses"]) == {"200", "400", "401", "503"}
    assert operation["responses"]["200"]["description"] == "Successful Response"
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/WorkloadTokenExchangeResponse"
    }
    assert operation["responses"]["400"]["description"] == "RFC 8693 token exchange error"
    assert operation["responses"]["400"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/WorkloadTokenExchangeErrorResponse"
    }
    assert operation["responses"]["401"]["description"] == "OAuth 2.0 invalid_client error"
    assert operation["responses"]["401"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/WorkloadTokenExchangeErrorResponse"
    }
    error_schema = openapi["components"]["schemas"]["WorkloadTokenExchangeErrorResponse"]
    assert error_schema["properties"]["error"]["type"] == "string"
    error_description = error_schema["properties"]["error"]["description"]
    for error_code in ("invalid_client", "invalid_request", "invalid_scope", "invalid_target"):
        assert error_code in error_description
    response_schema = openapi["components"]["schemas"]["WorkloadTokenExchangeResponse"]
    assert {
        "access_token",
        "issued_token_type",
        "token_type",
        "expires_in",
        "scope",
    } == set(response_schema["properties"])
    assert response_schema["required"] == [
        "access_token",
        "issued_token_type",
        "token_type",
        "expires_in",
    ]


@pytest.mark.parametrize("with_workload", [False, True])
def test_external_oidc_exchange_routes_by_client_id(
    client: TestClient,
    exchange_config: AuthConfig,
    workload_signing_key: rsa.RSAPrivateKey,
    with_workload: bool,
    monkeypatch: pytest.MonkeyPatch,
    oidc_exchange_identity_store: AsyncMock,
) -> None:
    issuer = "https://provider.example.com"
    jwks_uri = f"{issuer}/jwks"
    config = AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            issuer=issuer,
            jwks_uri=jwks_uri,
            audience="helix-api",
            additional_audiences=["another-api"],
            public_client=OIDCPublicClientConfig(client_id="public", token_exchange=True),
            confidential_client=OIDCConfidentialClientConfig(
                client_id="confidential",
                client_secret_env_var="TEST_SECRET",
                login_redirect_uri="https://helix.example.com/apis/auth/v2/login/callback",
            ),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="TEST_SESSION_KEY"),
            workload=exchange_config.oidc.workload if with_workload else None,
        ),
        token_signing=TokenSigningConfig(private_key_file=_workload(exchange_config).token_private_key_file),
    )
    Configuration.set_override(config)
    provider_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(exchange.time.time())
    claims = {
        "iss": issuer,
        "aud": "another-api",
        "sub": "alice",
        "iat": now,
        "exp": now + 90,
        "scp": "platform:read platform:write files:read",
    }
    jwt_header = {"kid": "provider-key", "typ": "at+jwt"}
    token = exchange.jwt.encode(claims, provider_key, algorithm="RS256", headers=jwt_header)
    form = _exchange_form(token, subject_token_type=exchange.ACCESS_TOKEN_TYPE, scope="platform:read files:read")
    form["client_id"] = "public"

    async def decode_workload_fixture(*_args: object) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token({"sub": "internal-workload", "iss": issuer})

    monkeypatch.setattr(exchange.WorkloadTokenExchangeService, "decode_subject_token", decode_workload_fixture)
    with respx.mock:
        route = respx.get(jwks_uri).respond(
            200, json={"keys": [_public_jwk_for_key(provider_key, key_id="provider-key")]}
        )
        response = client.post("/token", data=form)
        confidential = client.post("/token", data={**form, "client_id": "confidential"})
        too_broad = client.post("/token", data={**form, "scope": "platform:admin"})
        narrowed = client.post("/token", data={**form, "scope": "platform:read"})
        identity_only = exchange.jwt.encode(
            {**claims, "scp": "openid email external:read"}, provider_key, algorithm="RS256", headers=jwt_header
        )
        missing_grant = client.post("/token", data={**form, "subject_token": identity_only, "scope": "openid"})
        wrong_type = client.post("/token", data={**form, "subject_token_type": exchange.JWT_TOKEN_TYPE})
        workload_id = client.post("/token", data={**form, "client_id": "nemo-helix-workload"})
        bad_audience = exchange.jwt.encode(
            {**claims, "aud": "other"}, provider_key, algorithm="RS256", headers=jwt_header
        )
        rejected = client.post("/token", data={**form, "subject_token": bad_audience})
        unexpected_id_token = exchange.jwt.encode(
            {**claims, "nonce": "login"}, provider_key, algorithm="RS256", headers={"kid": "provider-key"}
        )
        wrong_credential = client.post("/token", data={**form, "subject_token": unexpected_id_token})
        assert route.call_count == 1

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["scope"] == "platform:read files:read"
    assert 0 < result["expires_in"] <= 90
    signed = exchange.jwt.decode(
        result["access_token"], workload_signing_key.public_key(), algorithms=["RS256"], options={"verify_aud": False}
    )
    assert signed["sub"] == "alice"
    assert signed["nhx_actor_account_id"] == f"account-for-{issuer}-alice"
    assert oidc_exchange_identity_store.resolve_or_materialize.call_args.kwargs["issuer"] == issuer
    assert wrong_credential.status_code == 400
    assert signed["scope"] == ["platform:read", "files:read"]
    assert signed["exp"] == claims["exp"]
    assert too_broad.json()["error"] == missing_grant.json()["error"] == "invalid_scope"
    assert narrowed.status_code == 200
    resolved = asyncio.run(resolve_bearer_token(config, narrowed.json()["access_token"]))
    assert resolved is not None
    assert resolved.require_api_scope
    assert resolved.scopes == ["platform:read"]
    if not with_workload:
        policy_data = asyncio.run(exchange.build_authorization_data())
        policy_data["authz"]["principals"] = {resolved.principal.id: {"workspaces": {"system": ["HelixAdmin"]}}}
        set_policy_data(policy_data)
        policy_input = {
            "principal_id": resolved.principal.id,
            "path": "/apis/entities/v2/workspaces/my-ws",
            "require_api_scope": resolved.require_api_scope,
            "scopes": resolved.scopes,
        }
        assert evaluate("allow", {**policy_input, "method": "GET"})["allowed"] is True
        assert evaluate("allow", {**policy_input, "method": "DELETE"})["allowed"] is False
    assert wrong_type.status_code == rejected.status_code == 400
    assert workload_id.status_code == (400 if with_workload else 401)
    assert confidential.status_code == 401
    assert confidential.json()["error"] == "invalid_client"
    internal = client.post("/token", data=_exchange_form("workload-proof"))
    assert internal.status_code == (200 if with_workload else 401)
    assert client.get("/jwks").status_code == 200
    if with_workload:
        workload = _workload(config).model_copy(update={"token_issuer": issuer})
        overlap = config.model_copy(update={"oidc": config.oidc.model_copy(update={"workload": workload})})
        Configuration.set_override(overlap)
        denied = client.post("/token", data=form)
        assert denied.status_code == 503
        assert denied.json()["error"] == "temporarily_unavailable"


def test_external_oidc_id_token_exchange_preserves_role_only_authorization(
    client: TestClient, exchange_config: AuthConfig, oidc_exchange_identity_store: AsyncMock
) -> None:
    issuer = "https://provider.example.com"
    jwks_uri = f"{issuer}/jwks"
    config = AuthConfig(
        enabled=True,
        oidc=OIDCConfig(
            enabled=True,
            issuer=issuer,
            jwks_uri=jwks_uri,
            audience="helix-api",
            additional_audiences=["evalhub"],
            public_client=OIDCPublicClientConfig(
                client_id="public", bearer_token_source="id_token", token_exchange=True
            ),
        ),
        token_signing=TokenSigningConfig(private_key_file=_workload(exchange_config).token_private_key_file),
    )
    Configuration.set_override(config)
    provider_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(exchange.time.time())
    claims = {
        "iss": issuer,
        "aud": ["evalhub", "helix-api"],
        "azp": "evalhub",
        "sub": "alice",
        "iat": now,
        "exp": now + 90,
        "groups": ["demo-users"],
    }
    header = {"kid": "provider-key"}
    subject = exchange.jwt.encode(claims, provider_key, algorithm="RS256", headers=header)
    form = {**_exchange_form(subject, subject_token_type=exchange.ID_TOKEN_TYPE), "client_id": "public"}
    with respx.mock:
        respx.get(jwks_uri).respond(200, json={"keys": [_public_jwk_for_key(provider_key, key_id="provider-key")]})
        response = client.post("/token", data=form)
        scoped_request = client.post("/token", data={**form, "scope": "platform:read"})
        wrong_type = client.post("/token", data={**form, "subject_token_type": exchange.ACCESS_TOKEN_TYPE})
        for bad_claims in ({"aud": "unknown"}, {"scp": "platform:read"}):
            invalid = exchange.jwt.encode({**claims, **bad_claims}, provider_key, algorithm="RS256", headers=header)
            assert client.post("/token", data={**form, "subject_token": invalid}).status_code == 400

    assert response.status_code == 200, response.text
    assert response.json()["scope"] is None
    resolved = asyncio.run(resolve_bearer_token(config, response.json()["access_token"]))
    assert resolved is not None
    assert not resolved.require_api_scope
    assert resolved.scopes == []
    assert resolved.principal.id == "alice"
    assert resolved.principal.groups == ["demo-users"]
    assert resolved.principal.account_id == f"account-for-{issuer}-alice"
    lookup = oidc_exchange_identity_store.resolve_or_materialize.call_args.kwargs
    assert (lookup["issuer"], lookup["subject"], lookup["use_cache"]) == (issuer, "alice", False)
    assert scoped_request.json()["error"] == "invalid_scope"
    assert wrong_type.json()["error"] == "invalid_request"


def test_external_exchange_rejects_client_id_collision(exchange_config: AuthConfig) -> None:
    with pytest.raises(ValidationError, match="require different client_id"):
        OIDCConfig(
            enabled=True,
            issuer="https://provider.example.com",
            audience="helix-api",
            workload=exchange_config.oidc.workload,
            public_client=OIDCPublicClientConfig(client_id="nemo-helix-workload", token_exchange=True),
        )


def test_token_exchange_rejects_subject_token_without_subject(
    client: TestClient,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token({"email": "svc@example.com"})

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post(
        "/token",
        data={
            "grant_type": exchange.TOKEN_EXCHANGE_GRANT_TYPE,
            "client_id": "nemo-helix-workload",
            "subject_token": "subject-token",
            "subject_token_type": exchange.JWT_TOKEN_TYPE,
        },
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": "invalid_request",
        "error_description": "Could not validate subject token",
    }


def test_token_exchange_rejects_disallowed_audience_before_subject_validation(
    client: TestClient,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        raise AssertionError("disallowed audience should be rejected before subject token validation")

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post(
        "/token",
        data={
            "grant_type": exchange.TOKEN_EXCHANGE_GRANT_TYPE,
            "client_id": "nemo-helix-workload",
            "subject_token": "subject-token",
            "subject_token_type": exchange.JWT_TOKEN_TYPE,
            "audience": "unexpected-audience",
        },
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": "invalid_target",
        "error_description": "Requested audience is not allowed",
    }


@pytest.mark.parametrize(
    "actor_fields",
    [
        {"actor_token": "actor-token"},
        {"actor_token_type": exchange.JWT_TOKEN_TYPE},
        {"actor_token": "actor-token", "actor_token_type": exchange.JWT_TOKEN_TYPE},
    ],
)
def test_token_exchange_rejects_actor_token_parameters(
    client: TestClient,
    actor_fields: dict[str, str],
) -> None:
    response = client.post(
        "/token",
        data={**_exchange_form("subject-token"), **actor_fields},
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": "invalid_request",
        "error_description": "actor_token is not supported for this workload token exchange profile",
    }


@pytest.mark.parametrize(
    ("field", "values", "expected_response"),
    [
        (
            "actor_token",
            [""],
            {
                "error": "invalid_request",
                "error_description": "actor_token is not supported for this workload token exchange profile",
            },
        ),
        (
            "actor_token",
            ["   "],
            {
                "error": "invalid_request",
                "error_description": "actor_token is not supported for this workload token exchange profile",
            },
        ),
        (
            "actor_token",
            ["", "   "],
            {
                "error": "invalid_request",
                "error_description": "actor_token is not supported for this workload token exchange profile",
            },
        ),
        (
            "actor_token_type",
            [""],
            {
                "error": "invalid_request",
                "error_description": "actor_token is not supported for this workload token exchange profile",
            },
        ),
        (
            "actor_token_type",
            ["   "],
            {
                "error": "invalid_request",
                "error_description": "actor_token is not supported for this workload token exchange profile",
            },
        ),
        (
            "actor_token_type",
            ["", "   "],
            {
                "error": "invalid_request",
                "error_description": "actor_token is not supported for this workload token exchange profile",
            },
        ),
        (
            "resource",
            [""],
            {
                "error": "invalid_target",
                "error_description": "resource is not supported for workload token exchange",
            },
        ),
        (
            "resource",
            ["   "],
            {
                "error": "invalid_target",
                "error_description": "resource is not supported for workload token exchange",
            },
        ),
        (
            "resource",
            ["", "   "],
            {
                "error": "invalid_target",
                "error_description": "resource is not supported for workload token exchange",
            },
        ),
    ],
)
def test_token_exchange_rejects_unsupported_fields_by_presence(
    client: TestClient,
    field: str,
    values: list[str],
    expected_response: dict[str, str],
) -> None:
    response = _post_form_items(
        client,
        [
            *_exchange_form("subject-token").items(),
            *((field, value) for value in values),
        ],
    )

    assert response.status_code == 400
    assert response.json() == expected_response


def test_token_exchange_rejects_resource_target_before_subject_validation(client: TestClient) -> None:
    response = client.post(
        "/token",
        data={**_exchange_form("subject-token"), "resource": "https://nhx.example.com/apis/secrets"},
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": "invalid_target",
        "error_description": "resource is not supported for workload token exchange",
    }


def test_token_exchange_rejects_multiple_audiences_before_subject_validation(client: TestClient) -> None:
    response = _post_form_items(
        client,
        [
            *_exchange_form("subject-token").items(),
            ("audience", "nemo-helix"),
            ("audience", "extra-audience"),
        ],
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": "invalid_target",
        "error_description": "Only one audience is supported for workload token exchange",
    }


def test_token_exchange_accepts_single_allowed_audience(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _workload(exchange_config).allowed_audiences.append("extra-audience")

    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token({"sub": "workload-subject"})

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post("/token", data=_exchange_form("subject-token", audience="extra-audience"))

    assert response.status_code == 200
    claims = _decode_access_token(
        response.json()["access_token"],
        exchange_config,
        exchange_service,
        audience="extra-audience",
    )
    assert claims["aud"] == "extra-audience"


def test_token_exchange_mints_access_token_signed_by_configured_key(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        captured["subject_audience"] = audience
        return _decoded_subject_token(
            {
                "sub": "workload-subject",
                "email": "svc@example.com",
                "email_verified": True,
                "groups": ["svc-group", "system:serviceaccounts"],
            }
        )

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post(
        "/token",
        data={
            "grant_type": exchange.TOKEN_EXCHANGE_GRANT_TYPE,
            "client_id": "nemo-helix-workload",
            "subject_token": "subject-token",
            "subject_token_type": exchange.JWT_TOKEN_TYPE,
        },
    )

    assert response.status_code == 200
    response_body = response.json()
    assert response_body["expires_in"] == _workload(exchange_config).token_ttl_seconds
    access_token = response_body["access_token"]
    signing_key = exchange_service.workload_signing_key(exchange_config)
    assert exchange.jwt.get_unverified_header(access_token)["kid"] == signing_key.kid
    claims = exchange.jwt.decode(access_token, signing_key.public_key, algorithms=["RS256"], audience="nemo-helix")
    assert captured["subject_audience"] == "nemo-helix-workload"
    assert claims["sub"] == "workload-subject"
    assert claims["email"] == "svc@example.com"
    assert claims["groups"] == "svc-group,system:serviceaccounts"


def test_token_exchange_omits_unverified_subject_email(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token(
            {"sub": "workload-subject", "email": "victim@example.com", "groups": ["svc-group"]}
        )

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post(
        "/token",
        data={
            "grant_type": exchange.TOKEN_EXCHANGE_GRANT_TYPE,
            "client_id": "nemo-helix-workload",
            "subject_token": "subject-token",
            "subject_token_type": exchange.JWT_TOKEN_TYPE,
        },
    )

    assert response.status_code == 200
    claims = _decode_access_token(response.json()["access_token"], exchange_config, exchange_service)
    assert claims["sub"] == "workload-subject"
    assert "email" not in claims
    assert claims["groups"] == "svc-group"


def test_token_exchange_ignores_non_string_subject_group_values(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token(
            {
                "sub": "workload-subject",
                "groups": ["svc-group", 42, " system:serviceaccounts "],
            }
        )

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post(
        "/token",
        data={
            "grant_type": exchange.TOKEN_EXCHANGE_GRANT_TYPE,
            "client_id": "nemo-helix-workload",
            "subject_token": "subject-token",
            "subject_token_type": exchange.JWT_TOKEN_TYPE,
        },
    )

    assert response.status_code == 200
    claims = _decode_access_token(response.json()["access_token"], exchange_config, exchange_service)
    assert claims["groups"] == "svc-group,system:serviceaccounts"


def test_token_exchange_intersects_requested_scope_with_configured_workload_scope(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token({"sub": "workload-subject"})

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post(
        "/token",
        data=_exchange_form("subject-token", scope="openid admin:write email"),
    )

    assert response.status_code == 200
    response_body = response.json()
    assert response_body["scope"] == "openid email"
    claims = _decode_access_token(response_body["access_token"], exchange_config, exchange_service)
    assert claims["scope"] == "openid email"


def test_token_exchange_omits_scope_when_requested_scope_is_not_allowed(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token({"sub": "workload-subject"})

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post(
        "/token",
        data=_exchange_form("subject-token", scope="admin:write"),
    )

    assert response.status_code == 200
    response_body = response.json()
    assert response_body["scope"] is None
    claims = _decode_access_token(response_body["access_token"], exchange_config, exchange_service)
    assert "scope" not in claims


def test_opaque_docker_proof_token_with_missing_row_returns_invalid_request(client: TestClient) -> None:
    subject_token, _token_hash = create_opaque_docker_proof_token(_docker_delegation_name())

    response = client.post(
        "/token",
        data=_exchange_form(subject_token, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE),
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


@pytest.mark.parametrize(("workload_kind", "job_uid"), [(None, "immutable-job-id"), ("job", None)])
def test_opaque_docker_proof_token_mints_delegated_access_token(
    workload_kind: str | None,
    job_uid: str | None,
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
) -> None:
    subject_token, token_hash = create_opaque_docker_proof_token(_docker_delegation_name())
    delegation = _delegation_entity(opaque_subject_token_hash=token_hash, workload_kind=workload_kind, job_uid=job_uid)
    entity_client.entities[delegation.name] = delegation

    response = client.post(
        "/token",
        data=_exchange_form(subject_token, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE),
    )

    assert response.status_code == 200
    claims = _decode_access_token(response.json()["access_token"], exchange_config, exchange_service)
    assert claims["nhx_service_attributes"] == {
        "auth": {"delegation_id": delegation.id},
        "jobs": {"workspace": delegation.workload_workspace},
    }
    assert claims["sub"] == "creator@example.com"
    assert claims["groups"] == "workspace-editors"
    # The job actor needs its own grant; submitter roles must not leak into act.
    assert claims["act"] == {
        "sub": delegation.name,
        "groups": f"nhx:docker:jobs:{delegation.workload_workspace}",
    }
    # OpenShell uses the same proof with no immutable Job ID in its delegation record.
    assert claims.get("nhx_workload_job_id") == delegation.job_uid
    assert claims["nhx_workload_attempt_id"] == delegation.attempt_id
    assert not {"nhx_workload_job", "nhx_workload_workspace"} & claims.keys()


def test_the_exchange_signs_the_jobs_grant_beside_its_own_delegation_id(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
) -> None:
    grant = {"task_image_build": {"task": "quick", "attempt": 1, "record_id": "build-1"}}
    auth_context = PluginAuthContext(
        principal_id="service:evals",
        principal_on_behalf_of="creator@example.com",
        # A stored grant can't supply Auth's namespace or the reserved jobs one.
        service_attributes={"evals": grant, "jobs": {"workspace": "forged"}, "auth": {"delegation_id": "forged"}},
    )
    subject_token, token_hash = create_opaque_docker_proof_token(_docker_delegation_name())
    delegation = _delegation_entity(opaque_subject_token_hash=token_hash, auth_context=auth_context)
    entity_client.entities[delegation.name] = delegation

    response = client.post(
        "/token",
        data=_exchange_form(subject_token, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE),
    )

    assert response.status_code == 200
    claims = _decode_access_token(response.json()["access_token"], exchange_config, exchange_service)
    assert claims["sub"] == "creator@example.com"
    assert claims["nhx_service_attributes"] == {
        "evals": grant,
        "auth": {"delegation_id": delegation.id},
        "jobs": {"workspace": delegation.workload_workspace},
    }


def test_opaque_docker_proof_token_mints_delegated_access_token_for_deployment_row(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
) -> None:
    subject_token, token_hash = create_opaque_docker_proof_token(_deployment_docker_delegation_name())
    delegation = _deployment_delegation_entity(opaque_subject_token_hash=token_hash)
    entity_client.entities[delegation.name] = delegation

    response = client.post(
        "/token",
        data=_exchange_form(subject_token, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE),
    )

    assert response.status_code == 200
    claims = _decode_access_token(response.json()["access_token"], exchange_config, exchange_service)
    assert claims["nhx_service_attributes"] == {"auth": {"delegation_id": delegation.id}}
    assert claims["sub"] == "creator@example.com"
    assert claims["act"] == {"sub": delegation.name}
    assert not [claim for claim in claims if claim.startswith("nhx_workload_")]  # not a Job


def test_a_deployment_token_carries_no_grant_its_record_holds(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
) -> None:
    auth_context = PluginAuthContext(
        principal_id="creator@example.com",
        service_attributes={"evals": {"task_image_build": {"record_id": "build-1"}}},
    )
    subject_token, token_hash = create_opaque_docker_proof_token(_deployment_docker_delegation_name())
    delegation = _deployment_delegation_entity(opaque_subject_token_hash=token_hash, auth_context=auth_context)
    entity_client.entities[delegation.name] = delegation

    response = client.post(
        "/token",
        data=_exchange_form(subject_token, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE),
    )

    assert response.status_code == 200
    claims = _decode_access_token(response.json()["access_token"], exchange_config, exchange_service)
    assert claims["nhx_service_attributes"] == {"auth": {"delegation_id": delegation.id}}


def test_retry_jwt_references_new_grant_and_old_proof_is_rejected(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
) -> None:
    name = _docker_delegation_name()
    old_proof, old_hash = create_opaque_docker_proof_token(name)
    old = _delegation_entity(opaque_subject_token_hash=old_hash)
    old._id = "workload-delegation-old"
    entity_client.entities[name] = old
    old_response = client.post(
        "/token", data=_exchange_form(old_proof, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE)
    )
    assert old_response.status_code == 200
    old_jwt = old_response.json()["access_token"]

    new_proof, new_hash = create_opaque_docker_proof_token(name)
    current = _delegation_entity(opaque_subject_token_hash=new_hash)
    current._id = "workload-delegation-new"
    entity_client.entities[name] = current
    rejected = client.post(
        "/token", data=_exchange_form(old_proof, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE)
    )
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "invalid_request"
    for _ in range(2):
        refreshed = client.post(
            "/token", data=_exchange_form(new_proof, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE)
        )
        assert refreshed.status_code == 200
        claims = _decode_access_token(refreshed.json()["access_token"], exchange_config, exchange_service)
        assert claims["nhx_service_attributes"] == {
            "auth": {"delegation_id": current.id},
            "jobs": {"workspace": current.workload_workspace},
        }
    old_claims = _decode_access_token(old_jwt, exchange_config, exchange_service)
    assert old_claims["nhx_service_attributes"] == {
        "auth": {"delegation_id": old.id},
        "jobs": {"workspace": old.workload_workspace},
    }


def test_opaque_docker_proof_token_requires_private_subject_token_type(
    client: TestClient,
    entity_client: _FakeEntityClient,
) -> None:
    subject_token, token_hash = create_opaque_docker_proof_token(_docker_delegation_name())
    delegation = _delegation_entity(opaque_subject_token_hash=token_hash)
    entity_client.entities[delegation.name] = delegation

    response = client.post("/token", data=_exchange_form(subject_token, subject_token_type=exchange.JWT_TOKEN_TYPE))

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert entity_client.get_calls == []


def test_delegated_access_token_expiry_is_capped_by_delegation_expiry(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
) -> None:
    _workload(exchange_config).token_ttl_seconds = 600
    subject_token, token_hash = create_opaque_docker_proof_token(_docker_delegation_name())
    delegation_expires_at = datetime.now(timezone.utc) + timedelta(seconds=120)
    delegation = _delegation_entity(
        opaque_subject_token_hash=token_hash,
        expires_at=delegation_expires_at,
    )
    entity_client.entities[delegation.name] = delegation

    response = client.post(
        "/token",
        data=_exchange_form(subject_token, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE),
    )

    assert response.status_code == 200
    response_body = response.json()
    assert 0 < response_body["expires_in"] <= 120
    claims = _decode_access_token(response_body["access_token"], exchange_config, exchange_service)
    assert claims["exp"] <= int(delegation_expires_at.timestamp())


def test_delegated_access_token_expiry_keeps_configured_ttl_when_delegation_expires_later(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
) -> None:
    _workload(exchange_config).token_ttl_seconds = 120
    subject_token, token_hash = create_opaque_docker_proof_token(_docker_delegation_name())
    delegation = _delegation_entity(
        opaque_subject_token_hash=token_hash,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=600),
    )
    entity_client.entities[delegation.name] = delegation

    response = client.post(
        "/token",
        data=_exchange_form(subject_token, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE),
    )

    assert response.status_code == 200
    response_body = response.json()
    assert 0 < response_body["expires_in"] <= 120
    claims = _decode_access_token(response_body["access_token"], exchange_config, exchange_service)
    assert claims["exp"] - claims["iat"] <= 120


@pytest.mark.parametrize(
    "delegation_overrides",
    [
        {"opaque_subject_token_hash": "v1:sha256:wrong"},
        {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)},
        {"revoked_at": datetime.now(timezone.utc)},
        {
            "bound_reference_name": exchange.KUBERNETES_POD_UID_REFERENCE_NAME,
            "bound_reference_value": "pod-uid-123",
        },
    ],
)
def test_opaque_docker_proof_token_rejects_ineligible_rows(
    client: TestClient,
    entity_client: _FakeEntityClient,
    delegation_overrides: dict[str, Any],
) -> None:
    subject_token, token_hash = create_opaque_docker_proof_token(_docker_delegation_name())
    entity_overrides = {"opaque_subject_token_hash": token_hash, **delegation_overrides}
    delegation = _delegation_entity(**entity_overrides)
    entity_client.entities[delegation.name] = delegation

    response = client.post(
        "/token",
        data=_exchange_form(subject_token, subject_token_type=DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE),
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


DRIVER_SERVICE_ACCOUNT = "system:serviceaccount:aire-dev:openshell"


def _map_driver_service_account(exchange_config: AuthConfig) -> None:
    _workload(exchange_config).kubernetes_service_accounts = {DRIVER_SERVICE_ACCOUNT: "openshell-credential-driver"}


def _kubernetes_subject(
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
    username: str,
    *,
    groups: list[str] | None = None,
) -> None:
    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token(
            {
                "sub": username,
                "groups": ["system:serviceaccounts", "system:serviceaccounts:aire-dev"] if groups is None else groups,
            },
            bound_reference=_pod_uid_bound_reference("gateway-pod-uid"),
        )

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)


def test_mapped_kubernetes_service_account_exchanges_for_its_service_token_without_delegation(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _map_driver_service_account(exchange_config)
    _kubernetes_subject(exchange_service, monkeypatch, DRIVER_SERVICE_ACCOUNT)

    response = client.post("/token", data=_exchange_form("gateway-service-account-token"))

    assert response.status_code == 200
    body = response.json()
    assert body["expires_in"] == _workload(exchange_config).token_ttl_seconds
    claims = _decode_access_token(body["access_token"], exchange_config, exchange_service)
    # Only the service itself: no delegation lookup, actor, groups or workload claims.
    assert entity_client.get_calls == []
    assert {key: value for key, value in claims.items() if key not in {"iat", "nbf", "exp"}} == {
        "iss": exchange.workload_token_issuer(exchange_config),
        "sub": "service:openshell-credential-driver",
        "aud": "nemo-helix",
        "scope": "openid email groups",
    }
    assert claims["exp"] - claims["iat"] == _workload(exchange_config).token_ttl_seconds
    resolved = asyncio.run(resolve_workload_access_token(exchange_config, body["access_token"]))
    assert resolved is not None
    assert resolved.principal.id == "service:openshell-credential-driver"
    assert resolved.principal.on_behalf_of is None


@pytest.mark.parametrize(
    "username",
    [
        "system:serviceaccount:aire-nightly:openshell",
        "system:serviceaccount:aire-dev:openshell-sandbox",
        "system:serviceaccount:aire-dev:opensh",
    ],
)
def test_service_account_differing_in_namespace_or_name_is_not_mapped(
    exchange_config: AuthConfig,
    entity_client: _FakeEntityClient,
    monkeypatch: pytest.MonkeyPatch,
    username: str,
) -> None:
    exchange_service = exchange.WorkloadTokenExchangeService(delegation_lookup_retry_timeout_seconds=0)
    client = TestClient(_exchange_app(exchange_config, exchange_service, entity_client), raise_server_exceptions=False)
    _map_driver_service_account(exchange_config)
    _kubernetes_subject(exchange_service, monkeypatch, username)

    response = client.post("/token", data=_exchange_form("other-service-account-token"))

    # Unmapped, the pod-bound token needs a workload delegation, and there is none.
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert entity_client.get_calls == [
        reference_delegation_name(
            workload_audience="nemo-helix",
            workload_subject=username,
            bound_reference_name=exchange.KUBERNETES_POD_UID_REFERENCE_NAME,
            bound_reference_value="gateway-pod-uid",
        )
    ]


@pytest.mark.parametrize(
    "groups",
    [[], ["system:serviceaccounts"], ["system:serviceaccounts", "system:serviceaccounts:aire-nightly"]],
)
def test_mapped_username_without_its_namespace_service_account_group_is_not_mapped(
    exchange_config: AuthConfig,
    entity_client: _FakeEntityClient,
    monkeypatch: pytest.MonkeyPatch,
    groups: list[str],
) -> None:
    exchange_service = exchange.WorkloadTokenExchangeService(delegation_lookup_retry_timeout_seconds=0)
    client = TestClient(_exchange_app(exchange_config, exchange_service, entity_client), raise_server_exceptions=False)
    _map_driver_service_account(exchange_config)
    _kubernetes_subject(exchange_service, monkeypatch, DRIVER_SERVICE_ACCOUNT, groups=groups)

    response = client.post("/token", data=_exchange_form("non-service-account-token"))

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


@pytest.mark.parametrize("bound_reference", [None, exchange.VerifiedWorkloadReference("other", "gateway-pod-uid")])
def test_service_account_mapping_requires_a_kubernetes_pod_uid(
    exchange_config: AuthConfig, bound_reference: exchange.VerifiedWorkloadReference | None
) -> None:
    _map_driver_service_account(exchange_config)
    subject = exchange.VerifiedSubjectToken(
        subject=DRIVER_SERVICE_ACCOUNT,
        groups=["system:serviceaccounts", "system:serviceaccounts:aire-dev"],
        bound_reference=bound_reference,
    )

    assert exchange._mapped_service_name(exchange_config, subject) is None


def test_unmapped_service_accounts_exchange_as_before_when_a_mapping_exists(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _map_driver_service_account(exchange_config)
    delegation = _reference_delegation_entity()
    entity_client.entities[delegation.name] = delegation

    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token(
            {"sub": "system:serviceaccount:nemo-runs:job-runner", "groups": ["system:serviceaccounts"]},
            bound_reference=_pod_uid_bound_reference(),
        )

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post("/token", data=_exchange_form("kubernetes-token"))

    assert response.status_code == 200
    claims = _decode_access_token(response.json()["access_token"], exchange_config, exchange_service)
    assert entity_client.get_calls == [delegation.name]
    assert claims["nhx_service_attributes"] == {
        "auth": {"delegation_id": delegation.id},
        "jobs": {"workspace": delegation.workload_workspace},
    }
    assert claims["act"]["sub"] == "system:serviceaccount:nemo-runs:job-runner"


def test_kubernetes_reference_row_mints_delegated_access_token(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creator = Principal(
        id="creator@example.com",
        email="creator@example.com",
        account_id="account-creator",
        authz_aliases=["legacy-creator"],
    )
    delegation = _reference_delegation_entity(auth_context=PluginAuthContext.from_principal(creator))
    entity_client.entities[delegation.name] = delegation

    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token(
            {
                "sub": "system:serviceaccount:nemo-runs:job-runner",
                "groups": ["system:serviceaccounts"],
            },
            bound_reference=_pod_uid_bound_reference(),
        )

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post("/token", data=_exchange_form("kubernetes-token"))

    assert response.status_code == 200
    claims = _decode_access_token(response.json()["access_token"], exchange_config, exchange_service)
    assert entity_client.get_calls == [delegation.name]
    assert claims["nhx_service_attributes"] == {
        "auth": {"delegation_id": delegation.id},
        "jobs": {"workspace": delegation.workload_workspace},
    }
    assert claims["sub"] == "creator@example.com"
    assert claims["nhx_workload_job"] == delegation.job_id
    assert claims["nhx_workload_job_id"] == delegation.job_uid
    assert claims["nhx_workload_attempt_id"] == delegation.attempt_id
    assert claims["nhx_workload_workspace"] == delegation.workload_workspace
    assert claims["nhx_subject_account_id"] == creator.account_id
    resolved = asyncio.run(resolve_workload_access_token(exchange_config, response.json()["access_token"]))
    assert resolved is not None
    assert resolved.principal.on_behalf_of_account_id == creator.account_id
    assert resolved.principal.on_behalf_of_authz_aliases == [creator.id, "legacy-creator"]
    assert resolved.principal.account_id is None
    assert claims["act"] == {
        "sub": "system:serviceaccount:nemo-runs:job-runner",
        "groups": "system:serviceaccounts",
    }


def test_kubernetes_reference_row_mints_delegated_access_token_for_deployment_row(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delegation = _deployment_reference_delegation_entity()
    entity_client.entities[delegation.name] = delegation

    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token(
            {
                "sub": "system:serviceaccount:nemo-deployments:deployment-runner",
                "groups": ["system:serviceaccounts"],
            },
            bound_reference=_pod_uid_bound_reference("deployment-pod-uid-123"),
        )

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = client.post("/token", data=_exchange_form("kubernetes-token"))

    assert response.status_code == 200
    claims = _decode_access_token(response.json()["access_token"], exchange_config, exchange_service)
    assert entity_client.get_calls == [delegation.name]
    assert claims["nhx_service_attributes"] == {"auth": {"delegation_id": delegation.id}}
    assert claims["sub"] == "creator@example.com"
    assert claims["act"] == {
        "sub": "system:serviceaccount:nemo-deployments:deployment-runner",
        "groups": "system:serviceaccounts",
    }
    assert "nhx_workload_job" not in claims
    assert "nhx_workload_workspace" not in claims
    assert "nhx_workload_attempt_id" not in claims


def test_kubernetes_reference_lookup_retries_missing_row_without_waiting(
    exchange_config: AuthConfig,
    entity_client: _FakeEntityClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    exchange_service = exchange.WorkloadTokenExchangeService(
        delegation_lookup_retry_timeout_seconds=0.3,
        delegation_lookup_retry_interval_seconds=0.1,
        sleep=sleep,
    )
    app = FastAPI()
    Configuration.set_override(exchange_config)
    app.dependency_overrides[exchange.get_workload_token_exchange_service] = lambda: exchange_service
    app.dependency_overrides[exchange.get_entity_client] = lambda: entity_client
    app.include_router(exchange.router)
    retry_client = TestClient(app, raise_server_exceptions=False)

    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token(
            {"sub": "system:serviceaccount:nemo-runs:job-runner"},
            bound_reference=_pod_uid_bound_reference(),
        )

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = retry_client.post("/token", data=_exchange_form("kubernetes-token"))

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert len(entity_client.get_calls) == 4
    assert sleeps == [0.1, 0.1, 0.1]


def test_kubernetes_reference_lookup_default_retry_budget_uses_five_seconds(
    exchange_config: AuthConfig,
    entity_client: _FakeEntityClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    exchange_service = exchange.WorkloadTokenExchangeService(sleep=sleep)
    app = FastAPI()
    Configuration.set_override(exchange_config)
    app.dependency_overrides[exchange.get_workload_token_exchange_service] = lambda: exchange_service
    app.dependency_overrides[exchange.get_entity_client] = lambda: entity_client
    app.include_router(exchange.router)
    retry_client = TestClient(app, raise_server_exceptions=False)

    async def decode_subject_token(
        config: AuthConfig, subject_token: str, audience: str
    ) -> exchange.DecodedSubjectToken:
        return _decoded_subject_token(
            {"sub": "system:serviceaccount:nemo-runs:job-runner"},
            bound_reference=_pod_uid_bound_reference(),
        )

    monkeypatch.setattr(exchange_service, "decode_subject_token", decode_subject_token)

    response = retry_client.post("/token", data=_exchange_form("kubernetes-token"))

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert len(entity_client.get_calls) == 51
    assert sleeps == [0.1] * 50


def test_validated_audience_accepts_configured_allowlist(exchange_config: AuthConfig) -> None:
    _workload(exchange_config).allowed_audiences.append("extra-audience")

    assert exchange._validated_audience(exchange_config, "extra-audience") == "extra-audience"


def test_workload_signing_key_uses_shared_token_signing_when_workload_override_unset(
    workload_signing_key: rsa.RSAPrivateKey,
    tmp_path,
) -> None:
    private_key_file = tmp_path / "platform-token-private-key.pem"
    private_key_file.write_text(_private_key_pem(workload_signing_key), encoding="utf-8")
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer="https://nhx.example.com/apis/auth",
            key_id="nemo-helix-signing",
            private_key_file=str(private_key_file),
        ),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://idp.example.com/application/o/nemo-cli/",
            workload=OIDCWorkloadConfig(client_id="nemo-helix-workload"),
        ),
    )

    signing_key = exchange.WorkloadTokenExchangeService().workload_signing_key(config)

    assert signing_key.kid == "nemo-helix-signing"


def test_workload_exchange_requires_resolved_token_signing_key_id() -> None:
    with pytest.raises(ValidationError, match="workload.token_key_id or auth.token_signing.key_id"):
        AuthConfig(
            enabled=True,
            token_signing=TokenSigningConfig(key_id=""),
            oidc=OIDCConfig(
                enabled=True,
                audience="test-audience",
                workload=OIDCWorkloadConfig(client_id="nemo-helix-workload"),
            ),
        )


def test_workload_exchange_requires_configured_signing_private_key_file() -> None:
    with pytest.raises(ValidationError, match="workload.token_private_key_file or auth.token_signing.private_key_file"):
        AuthConfig(
            enabled=True,
            oidc=OIDCConfig(
                enabled=True,
                audience="test-audience",
                workload=OIDCWorkloadConfig(client_id="nemo-helix-workload"),
            ),
        )


def test_workload_exchange_accepts_workload_key_id_when_shared_key_id_unset(tmp_path: Path) -> None:
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(key_id="", private_key_file=str(tmp_path / "workload-token.pem")),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            workload=OIDCWorkloadConfig(client_id="nemo-helix-workload", token_key_id="workload-signing"),
        ),
    )

    assert _workload(config).token_key_id == "workload-signing"


@pytest.mark.parametrize("brokered", [False, True])
def test_workload_exchange_requires_distinct_key_id_for_distinct_platform_jwks_file(
    tmp_path: Path, brokered: bool
) -> None:
    with pytest.raises(ValidationError, match="workload.token_key_id must be distinct"):
        AuthConfig(
            enabled=True,
            token_signing=TokenSigningConfig(
                key_id="nemo-helix-signing",
                private_key_file=str(tmp_path / "access-key.pem"),
            ),
            oidc=OIDCConfig(
                enabled=True,
                audience="test-audience",
                public_client=OIDCPublicClientConfig(client_id="public", server_side_sessions=True)
                if brokered
                else None,
                server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="SESSION_KEY") if brokered else None,
                workload=OIDCWorkloadConfig(
                    client_id="nemo-helix-workload",
                    token_private_key_file=str(tmp_path / "workload-token.pem"),
                ),
            ),
            access_keys=AccessKeyConfig(enabled=not brokered),
        )


def test_workload_signing_key_specific_override_wins_over_shared_token_signing(
    workload_signing_key: rsa.RSAPrivateKey,
    tmp_path,
) -> None:
    shared_private_key_file = tmp_path / "platform-token-private-key.pem"
    workload_private_key_file = tmp_path / "workload-token-private-key.pem"
    shared_private_key_file.write_text(_private_key_pem(workload_signing_key), encoding="utf-8")
    workload_private_key_file.write_text(_private_key_pem(workload_signing_key), encoding="utf-8")
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer="https://nhx.example.com/apis/auth",
            key_id="nemo-helix-signing",
            private_key_file=str(shared_private_key_file),
        ),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://idp.example.com/application/o/nemo-cli/",
            workload=OIDCWorkloadConfig(
                client_id="nemo-helix-workload",
                token_key_id="nemo-workload-exchange",
                token_private_key_file=str(workload_private_key_file),
            ),
        ),
    )

    signing_key = exchange.WorkloadTokenExchangeService().workload_signing_key(config)

    assert signing_key.kid == "nemo-workload-exchange"


def test_workload_signing_key_reuses_cached_private_key_file(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_load = signing_keys_mod._load_rsa_signing_key
    load_count = 0

    def counted_load(**kwargs: Any) -> signing_keys_mod.RSASigningKey:
        nonlocal load_count
        load_count += 1
        return original_load(**kwargs)

    monkeypatch.setattr(signing_keys_mod, "_load_rsa_signing_key", counted_load)

    signing_key = exchange_service.workload_signing_key(exchange_config)
    public_jwk = exchange_service.public_jwk(exchange_config)
    signing_key_again = exchange_service.workload_signing_key(exchange_config)

    assert signing_key_again is signing_key
    assert public_jwk["kid"] == signing_key.kid
    assert load_count == 1


class _AsyncOnlySigningKeyCache(RSASigningKeyCache):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []

    def public_jwk_from_file(
        self,
        *,
        kid: str,
        private_key_file: str | None,
        missing_private_key_message: str,
        invalid_private_key_message: str,
    ) -> dict[str, Any]:
        raise AssertionError("sync public JWK path was called")

    async def public_jwk_from_file_async(
        self,
        *,
        kid: str,
        private_key_file: str | None,
        missing_private_key_message: str,
        invalid_private_key_message: str,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "kid": kid,
                "private_key_file": private_key_file,
                "missing_private_key_message": missing_private_key_message,
                "invalid_private_key_message": invalid_private_key_message,
            }
        )
        return {"kid": kid, "use": "sig", "alg": "RS256"}


def test_auth_jwks_response_uses_async_workload_public_jwk_path(exchange_config: AuthConfig) -> None:
    signing_key_cache = _AsyncOnlySigningKeyCache()
    exchange_service = exchange.WorkloadTokenExchangeService(signing_key_cache=signing_key_cache)

    response = asyncio.run(exchange.auth_jwks_response(exchange_config, exchange_service))

    assert [key.model_dump() for key in response.keys] == [{"kid": "nemo-helix-signing", "use": "sig", "alg": "RS256"}]
    assert signing_key_cache.calls == [
        {
            "kid": "nemo-helix-signing",
            "private_key_file": _workload(exchange_config).token_private_key_file,
            "missing_private_key_message": "auth.token_signing.private_key_file must be configured for workload token exchange",
            "invalid_private_key_message": "workload token private key must be an RSA private key",
        }
    ]


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


def _signed_subject_token(
    config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    *,
    audience: str,
    issuer: str | None = None,
    private_key: rsa.RSAPrivateKey | None = None,
    key_id: str | None = None,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    token_issuer = issuer or _workload(config).subject_issuers[0]
    signing_key = exchange_service.workload_signing_key(config)
    claims = {
        "iss": token_issuer,
        "sub": "authentik-user",
        "aud": audience,
        "exp": int(exchange.time.time()) + 300,
    }
    if extra_claims:
        claims.update(extra_claims)
    return exchange.jwt.encode(
        claims,
        private_key or signing_key.private_key,
        algorithm="RS256",
        headers={"kid": key_id or signing_key.kid},
    )


def _public_jwk_for_key(private_key: rsa.RSAPrivateKey, *, key_id: str) -> dict[str, Any]:
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": key_id, "use": "sig", "alg": "RS256"})
    return jwk


def _mock_subject_jwks_client(
    config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    captured: dict[str, Any] = {"request_count": 0}
    jwks = {"keys": [exchange_service.public_jwk(config)]}

    class FakeAsyncClient:
        def __init__(self, *, timeout: float) -> None:
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            return None

        async def get(self, url: str) -> _FakeResponse:
            captured["request_count"] += 1
            captured["url"] = url
            return _FakeResponse(jwks)

    monkeypatch.setattr(exchange, "AsyncClient", FakeAsyncClient)
    return captured


def test_jwt_subject_token_decoder_fetches_configured_jwks(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _mock_subject_jwks_client(exchange_config, exchange_service, monkeypatch)
    subject_token = _signed_subject_token(exchange_config, exchange_service, audience="nemo-helix-workload")

    claims = asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))

    assert claims["sub"] == "authentik-user"
    assert captured == {
        "request_count": 1,
        "timeout": 30.0,
        "url": "https://idp.example.com/application/o/nemo-workload/jwks/",
    }


def test_jwt_subject_token_decoder_does_not_trust_private_bound_reference_claim_names(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_subject_jwks_client(exchange_config, exchange_service, monkeypatch)
    subject_token = _signed_subject_token(
        exchange_config,
        exchange_service,
        audience="nemo-helix-workload",
        extra_claims={
            "_nhx_bound_reference_name": exchange.KUBERNETES_POD_UID_REFERENCE_NAME,
            "_nhx_bound_reference_value": "pod-uid-123",
            "_nhx_bound_reference_trusted_source": "kubernetes",
        },
    )

    decoded = asyncio.run(exchange_service.decode_subject_token(exchange_config, subject_token, "nemo-helix"))

    assert decoded.claims["sub"] == "authentik-user"
    assert decoded.bound_reference is None


def test_jwt_subject_token_decoder_caches_configured_jwks(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _mock_subject_jwks_client(exchange_config, exchange_service, monkeypatch)
    subject_token = _signed_subject_token(exchange_config, exchange_service, audience="nemo-helix-workload")

    asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))
    asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))

    assert captured["request_count"] == 1


def test_jwt_subject_token_decoder_does_not_cache_invalid_jwks(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jwks_responses = [
        {},
        {"keys": [exchange_service.public_jwk(exchange_config)]},
    ]
    captured: dict[str, Any] = {"request_count": 0}

    class FakeAsyncClient:
        def __init__(self, *, timeout: float) -> None:
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            return None

        async def get(self, url: str) -> _FakeResponse:
            captured["request_count"] += 1
            captured["url"] = url
            return _FakeResponse(jwks_responses.pop(0))

    monkeypatch.setattr(exchange, "AsyncClient", FakeAsyncClient)
    subject_token = _signed_subject_token(exchange_config, exchange_service, audience="nemo-helix-workload")

    with pytest.raises(exchange.jwt.InvalidTokenError, match="valid JWKS"):
        asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))

    claims = asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))

    assert claims["sub"] == "authentik-user"
    assert captured["request_count"] == 2


def test_jwt_subject_token_decoder_refreshes_cached_jwks_on_unknown_kid(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rotated_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject_token = _signed_subject_token(
        exchange_config,
        exchange_service,
        audience="nemo-helix-workload",
        private_key=rotated_key,
        key_id="rotated-key",
    )
    jwks_responses = [
        {"keys": [exchange_service.public_jwk(exchange_config)]},
        {"keys": [_public_jwk_for_key(rotated_key, key_id="rotated-key")]},
    ]
    captured: dict[str, Any] = {"request_count": 0}

    class FakeAsyncClient:
        def __init__(self, *, timeout: float) -> None:
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            return None

        async def get(self, url: str) -> _FakeResponse:
            captured["request_count"] += 1
            captured["url"] = url
            return _FakeResponse(jwks_responses.pop(0))

    monkeypatch.setattr(exchange, "AsyncClient", FakeAsyncClient)

    claims = asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))

    assert claims["sub"] == "authentik-user"
    assert captured["request_count"] == 2


def _mock_subject_jwks(monkeypatch: pytest.MonkeyPatch, jwks: dict[str, Any]) -> None:
    class FakeAsyncClient:
        def __init__(self, *, timeout: float) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            return None

        async def get(self, url: str) -> _FakeResponse:
            return _FakeResponse(jwks)

    monkeypatch.setattr(exchange, "AsyncClient", FakeAsyncClient)


def test_jwt_subject_token_decoder_accepts_es256_subject_token(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Identity providers that sign with ES256 publish an EC key in their JWKS.
    ec_key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(ec_key.public_key()))
    jwk.update({"kid": "ec-key", "use": "sig", "alg": "ES256"})
    _mock_subject_jwks(monkeypatch, {"keys": [jwk]})
    subject_token = exchange.jwt.encode(
        {
            "iss": _workload(exchange_config).subject_issuers[0],
            "sub": "es256-user",
            "aud": "nemo-helix-workload",
            "exp": int(exchange.time.time()) + 300,
        },
        ec_key,
        algorithm="ES256",
        headers={"kid": "ec-key"},
    )

    claims = asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))

    assert claims["sub"] == "es256-user"


def test_jwt_subject_token_decoder_rejects_unlisted_algorithm(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_subject_jwks_client(exchange_config, exchange_service, monkeypatch)
    signing_key = exchange_service.workload_signing_key(exchange_config)
    subject_token = exchange.jwt.encode(
        {
            "iss": _workload(exchange_config).subject_issuers[0],
            "sub": "authentik-user",
            "aud": "nemo-helix-workload",
            "exp": int(exchange.time.time()) + 300,
        },
        signing_key.private_key,
        algorithm="PS256",
        headers={"kid": signing_key.kid},
    )

    with pytest.raises(exchange.jwt.InvalidAlgorithmError):
        asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))


def test_jwt_subject_token_decoder_rejects_wrong_audience(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_subject_jwks_client(exchange_config, exchange_service, monkeypatch)
    subject_token = _signed_subject_token(exchange_config, exchange_service, audience="some-other-client")

    with pytest.raises(exchange.jwt.InvalidAudienceError):
        asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))


def test_jwt_subject_token_decoder_rejects_unexpected_issuer(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_subject_jwks_client(exchange_config, exchange_service, monkeypatch)
    subject_token = _signed_subject_token(
        exchange_config,
        exchange_service,
        audience="nemo-helix-workload",
        issuer="https://idp.example.com/application/o/other/",
    )

    with pytest.raises(exchange.jwt.InvalidIssuerError):
        asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))


def test_jwt_subject_token_decoder_requires_explicit_workload_subject_issuers(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_subject_jwks_client(exchange_config, exchange_service, monkeypatch)
    _workload(exchange_config).subject_issuers = []
    subject_token = _signed_subject_token(
        exchange_config,
        exchange_service,
        audience="nemo-helix-workload",
        issuer=exchange_config.oidc.additional_issuers[0],
    )

    with pytest.raises(exchange.jwt.InvalidIssuerError):
        asyncio.run(exchange_service.decode_jwt_subject_token(exchange_config, subject_token))


@pytest.mark.parametrize(
    ("host", "port", "authority"),
    [("fd00:10:96::1", "8443", "[fd00:10:96::1]"), ("[fd00:10:96::1]", "443", "[fd00:10:96::1]")],
)
def test_kubernetes_api_url_preserves_address_authority(
    monkeypatch: pytest.MonkeyPatch, host: str, authority: str, port: str
) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", host)
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", port)
    assert exchange._kubernetes_api_url() == f"https://{authority}:{port}"


KubernetesResponses = dict[str, tuple[int, dict[str, Any]]]


@pytest.fixture
def kubernetes_api(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[str], KubernetesResponses]:
    workload = _workload(exchange_config)
    workload.subject_jwks_uri = None
    workload.subject_issuers = []
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.setattr(exchange, "_kubernetes_credentials", lambda: ("api-token", tls))
    jwks = {"keys": [exchange_service.public_jwk(exchange_config)]}
    requests: list[str] = []
    responses: KubernetesResponses = {
        "/.well-known/openid-configuration": (
            200,
            {
                "issuer": "https://kubernetes.default.svc",
                "jwks_uri": "https://kubernetes.example.com/openid/v1/jwks",
            },
        ),
        "/openid/v1/jwks": (200, jwks),
        "/api/v1/namespaces/nemo-runs/pods/job-pod": (
            200,
            {
                "metadata": {"uid": "pod-uid-123"},
                "spec": {"serviceAccountName": "job-runner"},
            },
        ),
    }

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "kubernetes.default.svc"
        assert request.headers["Authorization"] == "Bearer api-token"
        requests.append(str(request.url))
        status, body = responses[request.url.path]
        return httpx.Response(status, json=body)

    def mock_client(**kwargs: Any) -> httpx.AsyncClient:
        assert kwargs == {"timeout": 10.0, "verify": tls, "trust_env": False, "follow_redirects": False}
        return httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(exchange, "AsyncClient", mock_client)
    return requests, responses


def _kubernetes_claims() -> dict[str, Any]:
    return {
        "sub": "system:serviceaccount:nemo-runs:job-runner",
        "kubernetes.io": {
            "namespace": "nemo-runs",
            "pod": {"uid": "pod-uid-123", "name": "job-pod"},
            "serviceaccount": {"name": "job-runner"},
        },
    }


def _signed_kubernetes_token(
    config: AuthConfig,
    service: exchange.WorkloadTokenExchangeService,
    claims: dict[str, Any],
) -> str:
    return _signed_subject_token(
        config,
        service,
        issuer="https://kubernetes.default.svc",
        audience="nemo-helix-workload",
        extra_claims=claims,
    )


@pytest.mark.parametrize(("namespace", "second_status"), [("nemo-runs", 404), ("builds", 403)])
def test_kubernetes_exchange_preserves_creator_and_rechecks_pod_on_every_exchange(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
    kubernetes_api: tuple[list[str], KubernetesResponses],
    namespace: str,
    second_status: int,
) -> None:
    requests, responses = kubernetes_api
    _map_driver_service_account(exchange_config)  # Unrelated mappings must not require reads of job accounts.
    asyncio.run(exchange_service.initialize_kubernetes_subject_issuer(exchange_config))
    pod_path = f"/api/v1/namespaces/{namespace}/pods/job-pod"
    responses[pod_path] = responses["/api/v1/namespaces/nemo-runs/pods/job-pod"]
    subject = f"system:serviceaccount:{namespace}:job-runner"
    name = kubernetes_pod_uid_delegation_name(
        workload_audience="nemo-helix", workload_subject=subject, pod_uid="pod-uid-123"
    )
    delegation = _reference_delegation_entity(name=name, workload_subject=subject)
    entity_client.entities[delegation.name] = delegation
    subject_claims = _kubernetes_claims()
    subject_claims["sub"] = subject
    subject_claims["kubernetes.io"]["namespace"] = namespace
    token = _signed_kubernetes_token(exchange_config, exchange_service, subject_claims)

    first = client.post("/token", data=_exchange_form(token))
    assert first.status_code == 200
    claims = _decode_access_token(first.json()["access_token"], exchange_config, exchange_service)
    assert claims["sub"] == "creator@example.com"
    assert claims["act"]["sub"] == delegation.workload_subject

    responses[pod_path] = (second_status, {})
    second = client.post("/token", data=_exchange_form(token))
    assert second.status_code == 400
    assert second.json()["error"] == "invalid_request"
    assert entity_client.get_calls == [delegation.name]
    assert requests == [
        "https://kubernetes.default.svc/.well-known/openid-configuration",
        "https://kubernetes.default.svc/openid/v1/jwks",
        f"https://kubernetes.default.svc{pod_path}",
        f"https://kubernetes.default.svc{pod_path}",
    ]


@pytest.mark.parametrize(
    "account_response",
    [
        pytest.param((404, {}), id="deleted"),
        pytest.param((403, {}), id="no-read-permission"),
        pytest.param((200, {"metadata": {"uid": "new-uid"}}), id="recreated"),
        pytest.param(
            (200, {"metadata": {"uid": "original-uid", "deletionTimestamp": "2026-12-15T00:00:00Z"}}), id="deleting"
        ),
    ],
)
def test_mapped_service_rechecks_account_uid_while_pod_is_unchanged(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    kubernetes_api: tuple[list[str], KubernetesResponses],
    account_response: tuple[int, dict[str, Any]],
) -> None:
    _, responses = kubernetes_api
    claims = _kubernetes_claims()
    _workload(exchange_config).kubernetes_service_accounts = {claims["sub"]: "test-driver"}
    account_path = "/api/v1/namespaces/nemo-runs/serviceaccounts/job-runner"
    responses[account_path] = (200, {"metadata": {"uid": "original-uid"}})
    claims["kubernetes.io"]["serviceaccount"]["uid"] = "original-uid"
    form = _exchange_form(_signed_kubernetes_token(exchange_config, exchange_service, claims))
    assert client.post("/token", data=form).status_code == 200

    responses[account_path] = account_response
    denied = client.post("/token", data=form)
    assert denied.status_code == 400
    assert denied.json()["error"] == "invalid_request"


def test_mapped_kubernetes_service_account_verifies_jwks_and_live_pod_without_delegation(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
    kubernetes_api: tuple[list[str], KubernetesResponses],
) -> None:
    requests, responses = kubernetes_api
    _map_driver_service_account(exchange_config)
    pod_path = "/api/v1/namespaces/aire-dev/pods/openshell-0"
    account_path = "/api/v1/namespaces/aire-dev/serviceaccounts/openshell"
    responses[account_path] = (200, {"metadata": {"uid": "gateway-account-uid"}})
    responses[pod_path] = (
        200,
        {
            "metadata": {"uid": "gateway-pod-uid"},
            "spec": {"serviceAccountName": "openshell"},
        },
    )
    subject_claims = {
        "sub": DRIVER_SERVICE_ACCOUNT,
        "kubernetes.io": {
            "namespace": "aire-dev",
            "pod": {"uid": "gateway-pod-uid", "name": "openshell-0"},
            "serviceaccount": {"name": "openshell", "uid": "gateway-account-uid"},
        },
    }
    token = _signed_kubernetes_token(exchange_config, exchange_service, subject_claims)

    first = client.post("/token", data=_exchange_form(token))
    assert first.status_code == 200
    claims = _decode_access_token(first.json()["access_token"], exchange_config, exchange_service)
    assert claims["sub"] == "service:openshell-credential-driver"
    assert "act" not in claims
    assert entity_client.get_calls == []

    # Deleting the pod or switching its service account stops new service tokens.
    responses[pod_path] = (
        200,
        {
            "metadata": {"uid": "gateway-pod-uid", "deletionTimestamp": "2026-12-15T00:00:00Z"},
            "spec": {"serviceAccountName": "openshell"},
        },
    )
    second = client.post("/token", data=_exchange_form(token))
    assert second.status_code == 400
    assert second.json()["error"] == "invalid_request"
    assert requests == [
        "https://kubernetes.default.svc/.well-known/openid-configuration",
        "https://kubernetes.default.svc/openid/v1/jwks",
        f"https://kubernetes.default.svc{pod_path}",
        f"https://kubernetes.default.svc{account_path}",
        f"https://kubernetes.default.svc{pod_path}",
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("uid", None),
        ("uid", ""),
        ("uid", ["first", "second"]),
        ("uid", 123),
        ("name", "/other"),
        ("namespace", "../outside"),
        ("account", None),
        ("sub", "system:serviceaccount:nemo-runs:other"),
        ("aud", "other"),
        ("iss", "https://untrusted.example"),
        ("exp", 1),
    ],
)
def test_kubernetes_exchange_rejects_invalid_binding_before_pod_lookup(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    kubernetes_api: tuple[list[str], KubernetesResponses],
    field: str,
    value: Any,
) -> None:
    requests, _ = kubernetes_api
    asyncio.run(exchange_service.initialize_kubernetes_subject_issuer(exchange_config))
    claims = _kubernetes_claims()
    binding = claims["kubernetes.io"]
    if field in {"uid", "name"}:
        binding["pod"][field] = value
    elif field == "namespace":
        binding["namespace"] = value
        claims["sub"] = f"system:serviceaccount:{value}:job-runner"
    elif field == "account":
        binding["serviceaccount"]["name"] = value
    else:
        claims[field] = value
    token = _signed_kubernetes_token(exchange_config, exchange_service, claims)

    response = client.post("/token", data=_exchange_form(token))

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, {"metadata": {"uid": "replacement"}, "spec": {"serviceAccountName": "job-runner"}}),
        (200, {"metadata": {"uid": "pod-uid-123"}, "spec": {"serviceAccountName": "other"}}),
        (
            200,
            {
                "metadata": {"uid": "pod-uid-123", "deletionTimestamp": "2026-12-04T00:00:00Z"},
                "spec": {"serviceAccountName": "job-runner"},
            },
        ),
        (403, {}),
        (500, {}),
    ],
)
def test_kubernetes_exchange_rejects_pod_lookup_failures(
    client: TestClient,
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    entity_client: _FakeEntityClient,
    kubernetes_api: tuple[list[str], KubernetesResponses],
    status: int,
    body: dict[str, Any],
) -> None:
    _, responses = kubernetes_api
    responses["/api/v1/namespaces/nemo-runs/pods/job-pod"] = (status, body)
    asyncio.run(exchange_service.initialize_kubernetes_subject_issuer(exchange_config))
    token = _signed_kubernetes_token(exchange_config, exchange_service, _kubernetes_claims())

    response = client.post("/token", data=_exchange_form(token))

    assert response.status_code == 400
    assert entity_client.get_calls == []


def test_in_cluster_external_jwks_and_kubernetes_tokens_use_separate_verifiers(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    kubernetes_api: tuple[list[str], KubernetesResponses],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests, _ = kubernetes_api
    workload = _workload(exchange_config)
    workload.subject_jwks_uri = "https://external.example/jwks"
    workload.subject_issuers = ["https://external.example"]
    asyncio.run(exchange_service.initialize_kubernetes_subject_issuer(exchange_config))

    external_requests = _mock_subject_jwks_client(exchange_config, exchange_service, monkeypatch)
    external = _signed_subject_token(exchange_config, exchange_service, audience="nemo-helix-workload")
    decoded = asyncio.run(exchange_service.decode_subject_token(exchange_config, external, "nemo-helix-workload"))
    assert decoded.bound_reference is None
    assert external_requests["request_count"] == 1
    assert external_requests["url"] == workload.subject_jwks_uri

    # The external issuer cannot assert a Kubernetes service-account subject.
    forged = _signed_subject_token(
        exchange_config, exchange_service, audience="nemo-helix-workload", extra_claims=_kubernetes_claims()
    )
    with pytest.raises(exchange.jwt.InvalidTokenError, match="require the Kubernetes workload profile"):
        asyncio.run(exchange_service.decode_subject_token(exchange_config, forged, "nemo-helix-workload"))

    # A bad Kubernetes signature must fail without trying the external verifier.
    wrong_signature = _signed_subject_token(
        exchange_config,
        exchange_service,
        audience="nemo-helix-workload",
        issuer="https://kubernetes.default.svc",
        private_key=rsa.generate_private_key(public_exponent=65537, key_size=2048),
        extra_claims=_kubernetes_claims(),
    )
    with pytest.raises(exchange.jwt.InvalidSignatureError):
        asyncio.run(exchange_service.decode_subject_token(exchange_config, wrong_signature, "nemo-helix-workload"))
    assert external_requests["request_count"] == 1
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_kubernetes_exchange_uses_cached_keys_while_external_jwks_fetch_waits(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    kubernetes_api: tuple[list[str], KubernetesResponses],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests, responses = kubernetes_api
    await exchange_service.initialize_kubernetes_subject_issuer(exchange_config)
    _workload(exchange_config).subject_jwks_uri = "https://external.example/jwks"
    external_started = asyncio.Event()
    external_release = asyncio.Event()
    kubernetes_client = exchange.AsyncClient

    async def handle_external(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "external.example"
        assert "Authorization" not in request.headers
        external_started.set()
        await external_release.wait()
        return httpx.Response(200, json=responses["/openid/v1/jwks"][1])

    def mock_client(**kwargs: Any) -> httpx.AsyncClient:
        if kwargs["timeout"] == 30.0:
            return httpx.AsyncClient(transport=httpx.MockTransport(handle_external), **kwargs)
        return kubernetes_client(**kwargs)

    monkeypatch.setattr(exchange, "AsyncClient", mock_client)
    token = await asyncio.to_thread(_signed_kubernetes_token, exchange_config, exchange_service, _kubernetes_claims())
    external_fetch = asyncio.create_task(exchange_service.fetch_subject_jwks(exchange_config))
    try:
        await asyncio.wait_for(external_started.wait(), timeout=5)
        decoded = await asyncio.wait_for(
            exchange_service.decode_subject_token(exchange_config, token, "nemo-helix-workload"),
            timeout=5,
        )
        assert decoded.bound_reference == _pod_uid_bound_reference()
        assert not external_fetch.done()
        assert len(requests) == 3
    finally:
        external_release.set()
        await external_fetch


@pytest.mark.parametrize(("algorithm", "curve"), [("ES384", ec.SECP384R1), ("ES512", ec.SECP521R1)])
def test_kubernetes_exchange_accepts_ec_algorithms_outside_external_allowlist(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    kubernetes_api: tuple[list[str], KubernetesResponses],
    monkeypatch: pytest.MonkeyPatch,
    algorithm: str,
    curve: type[ec.EllipticCurve],
) -> None:
    _, responses = kubernetes_api
    key = ec.generate_private_key(curve())
    jwk = json.loads(ECAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": "ec-key", "use": "sig", "alg": algorithm})
    jwks = {"keys": [jwk]}
    responses["/openid/v1/jwks"] = (200, jwks)
    asyncio.run(exchange_service.initialize_kubernetes_subject_issuer(exchange_config))
    claims = {
        **_kubernetes_claims(),
        "iss": "https://kubernetes.default.svc",
        "aud": "nemo-helix-workload",
        "exp": int(exchange.time.time()) + 300,
    }
    token = exchange.jwt.encode(claims, key, algorithm=algorithm, headers={"kid": "ec-key"})
    decoded = asyncio.run(exchange_service.decode_subject_token(exchange_config, token, "nemo-helix-workload"))
    assert decoded.bound_reference == _pod_uid_bound_reference()

    workload = _workload(exchange_config)
    workload.subject_jwks_uri = "https://external.example/jwks"
    workload.subject_issuers = ["https://external.example"]
    _mock_subject_jwks(monkeypatch, jwks)
    claims = {"iss": workload.subject_issuers[0], "sub": "external-user", "aud": claims["aud"], "exp": claims["exp"]}
    external_token = exchange.jwt.encode(claims, key, algorithm=algorithm, headers={"kid": "ec-key"})
    with pytest.raises(exchange.jwt.InvalidAlgorithmError):
        asyncio.run(exchange_service.decode_subject_token(exchange_config, external_token, "nemo-helix-workload"))


def test_kubernetes_issuer_initialization_fails_without_jwks(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    kubernetes_api: tuple[list[str], KubernetesResponses],
) -> None:
    _, responses = kubernetes_api
    responses["/openid/v1/jwks"] = (403, {})

    with pytest.raises(exchange.jwt.InvalidTokenError, match="JWKS request failed"):
        asyncio.run(exchange_service.initialize_kubernetes_subject_issuer(exchange_config))


@pytest.mark.parametrize("failed_path", ["/.well-known/openid-configuration", "/openid/v1/jwks"])
def test_kubernetes_discovery_failure_allows_startup_and_external_exchange(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    kubernetes_api: tuple[list[str], KubernetesResponses],
    monkeypatch: pytest.MonkeyPatch,
    failed_path: str,
) -> None:
    requests, responses = kubernetes_api
    original_response = responses[failed_path]
    responses[failed_path] = (403, {})
    now = 100.0
    monkeypatch.setattr(exchange, "time", SimpleNamespace(monotonic=lambda: now, time=exchange.time.time))
    workload = _workload(exchange_config)
    workload.subject_jwks_uri = "https://external.example/jwks"
    workload.subject_issuers = ["https://external.example"]
    config = AuthServiceConfig(enabled=True, policy_decision_point_provider="opa", oidc=exchange_config.oidc)
    Configuration.set_override(config)
    auth_service = AuthService()
    monkeypatch.setattr(auth_service, "_workload_token_exchange", exchange_service)

    kubernetes_client = exchange.AsyncClient
    external_requests = _mock_subject_jwks_client(exchange_config, exchange_service, monkeypatch)
    external_client = exchange.AsyncClient

    def mock_client(**kwargs: Any) -> httpx.AsyncClient:
        if kwargs["timeout"] == 30.0:
            return external_client(**kwargs)
        return kubernetes_client(**kwargs)

    monkeypatch.setattr(exchange, "AsyncClient", mock_client)
    asyncio.run(auth_service.on_startup())
    discovery_requests = requests.copy()
    assert discovery_requests[-1] == f"https://kubernetes.default.svc{failed_path}"

    audience = "nemo-helix-workload"
    external_token = _signed_subject_token(config, exchange_service, audience=audience)
    decoded = asyncio.run(exchange_service.decode_subject_token(config, external_token, audience))
    assert decoded.claims["sub"] == "authentik-user"
    assert decoded.bound_reference is None
    kubernetes_token = _signed_kubernetes_token(config, exchange_service, _kubernetes_claims())
    with pytest.raises(exchange.jwt.InvalidTokenError, match="discovery is temporarily unavailable"):
        asyncio.run(exchange_service.decode_subject_token(config, kubernetes_token, audience))
    assert requests == discovery_requests

    now += exchange._KUBERNETES_DISCOVERY_RETRY_SECONDS
    with pytest.raises(exchange.jwt.InvalidTokenError, match="HTTP 403"):
        asyncio.run(exchange_service.decode_subject_token(config, kubernetes_token, audience))

    responses[failed_path] = original_response
    now += exchange._KUBERNETES_DISCOVERY_RETRY_SECONDS
    decoded = asyncio.run(exchange_service.decode_subject_token(config, kubernetes_token, audience))
    assert decoded.bound_reference == _pod_uid_bound_reference()
    assert external_requests["request_count"] == 1


def test_kubernetes_jwks_refresh_is_throttled_and_preserves_unexpired_keys(
    exchange_config: AuthConfig,
    exchange_service: exchange.WorkloadTokenExchangeService,
    kubernetes_api: tuple[list[str], KubernetesResponses],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests, responses = kubernetes_api
    now = 100.0
    monkeypatch.setattr(exchange, "time", SimpleNamespace(monotonic=lambda: now, time=exchange.time.time))
    asyncio.run(exchange_service.initialize_kubernetes_subject_issuer(exchange_config))
    responses["/openid/v1/jwks"] = (503, {})
    claims = _kubernetes_claims()
    unknown_token = _signed_subject_token(
        exchange_config,
        exchange_service,
        issuer="https://kubernetes.default.svc",
        audience="nemo-helix-workload",
        key_id="unknown",
    )
    for _ in range(2):
        with pytest.raises(exchange.jwt.InvalidTokenError, match="find a signing key"):
            asyncio.run(exchange_service.decode_subject_token(exchange_config, unknown_token, "nemo-helix-workload"))
    assert requests == [
        "https://kubernetes.default.svc/.well-known/openid-configuration",
        "https://kubernetes.default.svc/openid/v1/jwks",
        "https://kubernetes.default.svc/openid/v1/jwks",
    ]

    valid_token = _signed_kubernetes_token(exchange_config, exchange_service, claims)
    decoded = asyncio.run(exchange_service.decode_subject_token(exchange_config, valid_token, "nemo-helix-workload"))
    assert decoded.bound_reference == _pod_uid_bound_reference()
    now += _workload(exchange_config).subject_jwks_cache_ttl_seconds
    with pytest.raises(exchange.jwt.InvalidTokenError, match="JWKS request failed"):
        asyncio.run(exchange_service.decode_subject_token(exchange_config, valid_token, "nemo-helix-workload"))
