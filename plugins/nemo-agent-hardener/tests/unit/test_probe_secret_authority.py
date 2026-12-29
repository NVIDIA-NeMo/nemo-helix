# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Model probes keep the caller's Secret permissions across both auth transports."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from nemo_agent_hardener_plugin.cli import credentials
from nemo_agent_hardener_plugin.config import AgentHardenerConfig
from nemo_agent_hardener_plugin.jobs import _common
from nemo_agent_hardener_plugin.jobs.errors import CATEGORY_MISSING_CREDENTIAL, AgentHardenerRunError
from nemo_helix_plugin.auth import AuthContext, RuntimePrincipal
from nemo_helix_plugin.client.auth import AsyncClientTokenProvider
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.client_provider import DefaultNemoClientProvider

_PLATFORM = "https://platform.example"
_DEFAULT_SECRET = "agent-hardener-inference-key"


@pytest.fixture(autouse=True)
def operator_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = AgentHardenerConfig(operator_env_file=tmp_path / "operator.env")
    monkeypatch.setattr(AgentHardenerConfig, "get", lambda: config)
    monkeypatch.setenv("INFERENCE_API_KEY", "synthetic-operator-key")


@pytest.mark.parametrize("workload_exchange", [False, True], ids=["trusted-headers", "workload-exchange"])
@pytest.mark.parametrize(
    ("ref", "workspace", "name"),
    [(None, "default", _DEFAULT_SECRET), ("other/provider-key", "other", "provider-key")],
)
async def test_probe_reads_as_hardener_delegated_to_verified_creator(
    monkeypatch: pytest.MonkeyPatch, workload_exchange: bool, ref: str | None, workspace: str, name: str
) -> None:
    creator = AuthContext(
        principal_id="service:submitter",
        principal_on_behalf_of="service-account:creator",
        principal_on_behalf_of_groups=["secret-readers"],
        principal_on_behalf_of_account_id="account-creator",
    )
    monkeypatch.setattr(_common, "platform_auth_enabled", lambda: True)
    monkeypatch.setattr(_common, "current_auth_context", lambda: creator)
    monkeypatch.setenv("NHX_BASE_URL", _PLATFORM)
    token_provider = Mock(spec=AsyncClientTokenProvider)
    token_provider.get_access_token_or_none_async.return_value = "synthetic-hardener-delegation"

    secret_path = f"/apis/secrets/v2/workspaces/{workspace}/secrets/{name}"
    requests: list[str] = []

    def request_metadata(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        assert request.url.path == secret_path
        assert request.headers["Authorization"] == "Bearer synthetic-original-caller"
        return httpx.Response(200, json={"name": name, "workspace": workspace})

    def read_secret(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        assert request.url.path == f"{secret_path}/access"
        if workload_exchange:
            assert request.headers["Authorization"] == "Bearer synthetic-hardener-delegation"
            assert "X-NHX-Principal-Id" not in request.headers
        else:
            assert request.headers["X-NHX-Principal-Id"] == "service:agent-hardener"
            assert request.headers["X-NHX-Principal-On-Behalf-Of"] == "service-account:creator"
            assert request.headers["X-NHX-Principal-On-Behalf-Of-Groups"] == "secret-readers"
            assert request.headers["X-NHX-Subject-Account-Id"] == "account-creator"
            assert "Authorization" not in request.headers
        return httpx.Response(
            200, json={"id": "key-id", "name": name, "workspace": workspace, "value": "synthetic-key"}
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(read_secret)) as delegated_http,
        httpx.AsyncClient(transport=httpx.MockTransport(request_metadata)) as request_http,
    ):

        @asynccontextmanager
        async def delegated_client(
            *, as_service: str, internal: bool, on_behalf_of: RuntimePrincipal
        ) -> AsyncGenerator[AsyncNemoClient]:
            assert as_service == "agent-hardener"
            assert internal is True
            assert on_behalf_of.id == "service-account:creator"
            assert list(on_behalf_of.groups) == ["secret-readers"]
            assert on_behalf_of.account_id == "account-creator"
            if workload_exchange:
                async with AsyncNemoClient(
                    base_url=_PLATFORM, auth=token_provider, http_client=delegated_http
                ) as client:
                    yield client
            else:
                provider = DefaultNemoClientProvider()
                async with provider.get_async_nemo_client(
                    as_service=as_service, internal=internal, on_behalf_of=on_behalf_of
                ) as client:
                    yield client.with_http_client(delegated_http)

        monkeypatch.setattr(_common, "get_async_nemo_client", delegated_client)
        async with AsyncNemoClient(
            base_url=_PLATFORM,
            http_client=request_http,
            default_headers={"Authorization": "Bearer synthetic-original-caller"},
        ) as client:
            assert await _common.resolve_probe_model_keys(client, {ref}, workspace="default") == {ref: "synthetic-key"}

    assert requests == [secret_path, f"{secret_path}/access"]
    if workload_exchange:
        token_provider.get_access_token_or_none_async.assert_awaited_once()
    else:
        token_provider.get_access_token_or_none_async.assert_not_awaited()


@pytest.mark.parametrize("creator", [None, AuthContext(principal_id="service:hardener")])
async def test_missing_or_internal_creator_stops_before_reading_any_secret(
    monkeypatch: pytest.MonkeyPatch, creator: AuthContext | None
) -> None:
    monkeypatch.setattr(_common, "platform_auth_enabled", lambda: True)
    monkeypatch.setattr(_common, "current_auth_context", lambda: creator)
    create_client = Mock(side_effect=AssertionError("cannot mint credentials without a user or service account"))
    monkeypatch.setattr(_common, "get_async_nemo_client", create_client)

    def unexpected(_: httpx.Request) -> httpx.Response:
        raise AssertionError("Secret service may not be contacted")

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as http_client,
        AsyncNemoClient(base_url=_PLATFORM, http_client=http_client) as client,
    ):
        with pytest.raises(PermissionError, match="requires an authenticated"):
            await _common.resolve_probe_model_keys(client, {None}, workspace="default")

    create_client.assert_not_called()


