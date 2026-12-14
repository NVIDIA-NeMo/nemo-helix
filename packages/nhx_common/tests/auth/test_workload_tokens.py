# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from nemo_helix_plugin.auth import ServiceAttributes
from nemo_helix_plugin.auth.access import AuthContextAccessRule
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.auth.token_claims import DECLARED_SECRETS_CLAIM
from nhx.common.auth.token_resolver import ResolvedTokenKind
from nhx.common.auth.workload_tokens import (
    issue_service_workload_access_token_async,
    issue_subprocess_job_access_token,
    resolve_workload_access_token,
    resolve_workload_subject_token,
)
from nhx.common.config import AuthConfig, Configuration
from nhx.common.config.base import OIDCConfig, OIDCWorkloadConfig, TokenSigningConfig
from pydantic import JsonValue


def _write_private_key(path: Path) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )


def _new_private_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token_exchange_config(tmp_path: Path) -> AuthConfig:
    key_path = tmp_path / "workload-private.pem"
    _write_private_key(key_path)
    return AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            issuer="https://nemo.example.test/apis/auth",
            key_id="test-workload",
            private_key_file=str(key_path),
        ),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            workload=OIDCWorkloadConfig(
                client_id="nemo-workload",
                audience="nemo-helix",
                scope="openid email groups",
            ),
        ),
    )


@pytest.fixture(autouse=True)
def _clear_configuration_overrides():
    Configuration.clear_override(AuthConfig)
    yield
    Configuration.clear_override(AuthConfig)


@pytest.mark.asyncio
async def test_service_workload_access_token_resolves_to_service_principal(tmp_path: Path) -> None:
    config = _token_exchange_config(tmp_path)

    token = await issue_service_workload_access_token_async(config, service_name="models")
    resolved = await resolve_workload_access_token(config, token)

    assert resolved is not None
    assert resolved.token_kind == ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN
    assert resolved.principal.id == "service:models"
    assert resolved.principal.authz_aliases == ["service:models"]
    assert resolved.scopes == ["openid", "email", "groups"]


@pytest.mark.asyncio
async def test_delegated_service_workload_access_token_preserves_obo_principal(tmp_path: Path) -> None:
    config = _token_exchange_config(tmp_path)
    creator = Principal(
        id="user:alice",
        email="alice@example.test",
        groups=["workspace-editors"],
        account_id="account-alice",
        authz_aliases=["legacy-alice"],
    )

    token = await issue_service_workload_access_token_async(config, service_name="jobs", on_behalf_of=creator)
    resolved = await resolve_workload_access_token(config, token)

    assert resolved is not None
    assert resolved.principal.id == "service:jobs"
    assert resolved.principal.on_behalf_of == "user:alice"
    assert resolved.principal.on_behalf_of_email == "alice@example.test"
    assert resolved.principal.on_behalf_of_groups == ["workspace-editors"]
    assert resolved.principal.on_behalf_of_account_id == "account-alice"
    assert resolved.principal.effective_principal.account_id == "account-alice"
    assert resolved.principal.account_id is None
    assert resolved.principal.on_behalf_of_authz_aliases == ["user:alice", "alice@example.test", "legacy-alice"]


@pytest.mark.asyncio
async def test_subprocess_job_token_cannot_write_auth_context(tmp_path: Path) -> None:
    config = _token_exchange_config(tmp_path)
    submitter = Principal(id="user:alice", groups=["workspace-editors"], account_id="account-alice")
    child_token = await asyncio.to_thread(
        issue_subprocess_job_access_token, config, task_id="task-123", submitter=submitter
    )
    controller_token = await issue_service_workload_access_token_async(
        config, service_name="jobs", on_behalf_of=submitter
    )

    child = await resolve_workload_access_token(config, child_token)
    controller = await resolve_workload_access_token(config, controller_token)

    assert child is not None
    assert controller is not None
    assert child.principal.id == "nhx:jobs:runtime"
    assert child.claims.raw_claims["nhx_workload_task_id"] == "task-123"
    assert child.principal.verified_workload_delegation
    assert child.principal.on_behalf_of == submitter.id
    assert child.principal.on_behalf_of_account_id == submitter.account_id
    assert child.principal.on_behalf_of_groups == submitter.groups
    assert not child.principal.groups

    child_auth = AuthClient(principal=child.principal, config=config, resolved_bearer_token=child)
    controller_auth = AuthClient(principal=controller.principal, config=config, resolved_bearer_token=controller)
    assert not AuthContextAccessRule.from_auth_client(child_auth).can_write
    assert AuthContextAccessRule.from_auth_client(controller_auth).can_write


