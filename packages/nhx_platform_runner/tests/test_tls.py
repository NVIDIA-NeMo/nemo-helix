# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import os
import ssl
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from fastapi import FastAPI
from nhx.common.private_ca import create_ca, issue_server_certificate
from nhx.platform_runner import server
from nhx.platform_runner.config import HelixAppConfig, ResolvedRunConfiguration, apply_run_environment
from nhx.platform_runner.health import create_platform_health_router
from nhx.platform_runner.tls import ListenerTLS, check_listener_tls, listener_tls


@pytest.fixture(scope="module")
def ca():
    return create_ca("Test CA")


@pytest.fixture
def tls_files(tmp_path: Path, ca) -> ListenerTLS:
    issued = issue_server_certificate(ca, "api", dns_names=["localhost"], ip_addresses=["127.0.0.1"])
    cert_file = tmp_path / "tls.crt"
    key_file = tmp_path / "tls.key"
    cert_file.write_bytes(issued.certificate_pem)
    key_file.write_bytes(issued.key_pem)
    (tmp_path / "ca.crt").write_bytes(ca.certificate_pem)
    return ListenerTLS(cert_file=str(cert_file), key_file=str(key_file))


def _resolved(tmp_path: Path, tls: ListenerTLS | None, base_url: str | None = None) -> ResolvedRunConfiguration:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"platform:\n  base_url: {base_url}\n" if base_url else "{}\n")
    return ResolvedRunConfiguration(
        services=set(),
        controllers=set(),
        sidecars=set(),
        host="0.0.0.0",
        port=8443,
        config_path=str(config_path),
        tls=tls,
    )


class TestListenerTLS:
    def test_neither_file_means_plain_http(self):
        assert listener_tls(None, None) is None

    def test_empty_values_are_rejected_not_read_as_off(self):
        # Templated args such as --tls-cert-file "$UNSET" must not start a plain-HTTP listener.
        with pytest.raises(ValueError, match="Set both"):
            listener_tls("", "")

    @pytest.mark.parametrize(("cert", "key"), [("tls.crt", None), (None, "tls.key")])
    def test_one_file_alone_is_rejected(self, cert, key):
        with pytest.raises(ValueError, match="Set both --tls-cert-file and --tls-key-file, or neither"):
            listener_tls(cert, key)

    def test_relative_paths_become_absolute_without_following_symlinks(self, tmp_path: Path, monkeypatch):
        # Kubernetes Secret volumes point tls.crt at ..data/tls.crt and swap ..data on update.
        (tmp_path / "v1").mkdir()
        (tmp_path / "v1" / "tls.crt").write_text("x")
        (tmp_path / "tls.crt").symlink_to(tmp_path / "v1" / "tls.crt")
        monkeypatch.chdir(tmp_path)

        tls = listener_tls("tls.crt", "tls.key")

        assert tls == ListenerTLS(cert_file=str(tmp_path / "tls.crt"), key_file=str(tmp_path / "tls.key"))

    def test_app_config_rejects_tls_with_unix_socket(self, tmp_path: Path):
        with pytest.raises(ValueError, match="TLS cannot be combined with a UNIX socket listener"):
            HelixAppConfig(socket_path=str(tmp_path / "s.sock"), tls_cert_file="/c", tls_key_file="/k")

    def test_app_config_exposes_tls(self):
        assert HelixAppConfig().tls is None
        assert HelixAppConfig(tls_cert_file="/c", tls_key_file="/k").tls == ListenerTLS("/c", "/k")


class TestCheckListenerTLS:
    def test_accepts_matching_pair(self, tls_files: ListenerTLS):
        check_listener_tls(tls_files)

    def test_rejects_key_from_another_certificate(self, tls_files: ListenerTLS, ca):
        other = issue_server_certificate(ca, "api", dns_names=["localhost"])
        Path(tls_files.key_file).write_bytes(other.key_pem)

        with pytest.raises(ValueError, match="matching PEM certificate and unencrypted PEM private key") as error:
            check_listener_tls(tls_files)
        assert "PRIVATE KEY" not in str(error.value)

    def test_rejects_missing_file(self, tls_files: ListenerTLS):
        os.remove(tls_files.key_file)

        with pytest.raises(ValueError, match="TLS certificate or key file not found"):
            check_listener_tls(tls_files)

    def test_rejects_encrypted_key_without_prompting(self, tls_files: ListenerTLS):
        key = serialization.load_pem_private_key(Path(tls_files.key_file).read_bytes(), password=None)
        encrypted = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"secret"),
        )
        Path(tls_files.key_file).write_bytes(encrypted)

        with pytest.raises(ValueError, match="unencrypted PEM private key"):
            check_listener_tls(tls_files)


