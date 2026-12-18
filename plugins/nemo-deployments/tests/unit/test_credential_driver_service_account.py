# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The driver authenticating through its Kubernetes service-account token, without a running Helix."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import mock_open, patch
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from nemo_deployments_plugin.backends.openshell.credential_driver import service_account
from nemo_deployments_plugin.backends.openshell.credential_driver.service_account import (
    ServiceAccountExchangeError,
    ServiceAccountTokenProvider,
)
from nemo_deployments_plugin.backends.openshell.credential_driver.sidecar import (
    CredentialInitializationError,
    prepare_credentials,
)
from nemo_helix_plugin.client.auth import AsyncClientTokenProviderAdapter
from nemo_helix_plugin.secrets.client import AsyncSecretsClient

KEY = b"test-only-registration-key-32-bytes"
HELIX_URL = "https://helix.internal:8080"


def _access_token(subject: str, **claims: object) -> str:
    return jwt.encode({"sub": subject, "iss": "https://helix.example/apis/auth", **claims}, "k" * 32)


class FakeHelix:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.subject = "service:openshell-credential-driver"
        self.claims: dict[str, object] = {}
        self.expires_in = 300
        self.issued = 0
        self.token_endpoint = "https://helix.example/apis/auth/token"

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/apis/auth/discovery":
            return httpx.Response(
                200,
                json={
                    "oidc": {
                        "workload_token_exchange_enabled": True,
                        # The advertised endpoint names another host; the driver keeps to its own Helix URL.
                        "workload_token_endpoint": self.token_endpoint,
                        "workload_client_id": "nemo-helix-workload",
                        "workload_audience": "nemo-helix",
                    }
                },
            )
        assert request.url.path == "/apis/auth/token"
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "invalid_request"})
        self.issued += 1
        return httpx.Response(
            200,
            json={
                "access_token": _access_token(self.subject, n=self.issued, **self.claims),
                "expires_in": self.expires_in,
            },
        )

    def exchanges(self) -> list[dict[str, list[str]]]:
        return [parse_qs(r.content.decode()) for r in self.requests if r.url.path == "/apis/auth/token"]


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def _projected_token(directory: Path, value: str) -> Path:
    """Lay out a token like a Kubernetes projected volume: token -> ..data/token -> ..<timestamp>/token."""
    timestamped = directory / f"..{value}"
    timestamped.mkdir()
    (timestamped / "token").write_text(value)
    data = directory / "..data"
    data.unlink(missing_ok=True)
    data.symlink_to(timestamped.name)
    if not (directory / "token").is_symlink():
        (directory / "token").symlink_to("..data/token")
    return directory / "token"


def _provider(path: Path, helix: FakeHelix, clock: Clock) -> ServiceAccountTokenProvider:
    return ServiceAccountTokenProvider(
        path,
        HELIX_URL,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(helix.handle)),
        clock=clock,
    )


async def test_projected_token_is_always_exchanged_as_a_jwt(tmp_path: Path) -> None:
    helix = FakeHelix()
    helix.status = 400
    # The generic SDK infers a Docker proof from this prefix. The driver must not.
    path = _projected_token(tmp_path, "nhx_obo_v1.not-a-projected-jwt")
    with pytest.raises(ServiceAccountExchangeError, match="HTTP 400"):
        await _provider(path, helix, Clock()).get_access_token_async()
    assert helix.exchanges()[0]["subject_token_type"] == ["urn:ietf:params:oauth:token-type:jwt"]
    assert all("authorization" not in request.headers for request in helix.requests)


