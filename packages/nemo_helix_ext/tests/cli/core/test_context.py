# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import inspect
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import httpx
import pytest
import typer
from nemo_helix_ext.cli.core.context import CLIContext
from nemo_helix_ext.config.models import NoAuthUser, OAuthUser
from nemo_helix_plugin.cli_state import CLIState, resolve_output_format
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.constants import WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR
from nemo_helix_plugin.secrets.client import SecretsClient


def test_cli_context_implements_the_plugin_cli_state_protocol():
    """Plugin commands depend on ``CLIState``, so ``CLIContext`` must keep matching it.

    ty skips ``packages/nemo_helix_ext``, so the annotated assignment only helps
    when this file is checked explicitly; the signature comparison runs in CI.
    """
    state: CLIState = CLIContext()
    assert state is not None

    members = [name for name, value in vars(CLIState).items() if callable(value) and not name.startswith("_")]
    assert members, "CLIState declares no members"
    for name in members:
        expected = inspect.signature(getattr(CLIState, name)).parameters
        actual = inspect.signature(getattr(CLIContext, name)).parameters
        assert [(p.name, p.kind, p.default is p.empty) for p in actual.values()] == [
            (p.name, p.kind, p.default is p.empty) for p in expected.values()
        ], f"CLIContext.{name} does not match CLIState.{name}"


def test_plugin_resolve_output_format_follows_cli_context_rules():
    """The shared resolver must give plugin commands the same answer core commands get."""
    typer_ctx = cast(typer.Context, SimpleNamespace(obj=CLIContext(overrides={"output_format": "markdown"})))
    assert resolve_output_format(typer_ctx) == "markdown"


def test_context_instances_are_independent():
    """Test that CLIContext instances don't share state."""
    ctx1 = CLIContext(overrides={"base_url": "http://ctx1.example.com"})
    ctx2 = CLIContext(overrides={"base_url": "http://ctx2.example.com"})

    assert ctx1.overrides["base_url"] == "http://ctx1.example.com"
    assert ctx2.overrides["base_url"] == "http://ctx2.example.com"


def test_verbosity_default():
    """Test that verbosity defaults to 0."""
    ctx = CLIContext()
    assert ctx.verbosity == 0


def test_verbosity_can_be_set():
    """Test that verbosity can be set."""
    ctx = CLIContext(verbosity=1)
    assert ctx.verbosity == 1


def test_overrides_default_to_empty():
    """Test that overrides default to empty dict."""
    ctx = CLIContext()
    assert ctx.overrides == {}


def test_get_output_format_with_override():
    """Test get_output_format returns override when provided."""
    ctx = CLIContext()
    # Override should be returned directly without loading config
    result = ctx.get_output_format(override="yaml")
    assert result == "yaml"


@pytest.mark.parametrize("tty", [True, False])
def test_get_output_format_keeps_explicit_global_table(monkeypatch: pytest.MonkeyPatch, tty: bool):
    """``nemo -f table`` is a request, not a default, so piping must not turn it into JSON."""
    monkeypatch.setattr("nemo_helix_ext.cli.core.api.is_tty", lambda: tty)
    assert CLIContext(overrides={"output_format": "table"}).get_output_format() == "table"


def test_get_output_format_turns_table_preference_into_json_when_piped(monkeypatch: pytest.MonkeyPatch):
    """A default or configured ``table`` still becomes JSON off a terminal, unless the command opts out."""
    monkeypatch.setattr("nemo_helix_ext.cli.core.api.is_tty", lambda: False)
    assert CLIContext().get_output_format() == "json"
    assert CLIContext().get_output_format(apply_non_tty_default=False) == "table"

    monkeypatch.setenv("NHX_OUTPUT_FORMAT", "table")
    assert CLIContext().get_output_format() == "json"


def test_get_timestamp_format_with_override():
    """Test get_timestamp_format returns override when provided."""
    ctx = CLIContext()
    result = ctx.get_timestamp_format(override="relative")
    assert result == "relative"


