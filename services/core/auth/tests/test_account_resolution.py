# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import sys
from collections.abc import Iterable, Iterator
from importlib.metadata import EntryPoint

import pytest
from fastapi.routing import APIRoute
from nemo_helix_plugin import discovery as plugin_discovery
from nhx.common.controller.registry import BUILT_IN_CONTROLLERS, MODEL_METADATA_CONTROLLER_NAME, ControllerRegistration
from nhx.core.auth.api.v2.access_keys import endpoints as access_key_endpoints
from nhx.core.auth.app import account_resolution
from nhx.core.auth.app.account_resolution import (
    AccountResolver,
    ServicePrincipalNotAllowedError,
)
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.entities.app.repository.account_identity import AccountIdentityRecord


class _FakeStore:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def resolve_or_materialize(self, **kwargs) -> AccountIdentityRecord:
        self.calls.append(kwargs)
        return AccountIdentityRecord(
            account_id=f"account-for-{kwargs['subject']}",
            account_type=kwargs["account_type"],
            identity_id="account-identity-1",
            issuer=kwargs["issuer"],
            subject=kwargs["subject"],
        )


@pytest.fixture
def fake_store(monkeypatch: pytest.MonkeyPatch) -> _FakeStore:
    store = _FakeStore()

    async def _store() -> _FakeStore:
        return store

    monkeypatch.setattr(account_resolution, "_account_identity_store", _store)
    return store


@pytest.mark.asyncio
async def test_resolves_user_descriptor_to_policy_fields(fake_store: _FakeStore):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input(
        {
            "principal_id": "alice-subject",
            "principal_email": "alice@example.com",
            "identity_resolution": {
                "principal": {
                    "issuer": "https://idp.example.com",
                    "subject": "alice-subject",
                    "subject_claim": "sub",
                    "account_type": "user",
                    "primary_email": "alice@example.com",
                    "authz_aliases": ["alice-subject", "alice@example.com"],
                }
            },
        }
    )

    assert context.to_policy_fields() == {
        "caller_kind": "principal",
        "actor_account_id": "account-for-alice-subject",
        "actor_aliases": ["alice-subject", "alice@example.com"],
    }
    assert fake_store.calls[0]["issuer"] == "https://idp.example.com"
    assert fake_store.calls[0]["subject"] == "alice-subject"


@pytest.mark.asyncio
async def test_resolved_account_input_skips_storage(fake_store: _FakeStore):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input(
        {
            "principal_id": "alice-subject",
            "actor_account_id": "account-existing",
            "actor_aliases": ["alice-subject"],
        }
    )

    assert context.to_policy_fields() == {
        "caller_kind": "principal",
        "actor_account_id": "account-existing",
        "actor_aliases": ["alice-subject"],
    }
    assert fake_store.calls == []


@pytest.mark.asyncio
async def test_extended_non_service_subject_materializes_user_account(fake_store: _FakeStore):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input({"principal_id": "auth0|abc"})

    assert context.to_policy_fields() == {
        "caller_kind": "principal",
        "actor_account_id": "account-for-auth0|abc",
    }
    assert fake_store.calls[0]["subject"] == "auth0|abc"
    assert fake_store.calls[0]["account_type"] == "user"


@pytest.mark.asyncio
async def test_input_caller_kind_is_ignored_for_resolved_account_context(fake_store: _FakeStore):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input(
        {
            "principal_id": "alice-subject",
            "actor_account_id": "account-existing",
            "caller_kind": "service_principal",
        }
    )

    assert context.to_policy_fields() == {
        "caller_kind": "principal",
        "actor_account_id": "account-existing",
    }
    assert fake_store.calls == []


