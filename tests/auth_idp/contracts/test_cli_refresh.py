# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time
from pathlib import Path

import pytest
import yaml
from nemo_helix_ext.auth.helpers import (
    decode_jwt_claims,
    generate_unsigned_jwt,
    select_advertised_client,
)
from nemo_helix_ext.cli.app import app
from nemo_helix_ext.client.tls import NHX_CLIENT_SSL_CERT_FILE_ENVVAR
from nemo_helix_plugin.client.constants import WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR
from typer.testing import CliRunner

from tests.auth_idp.common import discover_runtime_nhx_config, require_capability, runtime_tls_config
from tests.auth_idp.runtime_contract import JsonObject

pytestmark = [
    pytest.mark.auth_idp,
    pytest.mark.auth_idp_runtime,
    pytest.mark.e2e,
    pytest.mark.xdist_group("idp-live"),
]

CLI_REFRESH_CONTEXT_NAME = "auth-idp-refresh"


def _write_cli_config(
    config_path: Path,
    *,
    base_url: str,
    access_token: str,
    refresh_token: str,
    issuer: str,
    client_id: str,
) -> None:
    config = {
        "current_context": CLI_REFRESH_CONTEXT_NAME,
        "clusters": [
            {
                "name": "auth-idp",
                "base_url": base_url,
            }
        ],
        "users": [
            {
                "name": "interactive-user",
                "type": "oauth",
                "token": access_token,
                "refresh_token": refresh_token,
                "oidc_refresh_profile": {"issuer": issuer, "client_id": client_id},
            }
        ],
        "contexts": [
            {
                "name": CLI_REFRESH_CONTEXT_NAME,
                "cluster": "auth-idp",
                "user": "interactive-user",
                "workspace": "default",
                "preferences": {
                    "output_format": "json",
                    "timestamp_format": "iso8601",
                    "truncate": True,
                    "color_output": False,
                },
            }
        ],
    }
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")


def _read_config_user(config_path: Path) -> JsonObject:
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert isinstance(config, dict)
    users = config["users"]
    assert isinstance(users, list)
    user = users[0]
    assert isinstance(user, dict)
    return user


def test_cli_api_command_auto_refreshes_expired_device_flow_token(
    auth_idp_case,
    auth_idp_runtime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_capability(auth_idp_case, "device_flow")
    require_capability(auth_idp_case, "gateway_authn")

    oidc = discover_runtime_nhx_config(auth_idp_runtime)
    public_client = select_advertised_client(oidc, "public")
    assert public_client.device_authorization_endpoint
    assert public_client.token_endpoint
    assert public_client.issuer
    assert "offline_access" in public_client.default_scopes.split()

    tls_config = runtime_tls_config(auth_idp_runtime)
    token_response = auth_idp_runtime.authenticate_device_flow(
        device_authorization_endpoint=public_client.device_authorization_endpoint,
        token_endpoint=public_client.token_endpoint,
        client_id=public_client.client_id,
        scope=public_client.default_scopes,
        username=auth_idp_case.provider.interactive_user_username,
        password=auth_idp_case.provider.interactive_user_password,
        tls_config=tls_config,
    )
    refresh_token = token_response.get("refresh_token")
    assert isinstance(refresh_token, str)
    assert refresh_token

    expired_access_token = generate_unsigned_jwt(
        auth_idp_case.provider.interactive_user_username,
        email=auth_idp_case.provider.interactive_user_expected_email,
        groups=auth_idp_case.provider.workload_expected_groups,
        scopes=public_client.default_scopes.split(),
        expires_in_seconds=-120,
    )
    config_path = tmp_path / "config.yaml"
    _write_cli_config(
        config_path,
        base_url=auth_idp_runtime.gateway_base_url,
        access_token=expired_access_token,
        refresh_token=refresh_token,
        issuer=public_client.issuer,
        client_id=public_client.client_id,
    )

    monkeypatch.setenv("NHX_CONFIG_FILE", str(config_path))
    monkeypatch.delenv("NHX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv(WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR, raising=False)
    monkeypatch.setattr(
        "nemo_helix_ext.auth.bootstrap.discover_nhx_config",
        lambda *_args, **_kwargs: oidc,
    )

    cli_env = {"NHX_CONFIG_FILE": str(config_path)}
    if "verify" in tls_config:
        cli_env[NHX_CLIENT_SSL_CERT_FILE_ENVVAR] = tls_config["verify"]

    result = CliRunner().invoke(
        app,
        [
            "--context",
            CLI_REFRESH_CONTEXT_NAME,
            "--no-auto-refresh",
            "--output-format",
            "json",
            "workspaces",
            "list",
        ],
        env=cli_env,
    )

    assert result.exit_code == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "Jwt is expired" not in result.output

    saved_user = _read_config_user(config_path)
    refreshed_access_token = saved_user["token"]
    assert isinstance(refreshed_access_token, str)
    assert refreshed_access_token != expired_access_token

    claims = decode_jwt_claims(refreshed_access_token)
    if claims:
        assert claims.get("exp", 0) > time.time()
    else:
        assert auth_idp_case.provider.name == "zitadel"
    assert saved_user.get("refresh_token")
    assert saved_user["oidc_refresh_profile"] == {"issuer": public_client.issuer, "client_id": public_client.client_id}