@pytest.mark.asyncio
async def test_a_subprocess_jobs_token_names_the_secrets_its_step_declared(tmp_path: Path) -> None:
    config = _token_exchange_config(tmp_path)
    declared = await asyncio.to_thread(
        issue_subprocess_job_access_token,
        config,
        task_id="task-123",
        submitter=Principal(id="user:alice"),
        declared_secrets=["default/key", "team/shared"],
    )
    undeclared = await asyncio.to_thread(
        issue_subprocess_job_access_token, config, task_id="task-123", submitter=Principal(id="user:alice")
    )

    declared_token = await resolve_workload_access_token(config, declared)
    undeclared_token = await resolve_workload_access_token(config, undeclared)

    assert declared_token is not None
    assert undeclared_token is not None
    assert declared_token.claims.raw_claims[DECLARED_SECRETS_CLAIM] == ["default/key", "team/shared"]
    assert undeclared_token.claims.raw_claims[DECLARED_SECRETS_CLAIM] == []


@pytest.mark.asyncio
async def test_subprocess_tasks_share_actor_but_keep_distinct_task_ids(tmp_path: Path) -> None:
    config = _token_exchange_config(tmp_path)
    first_token = await asyncio.to_thread(
        issue_subprocess_job_access_token, config, task_id="task-123", submitter=Principal(id="user:alice")
    )
    second_token = await asyncio.to_thread(
        issue_subprocess_job_access_token, config, task_id="task-456", submitter=Principal(id="user:bob")
    )

    first = await resolve_workload_access_token(config, first_token)
    second = await resolve_workload_access_token(config, second_token)

    assert first is not None
    assert second is not None
    assert first.principal.id == second.principal.id == "nhx:jobs:runtime"
    assert first.claims.raw_claims["nhx_workload_task_id"] == "task-123"
    assert second.claims.raw_claims["nhx_workload_task_id"] == "task-456"
    assert first.principal.on_behalf_of == "user:alice"
    assert second.principal.on_behalf_of == "user:bob"


@pytest.mark.asyncio
async def test_workload_subject_token_resolves_with_configured_subject_issuer(tmp_path: Path) -> None:
    private_key = _new_private_key()
    now = datetime.now(tz=UTC)
    token = jwt.encode(
        {
            "iss": "https://sso.example.test/application/o/nemo-workload/",
            "sub": "svc-nemo",
            "email": "svc-nemo@example.test",
            "email_verified": True,
            "groups": "nemo-workloads",
            "scope": "openid email groups",
            "aud": "nemo-helix-workload",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "subject-key"},
    )
    workload_private_key_file = tmp_path / "workload-private.pem"
    _write_private_key(workload_private_key_file)
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            key_id="test-workload",
            private_key_file=str(workload_private_key_file),
        ),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.test/application/o/nemo/",
            workload=OIDCWorkloadConfig(
                client_id="nemo-helix-workload",
                subject_jwks_uri="https://sso.example.test/application/o/nemo-workload/jwks/",
                subject_issuers=["https://sso.example.test/application/o/nemo-workload/"],
            ),
        ),
    )

    with patch("nhx.common.auth.workload_tokens.AsyncJWKSClient") as client_cls:
        client_cls.return_value.get_signing_key_from_jwt = AsyncMock(
            return_value=SimpleNamespace(key=private_key.public_key())
        )

        resolved = await resolve_workload_subject_token(config, token)

    assert resolved is not None
    assert resolved.token_kind == ResolvedTokenKind.WORKLOAD_SUBJECT_TOKEN
    assert resolved.principal.id == "svc-nemo"
    assert resolved.principal.email == "svc-nemo@example.test"
    assert resolved.principal.groups == ["nemo-workloads"]
    assert resolved.scopes == ["openid", "email", "groups"]


@pytest.mark.asyncio
async def test_pod_bound_subject_token_cannot_authenticate_directly(tmp_path: Path) -> None:
    private_key = _new_private_key()
    issuer = "https://kubernetes.example.test"
    token = jwt.encode(
        {
            "iss": issuer,
            "sub": "system:serviceaccount:helix:job-runner",
            "aud": "nemo-helix-workload",
            "exp": int((datetime.now(tz=UTC) + timedelta(minutes=5)).timestamp()),
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "subject-key"},
    )
    workload_private_key_file = tmp_path / "workload-private.pem"
    _write_private_key(workload_private_key_file)
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(key_id="test-workload", private_key_file=str(workload_private_key_file)),
        oidc=OIDCConfig(
            workload=OIDCWorkloadConfig(
                client_id="nemo-helix-workload",
                subject_jwks_uri=f"{issuer}/openid/v1/jwks",
                subject_issuers=[issuer],
            ),
        ),
    )

    with patch("nhx.common.auth.workload_tokens.AsyncJWKSClient") as client_cls:
        client_cls.return_value.get_signing_key_from_jwt = AsyncMock(
            return_value=SimpleNamespace(key=private_key.public_key())
        )
        assert await resolve_workload_subject_token(config, token) is None