async def test_original_scope_denial_stops_before_creating_delegated_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_common, "platform_auth_enabled", lambda: True)
    monkeypatch.setattr(_common, "current_auth_context", lambda: AuthContext(principal_id="creator"))
    create_client = Mock(side_effect=AssertionError("cannot widen the original scope"))
    monkeypatch.setattr(_common, "get_async_nemo_client", create_client)

    def deny(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/apis/secrets/v2/workspaces/default/secrets/{_DEFAULT_SECRET}"
        assert request.headers["Authorization"] == "Bearer synthetic-scoped-caller"
        return httpx.Response(403, json={"detail": "token lacks secrets:read"})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(deny)) as http_client,
        AsyncNemoClient(
            base_url=_PLATFORM,
            http_client=http_client,
            default_headers={"Authorization": "Bearer synthetic-scoped-caller"},
        ) as client,
    ):
        with pytest.raises(PermissionDeniedError):
            await _common.resolve_probe_model_keys(client, {None}, workspace="default")

    create_client.assert_not_called()


@pytest.mark.parametrize("status", [200, 403, 404])
async def test_probe_preserves_workload_credential_and_never_uses_operator_key(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    monkeypatch.setattr(_common, "platform_auth_enabled", lambda: True)
    monkeypatch.setattr(
        _common, "current_auth_context", lambda: AuthContext(principal_id="job-actor", principal_on_behalf_of="creator")
    )
    create_client = Mock(side_effect=AssertionError("must retain the original workload's grant"))
    monkeypatch.setattr(_common, "get_async_nemo_client", create_client)

    def read(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/apis/secrets/v2/workspaces/default/secrets/{_DEFAULT_SECRET}/access"
        assert request.headers["Authorization"] == "Bearer synthetic-workload"
        return httpx.Response(
            status,
            json={"id": "key-id", "name": _DEFAULT_SECRET, "workspace": "default", "value": "synthetic-granted-key"},
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(read)) as http_client,
        AsyncNemoClient(
            base_url=_PLATFORM, http_client=http_client, default_headers={"Authorization": "Bearer synthetic-workload"}
        ) as client,
    ):
        if status == 403:
            with pytest.raises(PermissionDeniedError):
                await _common.resolve_probe_model_keys(client, {None}, workspace="default")
        elif status == 404:
            with pytest.raises(AgentHardenerRunError, match="No provisioned inference key") as exc:
                await _common.resolve_probe_model_keys(client, {None}, workspace="default")
            assert exc.value.category == CATEGORY_MISSING_CREDENTIAL
        else:
            result = await _common.resolve_probe_model_keys(client, {None}, workspace="default")
            assert result == {None: "synthetic-granted-key"}

    create_client.assert_not_called()


@pytest.mark.parametrize("status", [403, 404])
async def test_unauthenticated_legacy_fallback_requires_an_absent_default(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    monkeypatch.setattr(_common, "platform_auth_enabled", lambda: False)
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(status))) as http_client,
        AsyncNemoClient(base_url=_PLATFORM, http_client=http_client) as client,
    ):
        if status == 403:
            with pytest.raises(PermissionDeniedError):
                await _common.resolve_probe_model_keys(client, {None}, workspace="default")
        else:
            assert await _common.resolve_probe_model_keys(client, {None}, workspace="default") == {
                None: "synthetic-operator-key"
            }