class TestRunEnvironment:
    def test_tls_seeds_https_base_url_and_service_scheme(self, tmp_path: Path):
        env: dict[str, str] = {}
        apply_run_environment(_resolved(tmp_path, ListenerTLS("/c", "/k")), env=env)

        assert env["NHX_BASE_URL"] == "https://127.0.0.1:8443"
        assert env["NHX_AUTH_POLICY_DECISION_POINT_BASE_URL"] == "https://127.0.0.1:8443"
        assert env["NHX_SERVICE_SCHEME"] == "https"

    def test_tls_overrides_http_scheme_from_config_file(self, tmp_path: Path):
        # The bundled local.yaml sets base_url: http://0.0.0.0:8080.
        env: dict[str, str] = {}
        apply_run_environment(_resolved(tmp_path, ListenerTLS("/c", "/k"), "http://0.0.0.0:8080"), env=env)

        assert env["NHX_BASE_URL"] == "https://127.0.0.1:8443"

    def test_tls_keeps_preset_values(self, tmp_path: Path):
        env = {"NHX_BASE_URL": "https://api.helix.svc:8443", "NHX_SERVICE_SCHEME": "https"}
        apply_run_environment(_resolved(tmp_path, ListenerTLS("/c", "/k")), env=env)

        assert env["NHX_BASE_URL"] == "https://api.helix.svc:8443"

    def test_without_tls_stays_http(self, tmp_path: Path):
        env: dict[str, str] = {}
        apply_run_environment(_resolved(tmp_path, None), env=env)

        assert env["NHX_BASE_URL"] == "http://127.0.0.1:8443"
        assert "NHX_SERVICE_SCHEME" not in env


class TestRunServer:
    @pytest.fixture(autouse=True)
    def _no_app(self):
        with (
            patch.object(server, "preflight_embedded_auth_policy_wasm"),
            patch.object(server, "create_app", return_value=FastAPI()) as create_app,
            patch.object(server, "setup_fastapi_instrumentations"),
            patch.object(server, "docker_listener_host", return_value=None),
        ):
            yield create_app

    def test_passes_certificate_and_key_to_uvicorn(self, tls_files: ListenerTLS):
        with patch.object(server, "uvicorn_run") as uvicorn_run:
            server.run_server(services=[], host="127.0.0.1", port=9999, tls=tls_files)

        assert uvicorn_run.call_args.kwargs["ssl_certfile"] == tls_files.cert_file
        assert uvicorn_run.call_args.kwargs["ssl_keyfile"] == tls_files.key_file

    def test_passes_certificate_and_key_to_explicit_sockets(self, tls_files: ListenerTLS):
        with patch.object(server, "_run_server_on_bound_sockets") as bound:
            server.run_server(services=[], host="::", port=9999, tls=tls_files)

        assert bound.call_args.kwargs["tls"] == tls_files

    def test_invalid_pair_fails_before_building_the_app(self, tls_files: ListenerTLS, _no_app):
        os.remove(tls_files.cert_file)

        with patch.object(server, "uvicorn_run") as uvicorn_run, pytest.raises(ValueError, match="not found"):
            server.run_server(services=[], host="127.0.0.1", port=9999, tls=tls_files)
        _no_app.assert_not_called()
        uvicorn_run.assert_not_called()

    def test_rejects_unix_socket(self, tls_files: ListenerTLS):
        with pytest.raises(ValueError, match="TLS cannot be combined with a UNIX socket listener"):
            server.run_server(services=[], host="127.0.0.1", port=9999, socket_path="/tmp/s.sock", tls=tls_files)

    def test_reload_passes_certificate_and_key_to_uvicorn(self, tls_files: ListenerTLS):
        with patch.object(server, "uvicorn_run") as uvicorn_run:
            server.run_server_with_reload("app:factory", host="127.0.0.1", port=9999, tls=tls_files)

        assert uvicorn_run.call_args.kwargs["ssl_certfile"] == tls_files.cert_file