@pytest.mark.asyncio
async def test_workload_subject_token_rejects_unverified_email_used_as_subject(tmp_path: Path) -> None:
    private_key = _new_private_key()
    now = datetime.now(tz=UTC)
    token = jwt.encode(
        {
            "iss": "https://sso.example.test/application/o/nemo-workload/",
            "sub": "svc-nemo",
            "email": "admin@example.test",
            "mail": "other@example.test",
            "aud": "nemo-helix-workload",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "subject-key"},
    )
    workload_private_key_file = tmp_path / "workload-private.pem"
    _write_private_key(workload_private_key_file)
    config = AuthConfig(
        enabled=True,
        token_signing=TokenSigningConfig(
            key_id="test-workload",
            private_key_file=str(workload_private_key_file),
        ),
        oidc=OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.test/application/o/nemo/",
            subject_claim="email",
            email_claim="mail",
            workload=OIDCWorkloadConfig(
                client_id="nemo-helix-workload",
                subject_jwks_uri="https://sso.example.test/application/o/nemo-workload/jwks/",
                subject_issuers=["https://sso.example.test/application/o/nemo-workload/"],
            ),
        ),
    )

    with patch("nhx.common.auth.workload_tokens.AsyncJWKSClient") as client_cls:
        client_cls.return_value.get_signing_key_from_jwt = AsyncMock(
            return_value=SimpleNamespace(key=private_key.public_key())
        )

        resolved = await resolve_workload_subject_token(config, token)

    assert resolved is None


GRANT: dict[str, JsonValue] = {"task_image_build": {"task": "quick", "attempt": 1, "record_id": "build-1"}}


async def _issue_child_token(
    config: AuthConfig, attributes: ServiceAttributes, *, job_id: str | None = None, attempt_id: str | None = None
) -> str:
    return await asyncio.to_thread(
        issue_subprocess_job_access_token,
        config,
        task_id="task-123",
        submitter=Principal(id="alice@example.com"),
        job_id=job_id,
        attempt_id=attempt_id,
        service_attributes=attributes,
    )


async def _granted_auth_client(
    tmp_path: Path, attributes: dict, *, job_id: str | None = None, attempt_id: str | None = None
) -> AuthClient:
    config = _token_exchange_config(tmp_path)
    token = await _issue_child_token(config, attributes, job_id=job_id, attempt_id=attempt_id)
    resolved = await resolve_workload_access_token(config, token)
    assert resolved is not None
    return AuthClient(principal=resolved.principal, config=config, resolved_bearer_token=resolved)


@pytest.mark.asyncio
async def test_a_delegated_workload_token_carries_the_grant_it_was_minted_with(tmp_path: Path) -> None:
    auth_client = await _granted_auth_client(tmp_path, {"evals": GRANT})

    assert auth_client.workload_service_attributes("evals") == GRANT
    assert auth_client.workload_service_attributes("agents") is None
    # The grant's carrier still can't rewrite the stored auth context it came from.
    assert auth_client.principal.id == "nhx:jobs:runtime"
    assert not AuthContextAccessRule.from_auth_client(auth_client).can_write


@pytest.mark.asyncio
async def test_the_subprocess_signer_drops_reserved_namespaces(tmp_path: Path) -> None:
    config = _token_exchange_config(tmp_path)
    stored: ServiceAttributes = {"evals": GRANT, "jobs": {"build": "forged"}, "auth": {"delegation_id": "forged"}}

    token = await _issue_child_token(config, stored)
    resolved = await resolve_workload_access_token(config, token)

    assert resolved is not None
    # Only the exchange may supply auth.delegation_id; a subprocess token carries none.
    assert resolved.claims.raw_claims["nhx_service_attributes"] == {"evals": GRANT}


