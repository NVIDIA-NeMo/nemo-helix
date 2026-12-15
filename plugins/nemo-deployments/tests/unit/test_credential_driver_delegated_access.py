# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Workload proof bindings: the driver exchanges the proof and returns only the access token."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import time_machine
from nemo_deployments_plugin.backends.openshell.credential_driver import wire
from nemo_deployments_plugin.backends.openshell.credential_driver.delegated_access import (
    DelegatedAccessExchange,
    DelegatedAccessToken,
)
from nemo_deployments_plugin.backends.openshell.credential_driver.exchange import ExchangeUnavailable
from nemo_deployments_plugin.backends.openshell.credential_driver.registry import BindingRegistry, ProviderOwner
from nemo_deployments_plugin.backends.openshell.credential_driver.service import CredentialDriver
from nemo_deployments_plugin.backends.openshell.credential_driver.tickets import (
    BindingScope,
    RegistrationDenied,
    RegistrationTickets,
)
from nemo_helix_plugin.openshell.types import GatewayWorkload
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from pydantic import ValidationError

KEY = b"test-only-registration-key-32-bytes"
HELIX = "https://helix.example"
PROOF = "nhx_obo_v1.ZGVsZWdhdGlvbg.c2VjcmV0LXByb29mLW5ldmVyLWxvZy10aGlz"
ACCESS_TOKEN = "delegated-access-token"
WORKLOAD = GatewayWorkload(
    kind="job", workspace="helix-team", name="job-1", id="step-1", attempt_id="attempt-1", step_name="run"
)


def proof_scope(**updates: Any) -> BindingScope:
    fields: dict[str, Any] = {
        "gateway_id": "gateway-a",
        "gateway_workspace": "openshell-team",
        "provider": "job-platform",
        "credential_key": "NHX_PLATFORM_ACCESS_TOKEN",
        "workload_proof": PROOF,
        "job_id": "job-1",
        "principal_id": "user-1",
        "workload": WORKLOAD,
    }
    return BindingScope(**{**fields, **updates})


class Harness:
    def __init__(self, directory: Path) -> None:
        self.tickets = RegistrationTickets(KEY, "gateway-a")
        self.registry = BindingRegistry(directory / "bindings.db", self.tickets)
        self.owner = ProviderOwner(
            workspace="openshell-team",
            provider="job-platform",
            provider_id="provider-uuid",
            credential_key="NHX_PLATFORM_ACCESS_TOKEN",
        )
        self.platform_calls: list[httpx.Request] = []
        self.exchange_calls: list[httpx.Request] = []
        self.step_status = "active"
        self.exchange_status = 200
        self.expires_in: Any = 300
        self.discovery: dict[str, Any] = {
            "workload_token_exchange_enabled": True,
            "workload_client_id": "nemo-helix-workload",
            "workload_token_endpoint": "https://advertised.example/apis/auth/token",
            "workload_audience": "nemo-helix",
            "workload_scope": "openid email groups",
        }
        self.client = AsyncSecretsClient(
            base_url=HELIX,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.platform)),
            owns_http_client=True,
        )
        self.exchange = DelegatedAccessExchange(
            HELIX, httpx.AsyncClient(transport=httpx.MockTransport(self.exchange_http))
        )
        self.driver = CredentialDriver(self.registry, self.client, delegated_access=self.exchange)

    def platform(self, request: httpx.Request) -> httpx.Response:
        self.platform_calls.append(request)
        assert "/apis/jobs/" in request.url.path, "a proof binding reads no secret and asks no PDP"
        if request.url.path.endswith("/steps/run"):
            return httpx.Response(
                200,
                json={
                    "id": "step-1",
                    "entity_id": "step-1",
                    "parent": "attempt-1",
                    "attempt_id": "attempt-1",
                    "name": "run",
                    "workspace": "helix-team",
                    "status": self.step_status,
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "job-id",
                "attempt_id": "attempt-1",
                "name": "job-1",
                "workspace": "helix-team",
                "source": "test",
                "platform_spec": {
                    "steps": [{"name": "run", "executor": {"provider": "subprocess", "command": ["true"]}}]
                },
                "fileset": "results",
                "status": "active",
            },
        )

    def exchange_http(self, request: httpx.Request) -> httpx.Response:
        self.exchange_calls.append(request)
        assert request.url.host == "helix.example"
        assert "authorization" not in request.headers
        assert not any(name.lower().startswith("x-nhx-") for name in request.headers)
        if request.url.path == "/apis/auth/discovery":
            return httpx.Response(200, json={"auth_enabled": True, "oidc": self.discovery})
        assert request.url.path == "/apis/auth/token"
        if self.exchange_status != 200:
            return httpx.Response(self.exchange_status, json={"error": "invalid_request", "error_description": PROOF})
        return httpx.Response(
            200, json={"access_token": ACCESS_TOKEN, "token_type": "Bearer", "expires_in": self.expires_in}
        )

    def register(self, scope: BindingScope | None = None) -> str:
        return self.registry.register(self.owner, self.tickets.sign(scope or proof_scope()))

    def request(self, handle: str) -> dict[str, Any]:
        return {
            "credentials": [
                {**self.owner.model_dump(), "handle": {"driver": "nemo", "handle": handle}, "request_id": "read"}
            ]
        }

    async def resolve(self, handle: str) -> dict[str, Any]:
        return wire.data(await self.driver._dispatch("ResolveCredentials", self.request(handle)))["credentials"][0]


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Harness]:
    with time_machine.travel(1_800_000_000, tick=False):
        yield Harness(tmp_path)