@pytest.mark.asyncio
async def test_listener_serves_https_that_verifies_against_the_ca(tls_files: ListenerTLS, tmp_path: Path):
    app = FastAPI()
    app.include_router(create_platform_health_router([]))
    config = server.UvicornConfig(
        app, log_config=None, lifespan="off", ssl_certfile=tls_files.cert_file, ssl_keyfile=tls_files.key_file
    )
    with server.tcp_listener_sockets("127.0.0.1", 0) as sockets:
        port = sockets[0].getsockname()[1]
        https_server = server.UvicornServer(config)
        serving = asyncio.create_task(https_server.serve(sockets=sockets))
        try:
            async with asyncio.timeout(5):
                while not https_server.started:
                    if serving.done():
                        await serving
                        pytest.fail("HTTPS server stopped before becoming ready")
                    await asyncio.sleep(0.01)
            trusted = ssl.create_default_context(cafile=str(tmp_path / "ca.crt"))
            async with httpx.AsyncClient(trust_env=False, timeout=2, verify=trusted) as client:
                for host in ("127.0.0.1", "localhost"):
                    response = await client.get(f"https://{host}:{port}/health/live")
                    assert response.json() == {"status": "live"}
            # No fallback: plain HTTP and clients without the CA both fail.
            async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
                with pytest.raises(httpx.ConnectError):
                    await client.get(f"https://127.0.0.1:{port}/health/live")
                with pytest.raises(httpx.HTTPError):
                    await client.get(f"http://127.0.0.1:{port}/health/live")
        finally:
            https_server.should_exit = True
            await asyncio.wait_for(serving, timeout=5)


class TestWiring:
    def test_resolved_configuration_carries_tls(self):
        from nhx.platform_runner.config import resolve_run_configuration

        resolved = resolve_run_configuration(
            HelixAppConfig(services=[], controllers=[], sidecars=["adapters"], tls_cert_file="/c", tls_key_file="/k")
        )

        assert resolved.tls == ListenerTLS("/c", "/k")
        assert resolved.scheme == "https"
        assert resolve_run_configuration(HelixAppConfig(sidecars=["adapters"])).tls is None

    def test_bound_sockets_listener_gets_certificate_and_key(self, tls_files: ListenerTLS):
        with (
            patch.object(server, "tcp_listener_sockets") as sockets,
            patch.object(server, "UvicornConfig") as config_cls,
            patch.object(server, "UvicornServer"),
            patch.object(server, "asyncio_run"),
        ):
            sockets.return_value.__enter__.return_value = []
            server._run_server_on_bound_sockets(FastAPI(), host="::", port=9999, tls=tls_files)

        assert config_cls.call_args.kwargs["ssl_certfile"] == tls_files.cert_file
        assert config_cls.call_args.kwargs["ssl_keyfile"] == tls_files.key_file

    def test_reload_with_explicit_sockets_gets_certificate_and_key(self, tls_files: ListenerTLS):
        with (
            patch.object(server, "preflight_embedded_auth_policy_wasm"),
            patch.object(server, "docker_listener_host", return_value=None),
            patch.object(server, "tcp_listener_sockets", side_effect=OSError("stop at bind")),
            patch.object(server, "UvicornConfig") as config_cls,
            pytest.raises(OSError, match="stop at bind"),
        ):
            server.run_server_with_reload("app:factory", host="::", port=9999, tls=tls_files)

        assert config_cls.call_args.kwargs["ssl_certfile"] == tls_files.cert_file

    def test_run_platform_checks_the_pair_before_controllers_start_and_serves_https(
        self, tls_files: ListenerTLS, monkeypatch: pytest.MonkeyPatch
    ):
        from nhx.platform_runner import run as runner

        started: list[str] = []
        served: dict[str, object] = {}
        banner: dict[str, object] = {}
        resolved = ResolvedRunConfiguration(
            services=set(),
            controllers={"jobs"},
            sidecars=set(),
            host="127.0.0.1",
            port=8443,
            config_path="",
            tls=tls_files,
        )
        monkeypatch.setattr(runner, "resolve_run_configuration", lambda *_a, **_k: resolved)
        monkeypatch.setattr(runner, "apply_run_environment", lambda config: None)
        monkeypatch.setattr(runner, "initialize_obs", lambda *, resource_attributes: None)
        monkeypatch.setattr(runner, "setup_global_instrumentations", lambda: None)
        monkeypatch.setattr(runner, "_load_service_instances", lambda names, available: [])
        monkeypatch.setattr(
            runner, "_load_run_functions", lambda names, registry, kind: {"jobs": print} if kind == "controller" else {}
        )
        monkeypatch.setattr(runner, "_display_banner", lambda **kwargs: banner.update(kwargs))
        monkeypatch.setattr(runner, "signal", lambda *args: None)
        monkeypatch.setattr(runner, "run_controllers_in_threads", lambda funcs, stop: started.append("jobs") or [])
        monkeypatch.setattr(runner, "run_server", lambda *args, **kwargs: served.update(kwargs))

        runner.run_platform()
        assert served["tls"] == tls_files
        assert banner["scheme"] == "https"

        os.remove(tls_files.key_file)
        started.clear()
        with pytest.raises(SystemExit):
            runner.run_platform()
        assert started == []