def test_get_no_truncate_with_override():
    """Test get_no_truncate returns override when provided."""
    ctx = CLIContext()
    result = ctx.get_no_truncate(override=True)
    assert result is True


def test_get_no_truncate_default():
    """Test get_no_truncate returns False by default."""
    ctx = CLIContext()
    result = ctx.get_no_truncate(override=None)
    assert result is False


def test_get_no_truncate_follows_the_global_flag():
    """``nemo --no-truncate`` reaches commands whose own flag was omitted; an explicit value still wins."""
    ctx = CLIContext(overrides={"truncate": False})
    assert ctx.get_no_truncate() is True
    assert ctx.get_no_truncate(override=False) is False


def test_get_client_uses_config_bootstrap_for_persisted_oauth_context_and_is_cached():
    """A persisted OAuth context goes through the config/OIDC bootstrap and the client is cached."""
    ctx = CLIContext(overrides={"base_url": "http://test.example.com"})
    resolved_context = SimpleNamespace(
        cluster=SimpleNamespace(base_url="http://test.example.com", certificate_authority=None),
        context_name="dev",
        workspace="test-workspace",
        user=OAuthUser(name="dev-user", token="token-123", refresh_token="refresh-123"),
    )
    config_file = SimpleNamespace(contexts=[SimpleNamespace(name="dev")])

    with (
        patch("nemo_helix_ext.config.config.get_context", return_value=resolved_context),
        patch("nemo_helix_ext.config.config.Config.load") as mock_config_load,
        patch("nemo_helix_ext.config.config.Config.runtime_access_token_source_label", return_value=None),
        patch("nemo_helix_ext.client.bootstrap.build_nemo_client", autospec=True) as mock_build,
    ):
        mock_config_load.return_value.get_config_file.return_value = config_file
        client = ctx.get_client()
        client2 = ctx.get_client()

    mock_build.assert_called_once_with(
        base_url="http://test.example.com",
        context_name="dev",
        workspace="test-workspace",
        timeout=None,
    )
    assert client is mock_build.return_value
    assert client is client2


def test_get_client_preserves_direct_mode_for_synthetic_no_auth_context():
    """Synthesized default/no-auth contexts build a direct client with no config bootstrap."""
    ctx = CLIContext(overrides={"base_url": "http://test.example.com"})
    resolved_context = SimpleNamespace(
        cluster=SimpleNamespace(base_url="http://test.example.com", certificate_authority=None),
        context_name="default",
        workspace="default",
        user=NoAuthUser(name="default-user"),
    )

    with (
        patch("nemo_helix_ext.config.config.get_context", return_value=resolved_context),
        patch("nemo_helix_ext.client.bootstrap.build_nemo_client", autospec=True) as mock_build,
    ):
        client = ctx.get_client()

    mock_build.assert_not_called()
    assert isinstance(client, NemoClient)
    assert client.base_url == "http://test.example.com"
    assert client.workspace == "default"
    assert client.default_headers == {}
    assert client._auth is None


def test_get_client_passes_explicit_access_token_override():
    """Explicit access token overrides remain caller-managed static headers on a direct client."""
    ctx = CLIContext(overrides={"base_url": "http://test.example.com", "access_token": "token-123"})
    resolved_context = SimpleNamespace(
        cluster=SimpleNamespace(base_url="http://test.example.com", certificate_authority=None),
        context_name="dev",
        workspace="test-workspace",
        user=OAuthUser(name="dev-user", token="token-123"),
    )

    with (
        patch("nemo_helix_ext.config.config.get_context", return_value=resolved_context),
        patch("nemo_helix_ext.client.bootstrap.build_nemo_client", autospec=True) as mock_build,
    ):
        client = ctx.get_client()

    mock_build.assert_not_called()
    assert isinstance(client, NemoClient)
    assert client.workspace == "test-workspace"
    assert client.default_headers == {"Authorization": "Bearer token-123"}
    assert "Authorization" not in client._http.headers
    assert client.request_headers() == {"Authorization": "Bearer token-123"}


