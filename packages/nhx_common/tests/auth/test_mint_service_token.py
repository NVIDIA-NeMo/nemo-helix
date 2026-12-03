# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
from collections.abc import Iterable
from importlib.metadata import EntryPoint
from pathlib import Path

import jwt
import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from nemo_helix_plugin import discovery as plugin_discovery
from nhx.common.auth.mint_service_token import main, parse_ttl
from nhx.common.auth.workload_tokens import resolve_workload_access_token, validate_workload_access_token
from nhx.common.config import AuthConfig, Configuration, HelixConfig

BASE_URL = "https://helix.example.test"


@pytest.fixture(autouse=True)
def _clear_configuration_overrides():
    Configuration.clear_override(AuthConfig)
    Configuration.clear_override(HelixConfig)
    yield
    Configuration.clear_override(AuthConfig)
    Configuration.clear_override(HelixConfig)


def _write_config(tmp_path: Path, *, workload: bool = True, auth_enabled: bool = True) -> Path:
    key_path = tmp_path / "token-signing.pem"
    key_path.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    oidc: dict = {"enabled": True, "issuer": "https://login.example.test", "audience": "helix-api"}
    if workload:
        oidc["workload"] = {"client_id": "nemo-workload", "audience": "nemo-helix", "token_ttl_seconds": 300}
    config = tmp_path / "config.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "platform": {"base_url": BASE_URL},
                "auth": {
                    "enabled": auth_enabled,
                    "token_signing": {"key_id": "test-signing", "private_key_file": str(key_path)},
                    "oidc": oidc,
                },
            }
        )
    )
    return config


async def _validate(config: Path, token: str):
    auth = Configuration.get_service_config_from_file(str(config), AuthConfig)
    Configuration.set_override(Configuration.get_service_config_from_file(str(config), HelixConfig))
    return auth, await validate_workload_access_token(auth, token), await resolve_workload_access_token(auth, token)


def test_minted_token_validates_as_direct_service_principal_with_requested_ttl(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    config = _write_config(tmp_path)
    caplog.set_level(logging.DEBUG)

    assert main(["--config", str(config), "--service-name", "openshell-credential-driver", "--ttl", "30d"]) == 0

    out, err = capsys.readouterr()
    token = out.strip()
    assert out == f"{token}\n"
    _, claims, resolved = asyncio.run(_validate(config, token))
    assert claims is not None
    assert claims.subject == "service:openshell-credential-driver"
    assert claims.actor is None
    assert "act" not in claims.raw_claims
    assert claims.raw_claims["iss"] == f"{BASE_URL}/apis/auth"
    assert claims.raw_claims["exp"] - claims.raw_claims["iat"] == 30 * 86400
    assert resolved is not None
    assert resolved.token_kind == "workload_access_token"
    assert resolved.principal.id == "service:openshell-credential-driver"
    assert resolved.principal.on_behalf_of is None
    assert token not in err
    assert token not in caplog.text
    header = jwt.get_unverified_header(token)
    assert header["kid"] == "test-signing"


def test_config_defaults_to_environment_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _write_config(tmp_path)
    monkeypatch.setenv("NHX_CONFIG_FILE_PATH", str(config))

    assert main(["--service-name", "driver", "--ttl", "3600"]) == 0

    claims = jwt.decode(capsys.readouterr().out.strip(), options={"verify_signature": False})
    assert claims["sub"] == "service:driver"
    assert claims["exp"] - claims["iat"] == 3600


@pytest.mark.parametrize(("workload", "auth_enabled"), [(False, True), (True, False)])
def test_refuses_without_workload_auth(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], workload: bool, auth_enabled: bool
) -> None:
    config = _write_config(tmp_path, workload=workload, auth_enabled=auth_enabled)

    assert main(["--config", str(config), "--service-name", "driver", "--ttl", "1h"]) == 2

    out, err = capsys.readouterr()
    assert out == ""
    assert "auth.oidc.workload" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["--service-name", "driver"],
        ["--service-name", "driver", "--ttl", "0"],
        ["--service-name", "driver", "--ttl", "1w"],
        ["--service-name", "driver", "--ttl", "31d"],
        ["--service-name", "driver", "--ttl", "721h"],
        ["--service-name", "driver", "--ttl", "2592001"],
        ["--service-name", "service:driver", "--ttl", "1h"],
        ["--ttl", "1h"],
    ],
)
def test_rejects_missing_or_malformed_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    config = _write_config(tmp_path)

    with pytest.raises(SystemExit) as exit_info:
        main(["--config", str(config), *argv])

    assert exit_info.value.code == 2
    assert capsys.readouterr().out == ""


def test_rejects_missing_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--config", str(tmp_path / "missing.yaml"), "--service-name", "driver", "--ttl", "1h"])
    assert capsys.readouterr().out == ""


def test_unreadable_signing_key_fails_without_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _write_config(tmp_path)
    (tmp_path / "token-signing.pem").write_text("not a key")

    assert main(["--config", str(config), "--service-name", "driver", "--ttl", "1h"]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert "cannot sign the token" in err


@pytest.mark.parametrize(
    ("value", "seconds"), [("45", 45), ("45s", 45), ("2m", 120), ("3h", 10800), ("720h", 2592000), ("30d", 2592000)]
)
def test_parse_ttl(value: str, seconds: int) -> None:
    assert parse_ttl(value) == seconds


# Built-in names, a registered core service, a controller identity and a plugin service.
@pytest.mark.parametrize("service_name", ["jobs", "auth", "model-metadata", "platform-seed", "deployments"])
def test_refuses_helix_service_identities(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], service_name: str
) -> None:
    config = _write_config(tmp_path)

    with pytest.raises(SystemExit) as exit_info:
        main(["--config", str(config), "--service-name", service_name, "--ttl", "1h"])

    assert exit_info.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert f"service:{service_name} is a NeMo Helix service identity" in err


def test_refuses_installed_inference_middleware_identity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real_entry_points = plugin_discovery.entry_points

    def _entry_points(*, group: str) -> Iterable[EntryPoint]:
        if group != "nemo.inference_middleware":
            return real_entry_points(group=group)
        return [EntryPoint(name="test-middleware", value="pkg.mod:Middleware", group=group)]

    monkeypatch.setattr(plugin_discovery, "entry_points", _entry_points)
    plugin_discovery.discover_entry_points.cache_clear()
    config = _write_config(tmp_path)
    try:
        with pytest.raises(SystemExit):
            main(["--config", str(config), "--service-name", "test-middleware", "--ttl", "1h"])
    finally:
        plugin_discovery.discover_entry_points.cache_clear()
    assert capsys.readouterr().out == ""


def test_refuses_to_mint_when_the_service_registry_cannot_load(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import nhx.platform_runner.registry as registry

    def broken() -> dict[str, object]:
        raise ImportError("plugin import failed")

    monkeypatch.setattr(registry, "get_available_services", broken)
    config = _write_config(tmp_path)

    with pytest.raises(SystemExit) as exit_info:
        main(["--config", str(config), "--service-name", "openshell-credential-driver", "--ttl", "1h"])

    assert exit_info.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "cannot load the NeMo Helix service registry" in err
