# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi import HTTPException
from nemo_helix_plugin.iam.types import AuthzRequest
from nhx.common.auth.models import Principal
from nhx.core.auth.api.v2.authz import endpoints as authz_endpoints
from nhx.core.auth.app import access_key_workspace_limits, account_resolution
from nhx.core.auth.app.access_key_credentials import AccessKeyCredentialAdapter
from nhx.core.auth.app.access_key_workspace_limits import (
    AccessKeyWorkspaceLimitUnavailableError,
    resolve_access_key_workspaces,
)
from nhx.core.auth.app.account_resolution import ResolvedAccountContext
from nhx.core.auth.entities import AccessKeyEntity
from nhx.core.entities.app.repository import AccountCredentialStore, AccountIdentityStore
from nhx.core.entities.app.repository.sqlalchemy.base import Base
from nhx.core.entities.app.repository.sqlalchemy.models import (
    DBAccountIdentity,
    DBServiceAccountWorkspace,
    DBWorkspace,
)
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

TEAM_A_ID = "workspace-TeamA1111111111111111111"
TEAM_B_ID = "workspace-TeamB1111111111111111111"


class _Backend:
    def __init__(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        self.session_maker = session_maker
        self.accounts: dict[str, str] = {}

    async def add_workspace(self, workspace_id: str, name: str) -> None:
        async with self.session_maker() as session:
            session.add(DBWorkspace(id=workspace_id, name=name))
            await session.commit()

    async def add_service_account(self, subject: str, workspace_ids: list[str]) -> str:
        """Materialize ``service-account:<subject>`` and store its workspace limit; return its account ID."""
        identity = await AccountIdentityStore(self.session_maker).resolve_or_materialize(
            issuer="nemo:service-account",
            subject=subject,
            subject_claim="service_account_id",
            account_type="service",
        )
        async with self.session_maker() as session:
            session.add_all(
                DBServiceAccountWorkspace(account_id=identity.account_id, workspace_id=workspace_id)
                for workspace_id in workspace_ids
            )
            await session.commit()
        self.accounts[subject] = identity.account_id
        return identity.account_id


@pytest_asyncio.fixture
async def backend(monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(access_key_workspace_limits, "get_account_session_maker", AsyncMock(return_value=session_maker))
    monkeypatch.setattr(account_resolution, "get_account_session_maker", AsyncMock(return_value=session_maker))
    backend = _Backend(session_maker)
    await backend.add_workspace(TEAM_A_ID, "team-a")
    await backend.add_workspace(TEAM_B_ID, "team-b")
    await backend.add_service_account("ci", [TEAM_A_ID])
    try:
        yield backend
    finally:
        await engine.dispose()


def _caller(subject: str = "ci") -> dict[str, str]:
    return {"principal_id": f"service-account:{subject}"}


async def test_limited_service_account_resolves_to_its_workspace_names(backend: _Backend) -> None:
    assert await resolve_access_key_workspaces("allow", _caller()) == ["team-a"]


async def test_principal_that_is_an_account_id_resolves_its_stored_workspaces(backend: _Backend) -> None:
    """A server-assigned service account has an account ID as its ID: ``service-account:account-<id>``."""
    principal = {"principal_id": f"service-account:{backend.accounts['ci']}"}

    assert await resolve_access_key_workspaces("allow", principal) == ["team-a"]


async def test_service_account_without_stored_workspaces_is_unlimited(backend: _Backend) -> None:
    await backend.add_service_account("other", [])

    assert await resolve_access_key_workspaces("allow", _caller("other")) is None


async def test_service_account_without_an_account_is_unlimited(backend: _Backend) -> None:
    assert await resolve_access_key_workspaces("allow", _caller("never-issued")) is None


async def test_lookup_does_not_create_an_account(backend: _Backend) -> None:
    await resolve_access_key_workspaces("allow", _caller("never-issued"))

    identity = await AccountIdentityStore(backend.session_maker).get_active_identity(
        issuer="nemo:service-account", subject="never-issued"
    )
    assert identity is None


async def test_only_service_accounts_read_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
    session_maker = AsyncMock(side_effect=AssertionError("database must not be read"))
    monkeypatch.setattr(access_key_workspace_limits, "get_account_session_maker", session_maker)

    assert await resolve_access_key_workspaces("allow", {"principal_id": "alice@example.com"}) is None
    assert await resolve_access_key_workspaces("allow", {"principal_id": "service:models"}) is None
    session_maker.assert_not_awaited()


async def test_workspaces_stored_under_another_issuers_account_are_not_applied(backend: _Backend) -> None:
    """The lookup is bound to the service-account issuer: an account that only shares the subject is not the one."""
    identity = await AccountIdentityStore(backend.session_maker).resolve_or_materialize(
        issuer="https://idp.example.com", subject="idp-only", subject_claim="sub", account_type="user"
    )
    async with backend.session_maker() as session:
        session.add(DBServiceAccountWorkspace(account_id=identity.account_id, workspace_id=TEAM_B_ID))
        await session.commit()

    assert await resolve_access_key_workspaces("allow", _caller("idp-only")) is None


async def test_limit_is_found_for_an_account_created_by_key_issuance(backend: _Backend) -> None:
    """The account the limit lookup finds is the one issuance creates, not one this test materializes itself."""
    owner = await AccountIdentityStore(backend.session_maker).resolve_or_materialize(
        issuer="https://idp.example.com", subject="admin", subject_claim="sub", account_type="user"
    )
    now = datetime.now(UTC)
    record = AccessKeyEntity(
        name="ak_" + "5" * 32,
        workspace="system",
        principal="admin@example.com",
        subject_principal="service-account:issued",
        entity_type="SERVICE_ACCOUNT",
        issuer="https://platform.example.com/apis/auth",
        audiences=["nemo-helix-access-key"],
        issued_at=now,
        expires_at=now + timedelta(days=30),
    )
    adapter = AccessKeyCredentialAdapter(
        AccountCredentialStore(backend.session_maker), AccountIdentityStore(backend.session_maker)
    )
    await adapter.create(record, owner_account_id=owner.account_id)
    stored = await AccountCredentialStore(backend.session_maker).get("access_key", record.name)
    assert stored is not None and stored.subject_account_id is not None
    async with backend.session_maker() as session:
        session.add(DBServiceAccountWorkspace(account_id=stored.subject_account_id, workspace_id=TEAM_A_ID))
        await session.commit()

    assert await resolve_access_key_workspaces("allow", _caller("issued")) == ["team-a"]


async def test_deactivated_service_account_is_denied_everywhere(backend: _Backend) -> None:
    async with backend.session_maker() as session:
        await session.execute(
            update(DBAccountIdentity).where(DBAccountIdentity.subject == "ci").values(status="disabled")
        )
        await session.commit()

    assert await resolve_access_key_workspaces("allow", _caller()) == []


async def test_principal_bound_to_two_accounts_is_held_to_both(backend: _Backend) -> None:
    """``service-account:<account id>`` names an account directly, and may also have an issuance identity."""
    direct = await backend.add_service_account("direct", [TEAM_B_ID])
    await backend.add_service_account(direct, [TEAM_A_ID, TEAM_B_ID])

    assert await resolve_access_key_workspaces("allow", {"principal_id": f"service-account:{direct}"}) == ["team-b"]


@pytest.mark.parametrize("deletion_stage", ["pending", "deleting", "failed"])
async def test_workspace_marked_for_deletion_is_dropped(backend: _Backend, deletion_stage: str) -> None:
    async with backend.session_maker() as session:
        await session.execute(
            update(DBWorkspace).where(DBWorkspace.id == TEAM_A_ID).values(deletion_stage=deletion_stage)
        )
        await session.commit()

    assert await resolve_access_key_workspaces("allow", _caller()) == []


async def test_recreated_workspace_with_the_same_name_is_not_allowed(backend: _Backend) -> None:
    async with backend.session_maker() as session:
        await session.execute(update(DBWorkspace).where(DBWorkspace.id == TEAM_A_ID).values(name="team-a-old"))
        await session.commit()
    await backend.add_workspace("workspace-TeamANew111111111111111", "team-a")

    assert await resolve_access_key_workspaces("allow", _caller()) == ["team-a-old"]


async def test_delegated_call_uses_the_subject_limit(backend: _Backend) -> None:
    auth_input = {"principal_id": "service:jobs", "on_behalf_of_principal_id": "service-account:ci"}

    assert await resolve_access_key_workspaces("allow", auth_input) == ["team-a"]


async def test_actor_and_subject_limits_intersect(backend: _Backend) -> None:
    await backend.add_service_account("other", [TEAM_A_ID, TEAM_B_ID])
    auth_input = {"principal_id": "service-account:other", "on_behalf_of_principal_id": "service-account:ci"}

    assert await resolve_access_key_workspaces("allow", auth_input) == ["team-a"]


async def test_same_service_account_in_both_slots_is_looked_up_once(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups: list[str] = []
    original = access_key_workspace_limits.ServiceAccountWorkspaceStore.workspace_ids_for_account

    async def counting(self, account_id: str) -> list[str]:
        lookups.append(account_id)
        return await original(self, account_id)

    monkeypatch.setattr(access_key_workspace_limits.ServiceAccountWorkspaceStore, "workspace_ids_for_account", counting)
    # has_role sends the subject as both principal_id and on_behalf_of_principal_id.
    auth_input = {"principal_id": "service-account:ci", "on_behalf_of_principal_id": "service-account:ci"}

    assert await resolve_access_key_workspaces("has_role", auth_input) == ["team-a"]
    assert lookups == [backend.accounts["ci"]]


@pytest.mark.parametrize("error", [OperationalError("SELECT", {}, Exception("database is down")), OSError("reset")])
async def test_any_lookup_error_fails_closed(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    monkeypatch.setattr(access_key_workspace_limits, "get_account_session_maker", AsyncMock(side_effect=error))

    with pytest.raises(AccessKeyWorkspaceLimitUnavailableError):
        await resolve_access_key_workspaces("allow", _caller())


async def test_role_binding_probe_ignores_limits(backend: _Backend) -> None:
    probe = {**_caller(), "workspace": "team-b", "role": "Viewer", "role_binding_probe": True}

    assert await resolve_access_key_workspaces("has_role", probe) is None


@pytest.mark.parametrize("entrypoint", ["allow", "has_permissions"])
async def test_role_binding_probe_is_ignored_outside_a_role_check(backend: _Backend, entrypoint: str) -> None:
    probe = {**_caller(), "workspace": "team-a", "role_binding_probe": True}

    assert await resolve_access_key_workspaces(entrypoint, probe) == ["team-a"]


def _patch_policy_endpoint(evaluate_result: dict):
    config = SimpleNamespace(bundle_cache_seconds=60)
    return (
        patch.object(authz_endpoints, "get_service_config", return_value=config),
        patch.object(
            authz_endpoints, "resolve_authz_account_context", AsyncMock(return_value=ResolvedAccountContext())
        ),
        patch.object(authz_endpoints, "evaluate", return_value=evaluate_result),
    )


async def test_policy_endpoint_overrides_caller_supplied_limit_and_returns_it() -> None:
    config_patch, context_patch, evaluate_patch = _patch_policy_endpoint({"allowed": True})
    request = AuthzRequest(input={"principal_id": "service-account:ci", "access_key_workspaces": None})

    with (
        config_patch,
        context_patch,
        evaluate_patch as evaluate,
        patch.object(authz_endpoints, "resolve_access_key_workspaces", AsyncMock(return_value=["team-a"])),
    ):
        response = await authz_endpoints.evaluate_policy(request, "allow", entity_client=AsyncMock())

    assert evaluate.call_args.args[1]["access_key_workspaces"] == ["team-a"]
    assert response.result["access_key_workspaces"] == ["team-a"]


async def test_policy_endpoint_drops_caller_supplied_limit_when_no_limit_applies() -> None:
    config_patch, context_patch, evaluate_patch = _patch_policy_endpoint({"allowed": True})
    request = AuthzRequest(input={"principal_id": "alice@example.com", "access_key_workspaces": ["team-a"]})

    with (
        config_patch,
        context_patch,
        evaluate_patch as evaluate,
        patch.object(authz_endpoints, "resolve_access_key_workspaces", AsyncMock(return_value=None)),
    ):
        response = await authz_endpoints.evaluate_policy(request, "allow", entity_client=AsyncMock())

    assert evaluate.call_args.args[1]["access_key_workspaces"] is None
    assert "access_key_workspaces" not in response.result


async def test_policy_endpoint_returns_503_when_limits_are_unavailable() -> None:
    config_patch, context_patch, evaluate_patch = _patch_policy_endpoint({"allowed": True})
    request = AuthzRequest(input={"principal_id": "service-account:ci"})

    with (
        config_patch,
        context_patch,
        evaluate_patch,
        patch.object(
            authz_endpoints,
            "resolve_access_key_workspaces",
            AsyncMock(side_effect=AccessKeyWorkspaceLimitUnavailableError("database is down")),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await authz_endpoints.evaluate_policy(request, "allow", entity_client=AsyncMock())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Service account workspace limits are unavailable"


@pytest.mark.parametrize("entrypoint", ["allow", "has_permissions", "has_role"])
async def test_policy_endpoint_passes_its_entrypoint_to_the_limit_lookup(entrypoint: str) -> None:
    config_patch, context_patch, evaluate_patch = _patch_policy_endpoint({"allowed": True})
    request = AuthzRequest(input={"principal_id": "service-account:ci", "role_binding_probe": True})

    with (
        config_patch,
        context_patch,
        evaluate_patch,
        patch.object(authz_endpoints, "resolve_access_key_workspaces", AsyncMock(return_value=None)) as resolve,
    ):
        await authz_endpoints.evaluate_policy(request, entrypoint, entity_client=AsyncMock())

    resolve.assert_awaited_once_with(entrypoint, request.input)


def _authz_data() -> dict:
    return {
        "authz": {
            "principals": {"service-account:ci": {"workspaces": {"team-a": ["Viewer"], "team-b": ["Viewer"]}}},
            "roles": {"Viewer": {"permissions": ["models.read"]}},
            "endpoints": {
                "/apis/models/v2/workspaces/{workspace_id}/models": {
                    "get": {
                        "direct": {"actor_perms": ["models.read"]},
                        "delegated": {"actor_perms": [], "subject_perms": ["models.read"]},
                    }
                }
            },
            "workspaces": {},
        }
    }


async def _authorize_through_real_policy_endpoint(
    principal: Principal,
    workspace: str,
    *,
    identity_resolution: dict | None = None,
    authz_data: dict | None = None,
) -> bool:
    """Principal -> AuthClient -> the real /v2/authz endpoint: account resolution, limit lookup and WASM policy.

    Nothing about accounts is stubbed, so the account the PDP resolves for the principal is the real one.
    """
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nhx.common.auth.client import AuthClient
    from nhx.common.config import AuthConfig
    from nhx.core.auth.app.embedded_pdp import engine as pdp_engine
    from nhx.core.auth.app.embedded_pdp import set_policy_data

    pdp_engine._reset_policy_state_for_testing()
    set_policy_data(authz_data or _authz_data())
    app = FastAPI()
    app.include_router(authz_endpoints.router, prefix="/apis/auth")
    app.dependency_overrides[authz_endpoints.get_entity_client] = lambda: AsyncMock()
    auth_client = AuthClient(
        principal=principal,
        config=AuthConfig(enabled=True, policy_decision_point_base_url="http://auth.test"),
        identity_resolution=identity_resolution,
    )
    config = SimpleNamespace(bundle_cache_seconds=60, allowed_service_principals=[])
    try:
        with patch.object(authz_endpoints, "get_service_config", return_value=config):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://auth.test") as http_client:
                result = await auth_client.authorize_request(
                    "GET", f"/apis/models/v2/workspaces/{workspace}/models", http_client=http_client
                )
    finally:
        pdp_engine._reset_policy_state_for_testing()
    return result.allowed


WORKSPACE_CASES = pytest.mark.parametrize(
    ("workspace", "allowed"), [("team-a", True), ("team-b", False)], ids=["in-workspace", "outside-workspace"]
)


@WORKSPACE_CASES
async def test_limit_is_enforced_for_a_trusted_header_principal(backend: _Backend, workspace: str, allowed: bool):
    """The ext_authz path: only X-NHX-Principal-Id, so the PDP resolves a user-type account for the principal."""
    principal = Principal.from_headers({"x-nhx-principal-id": "service-account:ci"})
    assert principal is not None

    assert await _authorize_through_real_policy_endpoint(principal, workspace) is allowed


@WORKSPACE_CASES
async def test_limit_is_enforced_for_a_bearer_access_key(backend: _Backend, workspace: str, allowed: bool):
    """The direct-bearer path: the middleware sends an identity descriptor built from the key's own claims."""
    from nhx.common.auth.middleware import _identity_resolution_from_resolved_token
    from nhx.common.auth.token_claims import TokenClaims
    from nhx.common.auth.token_resolver import ResolvedBearerToken
    from nhx.common.config import AuthConfig

    claims = TokenClaims(
        subject="service-account:ci",
        email=None,
        groups=[],
        scopes=[],
        raw_claims={"jti": "ak_" + "1" * 32, "iss": "https://platform.example.com/apis/auth"},
    )
    resolved = ResolvedBearerToken(claims=claims, token_kind="access_key")
    identity_resolution = _identity_resolution_from_resolved_token(resolved, AuthConfig(enabled=True))

    assert (
        await _authorize_through_real_policy_endpoint(
            resolved.principal, workspace, identity_resolution=identity_resolution
        )
        is allowed
    )


@pytest.mark.parametrize("workspace", ["team-a", "team-b"])
async def test_service_account_without_stored_workspaces_is_unrestricted_end_to_end(
    backend: _Backend, workspace: str
) -> None:
    await backend.add_service_account("unrestricted", [])
    authz_data = _authz_data()
    authz_data["authz"]["principals"]["service-account:unrestricted"] = authz_data["authz"]["principals"][
        "service-account:ci"
    ]
    principal = Principal.from_headers({"x-nhx-principal-id": "service-account:unrestricted"})
    assert principal is not None

    assert await _authorize_through_real_policy_endpoint(principal, workspace, authz_data=authz_data)


@WORKSPACE_CASES
async def test_limit_applies_to_a_delegated_subject_end_to_end(backend: _Backend, workspace: str, allowed: bool):
    """A service acting for the limited account (a job, a deployment) carries it as the on-behalf-of principal."""
    principal = Principal.from_headers(
        {"x-nhx-principal-id": "service:jobs", "x-nhx-principal-on-behalf-of": "service-account:ci"}
    )
    assert principal is not None

    assert await _authorize_through_real_policy_endpoint(principal, workspace) is allowed