@pytest.mark.parametrize("reason", ["undeclared", "replaced"])
def test_worker_secret_denial_uses_its_own_credential_and_stops_before_fallback(reason: str) -> None:
    def deny(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/apis/secrets/v2/workspaces/default/secrets/{_DEFAULT_SECRET}/access"
        assert request.headers["Authorization"] == "Bearer synthetic-job-token"
        return httpx.Response(403, json={"detail": reason})

    with (
        httpx.Client(transport=httpx.MockTransport(deny)) as http_client,
        NemoClient(
            base_url=_PLATFORM, http_client=http_client, default_headers={"Authorization": "Bearer synthetic-job-token"}
        ) as client,
        pytest.raises(PermissionDeniedError),
    ):
        _common.resolve_model_key(client, None, workspace="default")


@pytest.mark.parametrize("workspace", ["default", "operators"])
def test_cli_setup_uses_the_operator_client(monkeypatch: pytest.MonkeyPatch, workspace: str) -> None:
    config = AgentHardenerConfig.get()
    if workspace != "default":
        config.inference_secret_name = f"{workspace}/{_DEFAULT_SECRET}"

    def read(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/apis/secrets/v2/workspaces/{workspace}/secrets/{_DEFAULT_SECRET}/access"
        assert request.headers["Authorization"] == "Bearer synthetic-cli-operator"
        return httpx.Response(
            200, json={"id": "key-id", "name": _DEFAULT_SECRET, "workspace": workspace, "value": "provisioned-value"}
        )

    with (
        httpx.Client(transport=httpx.MockTransport(read)) as http_client,
        NemoClient(
            base_url=_PLATFORM,
            http_client=http_client,
            default_headers={"Authorization": "Bearer synthetic-cli-operator"},
        ) as client,
    ):
        monkeypatch.setattr(credentials, "platform_client", lambda: client)
        assert credentials.resolve_inference_key(AgentHardenerConfig.get()) == (
            "provisioned-value",
            f"secret '{config.inference_secret_name}'",
        )


def test_qualified_operator_key_is_reserved_only_in_its_source_workspace() -> None:
    AgentHardenerConfig.get().inference_secret_name = "operators/key"
    choice = _common.ModelChoice(base_url="https://custom.example", api_key_secret="operators/key")
    assert _common.uses_provisioned_key_at_custom_endpoint(choice, workspace="team")
    choice.api_key_secret = "team/key"
    assert not _common.uses_provisioned_key_at_custom_endpoint(choice, workspace="team")