@pytest.mark.asyncio
async def test_allowed_service_principal_materializes_service_account(fake_store: _FakeStore):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input(
        {
            "principal_id": "service:jobs",
            "identity_resolution": {
                "principal": {
                    "issuer": "nemo:service",
                    "subject": "jobs",
                    "subject_claim": "service",
                    "account_type": "service",
                    "authz_aliases": ["service:jobs"],
                }
            },
        }
    )

    assert context.to_policy_fields() == {
        "caller_kind": "service_principal",
        "actor_account_id": "account-for-jobs",
        "actor_aliases": ["service:jobs"],
    }
    assert fake_store.calls[0]["issuer"] == "nemo:service"
    assert fake_store.calls[0]["subject"] == "jobs"
    assert fake_store.calls[0]["account_type"] == "service"


@pytest.mark.asyncio
async def test_platform_seed_service_principal_is_allowed(fake_store: _FakeStore):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input(
        {
            "principal_id": "service:platform-seed",
        }
    )

    assert context.to_policy_fields() == {
        "caller_kind": "service_principal",
        "actor_account_id": "account-for-platform-seed",
        "actor_aliases": ["service:platform-seed"],
    }
    assert fake_store.calls[0]["issuer"] == "nemo:service"
    assert fake_store.calls[0]["subject"] == "platform-seed"
    assert fake_store.calls[0]["account_type"] == "service"


@pytest.mark.asyncio
@pytest.mark.parametrize("service_name", ["jobs-controller", "models-controller"])
async def test_platform_controller_service_principal_is_allowed(fake_store: _FakeStore, service_name: str):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input({"principal_id": f"service:{service_name}"})

    assert context.to_policy_fields() == {
        "caller_kind": "service_principal",
        "actor_account_id": f"account-for-{service_name}",
        "actor_aliases": [f"service:{service_name}"],
    }
    assert fake_store.calls[0]["subject"] == service_name
    assert fake_store.calls[0]["account_type"] == "service"


@pytest.mark.asyncio
async def test_controller_identity_registration_without_platform_runner(
    fake_store: _FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "nhx.platform_runner.registry", None)
    monkeypatch.setitem(BUILT_IN_CONTROLLERS, "with-service-identity", ControllerRegistration("test:run", True))
    monkeypatch.setitem(BUILT_IN_CONTROLLERS, "without-service-identity", ControllerRegistration("test:run"))
    resolver = AccountResolver(AuthServiceConfig(allowed_service_principals=["configured-service"]))

    for name in (
        MODEL_METADATA_CONTROLLER_NAME,
        "with-service-identity",
        "jobs",
        "models",
        "entities",
        "configured-service",
    ):
        context = await resolver.resolve_authz_input({"principal_id": f"service:{name}"})
        assert context.caller_kind == "service_principal"

    with pytest.raises(ServicePrincipalNotAllowedError):
        await resolver.resolve_authz_input({"principal_id": "service:without-service-identity"})

    assert len(fake_store.calls) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("service_name", ["customizer", "unsloth", "rl"])
async def test_customization_task_service_principal_is_allowed(fake_store: _FakeStore, service_name: str):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input({"principal_id": f"service:{service_name}"})

    assert context.to_policy_fields() == {
        "caller_kind": "service_principal",
        "actor_account_id": f"account-for-{service_name}",
        "actor_aliases": [f"service:{service_name}"],
    }
    assert fake_store.calls[0]["subject"] == service_name
    assert fake_store.calls[0]["account_type"] == "service"