@pytest.mark.parametrize(
    "updates",
    [
        {"secret_workspace": "helix-team", "secret_name": "token"},
        {"workload_proof": None},
        {"workload_proof": None, "secret_workspace": "helix-team"},
        {"workload": None},
        {"principal_id": None},
    ],
)
def test_binding_names_exactly_one_source_and_a_proof_needs_its_workload_and_creator(updates: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as error:
        proof_scope(**updates)
    assert PROOF not in str(error.value.errors(include_input=False))


def test_proof_stays_out_of_reprs_and_survives_the_signed_ticket(harness: Harness) -> None:
    scope = proof_scope()
    assert PROOF not in repr(scope)
    claims = harness.tickets.verify(harness.tickets.sign(scope))
    assert claims.workload_proof == PROOF
    assert PROOF not in repr(claims)


async def test_resolution_exchanges_the_proof_and_returns_only_the_access_token(harness: Harness) -> None:
    handle = harness.register()

    credential = await harness.resolve(handle)

    assert credential["value"] == ACCESS_TOKEN
    discovery, exchange = harness.exchange_calls
    assert discovery.method == "GET"
    assert {key: values[0] for key, values in parse_qs(exchange.content.decode()).items()} == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "client_id": "nemo-helix-workload",
        "subject_token": PROOF,
        "subject_token_type": "urn:nvidia:nemo:params:oauth:token-type:docker-opaque-workload-proof",
        "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "audience": "nemo-helix",
        "scope": "openid email groups",
    }
    # The token endpoint path is discovered; the host is always the driver's own Helix.
    assert str(exchange.url) == f"{HELIX}/apis/auth/token"
    # Discovery is cached, and each resolution mints a fresh token.
    await harness.resolve(handle)
    assert [call.method for call in harness.exchange_calls] == ["GET", "POST", "POST"]


@pytest.mark.parametrize(
    ("cache_lifetime", "expires_in", "served_for"), [(300, 300, 270), (60, 300, 270), (300, 90, 60)]
)
async def test_served_lifetime_ends_before_the_token_whatever_the_cache_lifetime(
    harness: Harness, cache_lifetime: int, expires_in: int, served_for: int
) -> None:
    harness.driver = CredentialDriver(
        harness.registry, harness.client, cache_lifetime=cache_lifetime, delegated_access=harness.exchange
    )
    harness.expires_in = expires_in

    credential = await harness.resolve(harness.register())

    expires = datetime.fromisoformat(credential["expiration_time"]).timestamp()
    assert expires == 1_800_000_000 + served_for


async def test_token_that_expires_inside_the_margin_is_not_served(harness: Harness) -> None:
    harness.expires_in = 30
    with pytest.raises(RegistrationDenied, match="expires too soon"):
        await harness.resolve(harness.register())


@pytest.mark.parametrize("status", [307, 308])
async def test_exchange_never_forwards_credentials_or_follows_redirects(harness: Harness, status: int) -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "helix.example"
        if request.method == "GET":
            return harness.exchange_http(request)
        return httpx.Response(status, headers={"Location": "https://other.example/token"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect), auth=("user", "pass"), follow_redirects=True
    ) as http_client:
        harness.exchange.http_client = http_client
        with pytest.raises(ExchangeUnavailable, match=f"HTTP {status}"):
            await harness.resolve(harness.register())


async def test_inactive_workload_is_denied_before_any_exchange(harness: Harness) -> None:
    handle = harness.register()
    harness.step_status = "completed"

    with pytest.raises(RegistrationDenied, match="no longer active"):
        await harness.resolve(handle)

    assert not harness.exchange_calls


@pytest.mark.parametrize("status", [400, 401, 403])
async def test_refused_exchange_is_denied_without_echoing_helix(harness: Harness, status: int) -> None:
    handle = harness.register()
    harness.exchange_status = status

    with pytest.raises(RegistrationDenied) as error:
        await harness.resolve(handle)

    assert str(error.value) == "The workload delegation is not active."