@pytest.mark.asyncio
async def test_a_grant_of_only_reserved_namespaces_signs_no_claim(tmp_path: Path) -> None:
    config = _token_exchange_config(tmp_path)

    token = await _issue_child_token(config, {"jobs": {"build": "forged"}})
    resolved = await resolve_workload_access_token(config, token)

    assert resolved is not None
    assert "nhx_service_attributes" not in resolved.claims.raw_claims


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["auth", "jobs"])
async def test_the_reader_refuses_reserved_namespaces_a_token_carries(tmp_path: Path, namespace: str) -> None:
    # Every exchanged token carries auth.delegation_id; a reader testing for "not None" must not admit it.
    auth_client = await _granted_auth_client(tmp_path, {"evals": GRANT})
    resolved = auth_client.resolved_bearer_token
    assert resolved is not None
    claim = {"evals": GRANT, namespace: {"delegation_id": "d-1"}}
    raw_claims = resolved.claims.raw_claims | {"nhx_service_attributes": claim}
    auth_client.resolved_bearer_token = replace(resolved, claims=replace(resolved.claims, raw_claims=raw_claims))

    assert auth_client.workload_service_attributes(namespace) is None
    assert auth_client.workload_service_attributes("evals") == GRANT


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [pytest.param("build-1", id="string"), pytest.param(["build-1"], id="list")])
async def test_a_malformed_grant_reads_as_absent(tmp_path: Path, value: object) -> None:
    auth_client = await _granted_auth_client(tmp_path, {"evals": GRANT})
    resolved = auth_client.resolved_bearer_token
    assert resolved is not None
    raw_claims = resolved.claims.raw_claims | {"nhx_service_attributes": {"evals": value}}
    auth_client.resolved_bearer_token = replace(resolved, claims=replace(resolved.claims, raw_claims=raw_claims))

    assert auth_client.workload_service_attributes("evals") is None


@pytest.mark.asyncio
async def test_a_scoped_access_key_with_the_same_claim_is_not_a_grant(tmp_path: Path) -> None:
    auth_client = await _granted_auth_client(tmp_path, {"evals": GRANT})
    resolved = auth_client.resolved_bearer_token
    assert resolved is not None
    auth_client.resolved_bearer_token = replace(resolved, token_kind="access_key")

    assert auth_client.workload_service_attributes("evals") is None


def _with_claims(auth_client: AuthClient, **claims: object) -> AuthClient:
    resolved = auth_client.resolved_bearer_token
    assert resolved is not None
    raw_claims = resolved.claims.raw_claims | claims
    auth_client.resolved_bearer_token = replace(resolved, claims=replace(resolved.claims, raw_claims=raw_claims))
    return auth_client


@pytest.mark.asyncio
async def test_a_delegated_workload_token_names_its_job_and_attempt(tmp_path: Path) -> None:
    auth_client = _with_claims(
        await _granted_auth_client(tmp_path, {}), nhx_workload_job_id="job-id", nhx_workload_attempt_id="att-2"
    )

    assert (auth_client.workload_job_id, auth_client.workload_attempt_id) == ("job-id", "att-2")


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [pytest.param("", id="empty"), pytest.param(2, id="not a string")])
async def test_a_malformed_attempt_reads_as_absent(tmp_path: Path, value: object) -> None:
    auth_client = _with_claims(
        await _granted_auth_client(tmp_path, {}), nhx_workload_job_id="job-id", nhx_workload_attempt_id=value
    )

    assert auth_client.workload_attempt_id is None


@pytest.mark.asyncio
async def test_an_attempt_without_its_job_reads_as_absent(tmp_path: Path) -> None:
    auth_client = _with_claims(await _granted_auth_client(tmp_path, {}), nhx_workload_attempt_id="att-2")

    assert auth_client.workload_attempt_id is None


@pytest.mark.asyncio
async def test_a_subprocess_token_names_the_job_and_attempt_it_was_minted_for(tmp_path: Path) -> None:
    auth_client = await _granted_auth_client(tmp_path, {"evals": GRANT}, job_id="job-id", attempt_id="att-2")

    assert (auth_client.workload_job_id, auth_client.workload_attempt_id) == ("job-id", "att-2")
    assert auth_client.workload_service_attributes("evals") == GRANT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job_id", "attempt_id"),
    [
        pytest.param(None, None, id="neither"),
        pytest.param("job-id", None, id="no attempt"),
        pytest.param(None, "att-2", id="no job"),
    ],
)
async def test_a_subprocess_token_names_both_or_neither(
    tmp_path: Path, job_id: str | None, attempt_id: str | None
) -> None:
    config = _token_exchange_config(tmp_path)
    token = await _issue_child_token(config, {}, job_id=job_id, attempt_id=attempt_id)
    claims = jwt.decode(token, options={"verify_signature": False})

    assert "nhx_workload_job_id" not in claims
    assert "nhx_workload_attempt_id" not in claims


@pytest.mark.asyncio
async def test_a_scoped_access_key_with_the_attempt_claim_names_no_attempt(tmp_path: Path) -> None:
    auth_client = _with_claims(
        await _granted_auth_client(tmp_path, {}), nhx_workload_job_id="job-id", nhx_workload_attempt_id="att-2"
    )
    resolved = auth_client.resolved_bearer_token
    assert resolved is not None
    auth_client.resolved_bearer_token = replace(resolved, token_kind="access_key")

    assert auth_client.workload_attempt_id is None