async def test_driver_reexchanges_before_expiry_and_rereads_the_rotated_token_file(tmp_path: Path) -> None:
    helix, clock = FakeHelix(), Clock()
    path = _projected_token(tmp_path, "sa-token-one")
    provider = _provider(path, helix, clock)

    first = await provider.get_access_token_async()
    clock.now += 149
    assert await provider.get_access_token_async() == first
    assert len(helix.exchanges()) == 1

    _projected_token(tmp_path, "sa-token-two")  # The kubelet rotated the token.
    clock.now += 1  # Half of the 300-second lifetime has passed: exchange again, before expiry.
    second = await provider.get_access_token_async()

    assert second != first
    assert jwt.decode(second, options={"verify_signature": False})["sub"] == "service:openshell-credential-driver"
    assert [exchange["subject_token"] for exchange in helix.exchanges()] == [["sa-token-one"], ["sa-token-two"]]
    exchange = helix.exchanges()[0]
    assert exchange["subject_token_type"] == ["urn:ietf:params:oauth:token-type:jwt"]
    assert exchange["client_id"] == ["nemo-helix-workload"]
    assert exchange["audience"] == ["nemo-helix"]
    assert {str(request.url.host) for request in helix.requests} == {"helix.internal"}
    assert sum(request.url.path == "/apis/auth/discovery" for request in helix.requests) == 1


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("refused", "HTTP 400"),
        ("unmapped", "did not map this service account"),
        ("delegated", "did not map this service account"),
        ("service-with-actor", "did not map this service account"),
        ("no-expiry", "unusable access token"),
        ("huge-expiry", "unusable access token"),
    ],
)
async def test_driver_fails_closed_when_helix_does_not_return_its_service_token(
    tmp_path: Path, change: str, message: str
) -> None:
    helix = FakeHelix()
    if change == "refused":
        helix.status = 400
    elif change == "unmapped":
        # An unmapped service account exchanges for its own workload identity.
        helix.subject = "system:serviceaccount:openshell:openshell"
    elif change == "delegated":
        helix.subject = "user-1"
    elif change == "service-with-actor":
        helix.claims["act"] = {"sub": "user-1"}
    elif change == "huge-expiry":
        helix.expires_in = 10**399
    else:
        helix.expires_in = 0
    provider = _provider(_projected_token(tmp_path, "sa-token"), helix, Clock())

    with pytest.raises(ServiceAccountExchangeError, match=message):
        await provider.get_access_token_async()


async def test_driver_uses_cached_token_only_until_the_safety_margin_on_read_error(tmp_path: Path) -> None:
    helix, clock = FakeHelix(), Clock()
    provider = _provider(_projected_token(tmp_path, "sa-token"), helix, clock)
    first = await provider.get_access_token_async()

    with patch(
        "nemo_deployments_plugin.backends.openshell.credential_driver.service_account.open", mock_open()
    ) as opened:
        opened.return_value.read.side_effect = OSError("read failed")
        clock.now += 150  # Refresh is due.
        assert await provider.get_access_token_async() == first
        clock.now += 120  # The cached token has 30 seconds left.
        with pytest.raises(ServiceAccountExchangeError, match="Cannot read"):
            await provider.get_access_token_async()
    assert len(helix.exchanges()) == 1


async def test_stalled_refresh_leaves_time_for_the_secret_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    helix, clock = FakeHelix(), Clock()
    provider = _provider(_projected_token(tmp_path, "sa-token"), helix, clock)
    first = await provider.get_access_token_async()
    clock.now += 150
    started = asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/apis/auth/token":
            started.set()
            return await asyncio.Future[httpx.Response]()
        assert request.url.path.endswith("/secrets/test-secret/access")
        assert request.headers["Authorization"] == f"Bearer {first}"
        return httpx.Response(200, json={"id": "id", "workspace": "team", "name": "test-secret", "value": "ok"})

    def http_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    provider.http_client_factory = http_client
    assert service_account._REFRESH_TIMEOUT_SECONDS < 15  # The driver's deadline includes the Secrets request.
    async with asyncio.timeout(2):
        # Caller cancellation is not a failed refresh and must not delay a retry.
        caller = asyncio.create_task(provider.get_access_token_async())
        await started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        started.clear()
        monkeypatch.setattr(service_account, "_REFRESH_TIMEOUT_SECONDS", 0.1)
        async with AsyncSecretsClient(
            base_url=HELIX_URL,
            auth=AsyncClientTokenProviderAdapter(provider),
            http_client=http_client(),
            owns_http_client=True,
        ) as secrets_client:
            response = await secrets_client.access_secret(workspace="team", name="test-secret")
            assert response.data().value == "ok"
        assert started.is_set()
        clock.now += 120  # The cached token has reached the safety margin.
        with pytest.raises(ServiceAccountExchangeError, match="timed out"):
            await provider.get_access_token_async()