@pytest.fixture
def installed_middleware(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Install a ``nemo.inference_middleware`` entry point named ``test-middleware``."""

    real_entry_points = plugin_discovery.entry_points

    def _entry_points(*, group: str) -> Iterable[EntryPoint]:
        if group != "nemo.inference_middleware":
            return real_entry_points(group=group)
        return [EntryPoint(name="test-middleware", value="pkg.mod:Middleware", group=group)]

    monkeypatch.setattr(plugin_discovery, "entry_points", _entry_points)
    plugin_discovery.discover_entry_points.cache_clear()
    yield
    plugin_discovery.discover_entry_points.cache_clear()


@pytest.mark.asyncio
@pytest.mark.usefixtures("installed_middleware")
async def test_inference_middleware_service_principal_is_allowed(fake_store: _FakeStore):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input({"principal_id": "service:test-middleware"})

    assert context.to_policy_fields() == {
        "caller_kind": "service_principal",
        "actor_account_id": "account-for-test-middleware",
        "actor_aliases": ["service:test-middleware"],
    }
    assert fake_store.calls[0]["subject"] == "test-middleware"
    assert fake_store.calls[0]["account_type"] == "service"


@pytest.mark.asyncio
@pytest.mark.usefixtures("installed_middleware")
async def test_disallowed_inference_middleware_service_principal_fails_closed(
    fake_store: _FakeStore, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("NEMO_PLUGIN_INFERENCE_MIDDLEWARE_ALLOWLIST", "")
    plugin_discovery.discover_entry_points.cache_clear()
    resolver = AccountResolver(AuthServiceConfig())

    with pytest.raises(ServicePrincipalNotAllowedError, match="Unknown service principal"):
        await resolver.resolve_authz_input({"principal_id": "service:test-middleware"})

    assert fake_store.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "principal_id",
    [
        "service:",
        "service:has spaces",
        "service:bad$name",
        "service:/path",
        "service:*",
    ],
)
async def test_malformed_service_principal_fails_closed_without_materializing(
    fake_store: _FakeStore,
    principal_id: str,
):
    resolver = AccountResolver(AuthServiceConfig())

    with pytest.raises(ServicePrincipalNotAllowedError):
        await resolver.resolve_authz_input({"principal_id": principal_id})

    assert fake_store.calls == []


@pytest.mark.asyncio
async def test_service_name_mapped_from_a_kubernetes_service_account_is_allowed(fake_store: _FakeStore):
    config = AuthServiceConfig.model_validate(
        {
            "oidc": {
                "workload": {
                    "client_id": "nemo-helix-workload",
                    "token_private_key_file": "/run/secrets/token-signing/private.pem",
                    "kubernetes_service_accounts": {
                        "system:serviceaccount:aire-dev:openshell": "openshell-credential-driver"
                    },
                }
            }
        }
    )
    resolver = AccountResolver(config)

    context = await resolver.resolve_authz_input({"principal_id": "service:openshell-credential-driver"})

    assert context.to_policy_fields()["caller_kind"] == "service_principal"
    assert fake_store.calls[0]["subject"] == "openshell-credential-driver"
    with pytest.raises(ServicePrincipalNotAllowedError, match="Unknown service principal"):
        await AccountResolver(AuthServiceConfig()).resolve_authz_input(
            {"principal_id": "service:openshell-credential-driver"}
        )


@pytest.mark.asyncio
async def test_unknown_service_principal_fails_closed(fake_store: _FakeStore):
    resolver = AccountResolver(AuthServiceConfig())

    with pytest.raises(ServicePrincipalNotAllowedError, match="Unknown service principal"):
        await resolver.resolve_authz_input(
            {
                "principal_id": "service:not-registered",
                "identity_resolution": {
                    "principal": {
                        "issuer": "nemo:service",
                        "subject": "not-registered",
                        "subject_claim": "service",
                        "account_type": "service",
                    }
                },
            }
        )

    assert fake_store.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "on_behalf_of",
    [
        "service:",
        "service:has spaces",
        "service:bad$name",
        "service:/path",
        "service:*",
    ],
)
async def test_malformed_on_behalf_service_principal_fails_closed_without_materializing(
    fake_store: _FakeStore,
    on_behalf_of: str,
):
    resolver = AccountResolver(AuthServiceConfig())

    with pytest.raises(ServicePrincipalNotAllowedError):
        await resolver.resolve_authz_input(
            {
                "principal_id": "alice-subject",
                "actor_account_id": "account-existing",
                "on_behalf_of_principal_id": on_behalf_of,
            }
        )

    assert fake_store.calls == []


@pytest.mark.asyncio
async def test_on_behalf_service_principal_materializes_service_account(fake_store: _FakeStore):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input(
        {
            "principal_id": "service:jobs",
            "on_behalf_of_principal_id": "service:models",
        }
    )

    assert context.to_policy_fields() == {
        "caller_kind": "service_principal",
        "actor_account_id": "account-for-jobs",
        "actor_aliases": ["service:jobs"],
        "subject_account_id": "account-for-models",
        "subject_aliases": ["service:models"],
    }
    assert fake_store.calls[1]["issuer"] == "nemo:service"
    assert fake_store.calls[1]["subject"] == "models"
    assert fake_store.calls[1]["account_type"] == "service"


@pytest.mark.asyncio
async def test_delegated_fallback_does_not_assign_subject_email_to_actor(fake_store: _FakeStore):
    resolver = AccountResolver(AuthServiceConfig())

    context = await resolver.resolve_authz_input(
        {
            "principal_id": "actor-subject",
            "on_behalf_of_principal_id": "delegated-subject",
            "principal_email": "delegated@example.com",
        }
    )

    assert context.to_policy_fields() == {
        "caller_kind": "principal",
        "actor_account_id": "account-for-actor-subject",
        "actor_aliases": ["actor-subject"],
        "subject_account_id": "account-for-delegated-subject",
        "subject_aliases": ["delegated-subject", "delegated@example.com"],
    }
    assert fake_store.calls[0]["subject"] == "actor-subject"
    assert fake_store.calls[0]["primary_email"] is None
    assert fake_store.calls[0]["display_name"] == "actor-subject"
    assert fake_store.calls[1]["subject"] == "delegated-subject"
    assert fake_store.calls[1]["primary_email"] == "delegated@example.com"


_ACTOR_AND_DELEGATE_INPUT = {
    "principal_id": "actor-subject",
    "on_behalf_of_principal_id": "delegated-subject",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "reads_cache"),
    [
        ("POST", "/apis/auth/v2/access-keys", False),
        ("post", "/apis/auth/v2/access-keys", False),
        ("POST", "/apis/auth/v2/access-keys/ak_123/rotate", False),
        ("POST", "/apis/auth/v2/access-keys/", False),
        ("POST", "/apis/auth/v2/access-keys/ak_123/rotate/", False),
        ("GET", "/apis/auth/v2/access-keys", True),
        ("POST", "/apis/auth/v2/access-keys/ak_123/suspend", True),
        ("POST", "/apis/auth/v2/access-keys/ak_123/unsuspend", True),
        ("DELETE", "/apis/auth/v2/access-keys/ak_123", True),
        ("POST", "/apis/jobs/v2/workspaces/default/jobs", True),
    ],
)
async def test_access_key_issuance_resolves_identities_from_the_database(
    fake_store: _FakeStore, method: str, path: str, reads_cache: bool
):
    """Issuing a key checks the caller's and the delegate's current identity status, not a cached copy."""
    await AccountResolver(AuthServiceConfig()).resolve_authz_input(
        {**_ACTOR_AND_DELEGATE_INPUT, "method": method, "path": path}
    )

    assert [call["use_cache"] for call in fake_store.calls] == [reads_cache, reads_cache]


@pytest.mark.asyncio
async def test_input_without_a_method_and_path_reads_the_cache(fake_store: _FakeStore):
    await AccountResolver(AuthServiceConfig()).resolve_authz_input(_ACTOR_AND_DELEGATE_INPUT)

    assert [call["use_cache"] for call in fake_store.calls] == [True, True]


def test_every_access_key_post_route_is_classified_as_issuing_or_not():
    """A new POST route under access keys must be classified, so a new way to mint a key skips the cache."""
    issuing = {"/v2/access-keys", "/v2/access-keys/{jti}/rotate"}
    not_issuing = {"/v2/access-keys/{jti}/suspend", "/v2/access-keys/{jti}/unsuspend"}

    post_routes = {
        route.path
        for route in access_key_endpoints.router.routes
        if isinstance(route, APIRoute) and "POST" in (route.methods or set())
    }

    assert post_routes == issuing | not_issuing
    for route_path in post_routes:
        concrete = "/apis/auth" + route_path.replace("{jti}", "ak_123")
        assert account_resolution._issues_access_key({"method": "POST", "path": concrete}) == (route_path in issuing)