@pytest.mark.parametrize(
    "failure",
    ["http-500", "transport", "bad-json", "no-token", "bad-expiry", "huge-expiry", "bad-endpoint", "malformed-url"],
)
async def test_exchange_outage_is_unavailable_not_denied(harness: Harness, failure: str) -> None:
    handle = harness.register()
    if failure == "http-500":
        harness.exchange_status = 500
    elif failure == "bad-expiry":
        harness.expires_in = True
    elif failure == "huge-expiry":
        harness.expires_in = 10**399
    elif failure == "bad-endpoint":
        harness.discovery["workload_token_endpoint"] = "token"
    elif failure == "malformed-url":
        harness.discovery["workload_token_endpoint"] = "https://[broken/token"
    else:

        def broken(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/apis/auth/discovery":
                return httpx.Response(200, json={"oidc": harness.discovery})
            if failure == "transport":
                raise httpx.ConnectError(f"cannot connect with {PROOF}")
            return httpx.Response(200, content=b"not json" if failure == "bad-json" else b'{"expires_in": 300}')

        harness.exchange.http_client = httpx.AsyncClient(transport=httpx.MockTransport(broken))

    with pytest.raises(ExchangeUnavailable) as error:
        await harness.resolve(handle)

    # ConnectionError maps to gRPC UNAVAILABLE in dispatch, so the gateway retries.
    assert isinstance(error.value, OSError)
    assert PROOF not in str(error.value)
    assert error.value.__cause__ is None


async def test_helix_without_token_exchange_is_denied(harness: Harness) -> None:
    harness.discovery["workload_token_exchange_enabled"] = False
    with pytest.raises(RegistrationDenied, match="does not run workload token exchange"):
        await harness.resolve(harness.register())


async def test_registration_is_refused_when_helix_does_not_advertise_token_exchange(harness: Harness) -> None:
    """Provisioning fails, rather than the workload's first Helix call. No proof is sent to find out."""
    store = {**harness.owner.model_dump(), "value": harness.tickets.sign(proof_scope()).get_secret_value()}
    harness.discovery["workload_token_exchange_enabled"] = False

    with pytest.raises(RegistrationDenied, match="does not run workload token exchange"):
        await harness.driver._dispatch("StoreCredential", store)

    assert [request.url.path for request in harness.exchange_calls] == ["/apis/auth/discovery"]
    harness.discovery["workload_token_exchange_enabled"] = True
    await harness.driver._dispatch("StoreCredential", store)
    assert {request.url.path for request in harness.exchange_calls} == {"/apis/auth/discovery"}


@pytest.mark.parametrize("auth_enabled", [True, False])
async def test_driver_without_delegated_access_refuses_registration_and_resolution(
    harness: Harness, auth_enabled: bool
) -> None:
    driver = CredentialDriver(harness.registry, harness.client, auth_enabled=auth_enabled)
    ticket = harness.tickets.sign(proof_scope())

    with pytest.raises(RegistrationDenied):
        await driver._dispatch("StoreCredential", {**harness.owner.model_dump(), "value": ticket.get_secret_value()})
    # A binding stored before the driver was reconfigured is refused too.
    handle = harness.registry.register(harness.owner, ticket)
    with pytest.raises(RegistrationDenied):
        await driver._dispatch("ResolveCredentials", harness.request(handle))

    assert not harness.exchange_calls


async def test_deleted_binding_stops_resolving(harness: Harness) -> None:
    handle = harness.register()
    await harness.driver._dispatch(
        "DeleteCredential", {**harness.owner.model_dump(), "handle": {"driver": "nemo", "handle": handle}}
    )

    with pytest.raises(RegistrationDenied, match="not active"):
        await harness.resolve(handle)

    assert not harness.exchange_calls


async def test_deleted_binding_drops_its_proof_and_still_blocks_a_retry(harness: Harness, tmp_path: Path) -> None:
    ticket = harness.tickets.sign(proof_scope())
    handle = harness.registry.register(harness.owner, ticket)
    database = tmp_path / "bindings.db"
    assert PROOF.encode() in database.read_bytes()

    harness.registry.delete(harness.owner, handle)

    assert PROOF.encode() not in database.read_bytes()
    with pytest.raises(RegistrationDenied, match="not active"):
        harness.registry.register(harness.owner, ticket)


async def test_revocation_during_the_exchange_wins(harness: Harness) -> None:
    handle = harness.register()

    class RevokingExchange(DelegatedAccessExchange):
        async def access_token(self, proof: str) -> DelegatedAccessToken:
            token = await super().access_token(proof)
            harness.registry.revoke_job("job-1")
            return token

    harness.driver = CredentialDriver(
        harness.registry,
        harness.client,
        delegated_access=RevokingExchange(HELIX, harness.exchange.http_client),
    )

    with pytest.raises(RegistrationDenied, match="not active"):
        await harness.resolve(handle)