async def test_concurrent_callers_share_a_failed_refresh_across_the_expiry_margin(tmp_path: Path) -> None:
    helix, clock = FakeHelix(), Clock()
    provider = _provider(_projected_token(tmp_path, "sa-token"), helix, clock)
    first = await provider.get_access_token_async()

    clock.now += 150
    helix.status = 503
    tokens = await asyncio.gather(*(provider.get_access_token_async() for _ in range(8)))
    assert tokens == [first] * 8
    assert len(helix.exchanges()) == 2  # Initial exchange and one failed refresh.

    clock.now += 5
    assert await provider.get_access_token_async() == first
    assert len(helix.exchanges()) == 3

    clock.now += 114  # A failed retry one second before the safety margin cannot extend it.
    assert await provider.get_access_token_async() == first
    assert len(helix.exchanges()) == 4
    clock.now += 1
    with pytest.raises(ServiceAccountExchangeError):
        await provider.get_access_token_async()
    assert len(helix.exchanges()) == 4  # The cutoff does not shorten the retry delay.

    clock.now += 4
    results = await asyncio.gather(*(provider.get_access_token_async() for _ in range(8)), return_exceptions=True)
    assert all(isinstance(result, ServiceAccountExchangeError) for result in results)
    assert len(helix.exchanges()) == 5  # One failed retry, even without a usable token.


async def test_driver_keeps_its_valid_token_through_a_failed_refresh_and_fails_once_it_lapses(
    tmp_path: Path,
) -> None:
    helix, clock = FakeHelix(), Clock()
    provider = _provider(_projected_token(tmp_path, "sa-token"), helix, clock)
    first = await provider.get_access_token_async()

    helix.status = 503
    clock.now += 150  # Refresh is due, and Helix is down.
    assert await provider.get_access_token_async() == first
    clock.now += 100  # Still inside the token's lifetime minus the margin.
    assert await provider.get_access_token_async() == first

    clock.now += 50  # The token has expired.
    with pytest.raises(ServiceAccountExchangeError, match="HTTP 503"):
        await provider.get_access_token_async()

    helix.status = 200
    clock.now += 4
    with pytest.raises(ServiceAccountExchangeError):
        await provider.get_access_token_async()
    clock.now += 1
    assert await provider.get_access_token_async() != first


@pytest.mark.parametrize(
    "endpoint",
    [".attacker.example/apis/auth/token", "apis/auth/token", "", "https://[broken/token"],
)
async def test_driver_refuses_a_token_endpoint_that_could_leave_its_helix_url(tmp_path: Path, endpoint: str) -> None:
    helix = FakeHelix()
    helix.token_endpoint = endpoint
    provider = _provider(_projected_token(tmp_path, "sa-token"), helix, Clock())

    with pytest.raises(ServiceAccountExchangeError):
        await provider.get_access_token_async()
    assert not helix.exchanges()


async def test_driver_refuses_a_missing_or_empty_service_account_token_file(tmp_path: Path) -> None:
    helix = FakeHelix()
    with pytest.raises(ServiceAccountExchangeError, match="Cannot open"):
        await _provider(tmp_path / "missing", helix, Clock()).get_access_token_async()
    (tmp_path / "empty").write_text("\n")
    with pytest.raises(ServiceAccountExchangeError, match="must hold a token"):
        await _provider(tmp_path / "empty", helix, Clock()).get_access_token_async()
    (tmp_path / "directory").mkdir()
    with pytest.raises(ServiceAccountExchangeError, match="regular file"):
        await _provider(tmp_path / "directory", helix, Clock()).get_access_token_async()
    assert not helix.requests


def test_service_account_sidecar_needs_no_helix_token_and_removes_a_staged_one(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "registration.key").write_bytes(KEY)
    (source / "helix.token").write_bytes(b"static-service-token")
    destination = tmp_path / "private"
    prepare_credentials(source, destination)
    assert (destination / "helix.token").exists()

    (source / "helix.token").unlink()
    prepare_credentials(source, destination, service_account_token=True)

    assert (destination / "registration.key").read_bytes() == KEY
    assert not (destination / "helix.token").exists()
    with pytest.raises(CredentialInitializationError, match="either"):
        prepare_credentials(source, destination, auth_disabled=True, service_account_token=True)