def test_get_client_uses_bootstrap_for_workload_identity(monkeypatch):
    """A workload identity token file forces the token-exchange bootstrap even without stored auth."""
    monkeypatch.setenv(WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR, "/var/run/secrets/token")
    ctx = CLIContext(overrides={"base_url": "http://test.example.com"})
    resolved_context = SimpleNamespace(
        cluster=SimpleNamespace(base_url="http://test.example.com", certificate_authority=None),
        context_name="default",
        workspace="default",
        user=NoAuthUser(name="default-user"),
    )

    with (
        patch("nemo_helix_ext.config.config.get_context", return_value=resolved_context),
        patch("nemo_helix_ext.client.bootstrap.build_nemo_client", autospec=True) as mock_build,
    ):
        ctx.get_client()

    mock_build.assert_called_once_with(
        base_url="http://test.example.com",
        context_name=None,
        workspace="default",
        timeout=None,
    )


def test_get_async_client_uses_config_bootstrap_for_persisted_oauth_context_and_is_cached():
    """The async client follows the same bootstrap rule and is cached."""
    ctx = CLIContext(overrides={"base_url": "http://test.example.com"})
    resolved_context = SimpleNamespace(
        cluster=SimpleNamespace(base_url="http://test.example.com", certificate_authority=None),
        context_name="dev",
        workspace="test-workspace",
        user=OAuthUser(name="dev-user", token="token-123", refresh_token="refresh-123"),
    )
    config_file = SimpleNamespace(contexts=[SimpleNamespace(name="dev")])

    with (
        patch("nemo_helix_ext.config.config.get_context", return_value=resolved_context),
        patch("nemo_helix_ext.config.config.Config.load") as mock_config_load,
        patch("nemo_helix_ext.config.config.Config.runtime_access_token_source_label", return_value=None),
        patch("nemo_helix_ext.client.bootstrap.build_async_nemo_client", autospec=True) as mock_build,
    ):
        mock_config_load.return_value.get_config_file.return_value = config_file
        client = ctx.get_async_client()
        client2 = ctx.get_async_client()

    mock_build.assert_called_once_with(
        base_url="http://test.example.com",
        context_name="dev",
        workspace="test-workspace",
        timeout=None,
    )
    assert client is mock_build.return_value
    assert client is client2


def test_typed_client_shares_transport_and_auth():
    """typed_client derives a service client that shares the base client's transport."""
    ctx = CLIContext(overrides={"base_url": "http://test.example.com", "access_token": "token-123"})
    resolved_context = SimpleNamespace(
        cluster=SimpleNamespace(base_url="http://test.example.com", certificate_authority=None),
        context_name="dev",
        workspace="test-workspace",
        user=OAuthUser(name="dev-user", token="token-123"),
    )

    with patch("nemo_helix_ext.config.config.get_context", return_value=resolved_context):
        secrets = ctx.typed_client(SecretsClient)

    assert isinstance(secrets, SecretsClient)
    assert secrets._http is ctx.get_client()._http
    assert secrets.workspace == "test-workspace"
    assert secrets.default_headers == {"Authorization": "Bearer token-123"}


def test_get_http_client_returns_shared_cli_transport():
    """Raw CLI HTTP calls borrow the same transport as typed clients."""
    http_client = MagicMock(spec=httpx.Client)
    nemo_client = SimpleNamespace(_client=http_client)
    ctx = CLIContext(_client=cast(NemoClient, nemo_client))

    assert ctx.get_http_client() is http_client


def test_get_http_headers_resolves_from_shared_cli_client():
    """Raw CLI HTTP calls can opt into the shared client's per-request headers."""
    nemo_client = MagicMock(spec=NemoClient)
    nemo_client.request_headers.return_value = {"Authorization": "Bearer token-123", "X-Request-ID": "req-1"}
    ctx = CLIContext(_client=nemo_client)

    assert ctx.get_http_headers({"X-Request-ID": "req-1"}) == {
        "Authorization": "Bearer token-123",
        "X-Request-ID": "req-1",
    }
    nemo_client.request_headers.assert_called_once_with({"X-Request-ID": "req-1"}, url=None)
