# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the StudioService."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nhx.studio.config import StudioConfig
from nhx.studio.env_mappings import ENV_MAPPINGS
from nhx.studio.plugins import PluginManifestResponse
from nhx.studio.service import StudioService


class FakeTelemetryResponse:
    """Minimal upstream response used by telemetry proxy tests."""

    def __init__(self, status_code: int = 200, content: bytes = b"{}", headers: dict[str, str] | None = None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {"content-type": "application/json"}


class FakeTelemetryClient:
    """Minimal async HTTP client used by telemetry proxy tests."""

    def __init__(self, response: FakeTelemetryResponse | None = None):
        self.response = response or FakeTelemetryResponse()
        self.calls: list[dict] = []

    async def request(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


class TestStudioService:
    """Tests for the StudioService class."""

    def test_service_name(self):
        """Test that the service has the correct name."""
        service = StudioService()
        assert service.name == "studio"

    def test_service_title(self):
        """Test that the service has the correct title."""
        service = StudioService()
        assert service.title == "NeMo Studio UI"

    def test_service_description(self):
        """Test that the service has the correct description."""
        service = StudioService()
        assert service.description == "Serves the NeMo Studio web application and local assistant bridge"

    def test_get_routers_returns_assistant_router(self):
        """Test that the service exposes the local assistant API router."""
        service = StudioService()
        routers = service.get_routers()
        assert len(routers) == 1
        assert routers[0].tag == "NeMo Assistant"

    def test_module_name(self):
        """Test that the service has the correct module name."""
        service = StudioService()
        assert service.module_name == "nhx.studio"


class TestTelemetryProxy:
    """Tests for the Studio OTLP/HTTP telemetry proxy."""

    def _client(
        self,
        config: StudioConfig,
        monkeypatch: pytest.MonkeyPatch,
        fake_client: FakeTelemetryClient | None = None,
    ) -> tuple[TestClient, FakeTelemetryClient]:
        app = FastAPI()
        telemetry_client = fake_client or FakeTelemetryClient()
        monkeypatch.setattr("nhx.studio.service.shared_async_http_client", lambda: telemetry_client)
        StudioService().with_config(config).configure_app(app)
        return TestClient(app), telemetry_client

    def test_post_strips_studio_telemetry_prefix_and_proxies_request(self, monkeypatch: pytest.MonkeyPatch):
        """Test that /studio/telemetry/* proxies to the collector without the route prefix."""
        origin = "http://studio.test"
        client, telemetry_client = self._client(
            StudioConfig(
                telemetry_enabled=True,
                otel={"collector_url": "http://collector:4318", "allowed_origins": [origin]},
            ),
            monkeypatch,
        )

        response = client.post(
            "/studio/telemetry/v1/traces?timeout=1",
            content=b"payload",
            headers={"origin": origin, "content-type": "application/x-protobuf"},
        )

        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == origin
        assert len(telemetry_client.calls) == 1
        call = telemetry_client.calls[0]
        assert call["method"] == "POST"
        assert call["url"] == "http://collector:4318/v1/traces?timeout=1"
        assert call["content"] == b"payload"
        assert "origin" not in call["headers"]
        assert call["headers"]["content-type"] == "application/x-protobuf"
        assert call["headers"]["X-Real-IP"] == "testclient"
        assert call["headers"]["X-Forwarded-For"] == "testclient"

    def test_post_only_forwards_whitelisted_telemetry_headers(self, monkeypatch: pytest.MonkeyPatch):
        """Test that browser credentials and metadata are not forwarded to the collector."""
        origin = "http://studio.test"
        client, telemetry_client = self._client(
            StudioConfig(
                telemetry_enabled=True,
                otel={"collector_url": "http://collector:4318", "allowed_origins": [origin]},
            ),
            monkeypatch,
        )

        response = client.post(
            "/studio/telemetry/v1/logs",
            content=b"payload",
            headers={
                "origin": origin,
                "accept": "application/json",
                "authorization": "Bearer app-token",
                "content-encoding": "gzip",
                "content-type": "application/json",
                "cookie": "session=abc",
                "referer": "http://studio.test/workspaces",
                "traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01",
                "x-auth-token": "token",
                "x-csrf-token": "csrf",
                "x-session-id": "session",
            },
        )

        assert response.status_code == 200
        assert telemetry_client.calls[0]["headers"] == {
            "accept": "application/json",
            "content-encoding": "gzip",
            "content-type": "application/json",
            "X-Real-IP": "testclient",
            "X-Forwarded-For": "testclient",
        }

    def test_post_strips_root_telemetry_prefix_and_proxies_request(self, monkeypatch: pytest.MonkeyPatch):
        """Test that /telemetry/* keeps parity with the old nginx route."""
        origin = "http://studio.test"
        client, telemetry_client = self._client(
            StudioConfig(
                telemetry_enabled=True,
                otel={"collector_url": "http://collector:4318", "allowed_origins": [origin]},
            ),
            monkeypatch,
        )

        response = client.post("/telemetry/v1/logs", headers={"origin": origin})

        assert response.status_code == 200
        assert telemetry_client.calls[0]["url"] == "http://collector:4318/v1/logs"

    def test_options_returns_preflight_response_without_proxying(self, monkeypatch: pytest.MonkeyPatch):
        """Test that CORS preflight requests are handled locally."""
        origin = "http://studio.test"
        client, telemetry_client = self._client(
            StudioConfig(
                telemetry_enabled=True,
                otel={"collector_url": "http://collector:4318", "allowed_origins": [origin]},
            ),
            monkeypatch,
        )

        response = client.options("/studio/telemetry/v1/traces", headers={"origin": origin})

        assert response.status_code == 204
        assert response.headers["access-control-allow-headers"] == (
            "Accept,Accept-Language,Content-Encoding,Content-Language,Content-Type"
        )
        assert response.headers["access-control-allow-methods"] == "POST, OPTIONS"
        assert response.headers["access-control-max-age"] == "1728000"
        assert telemetry_client.calls == []

    def test_disabled_telemetry_returns_404(self, monkeypatch: pytest.MonkeyPatch):
        """Test that disabled telemetry preserves the old nginx 404 behavior."""
        client, telemetry_client = self._client(
            StudioConfig(telemetry_enabled=False, otel={"collector_url": "http://collector:4318"}),
            monkeypatch,
        )

        response = client.post("/studio/telemetry/v1/traces", headers={"origin": "http://testserver"})

        assert response.status_code == 404
        assert telemetry_client.calls == []

    def test_disallowed_origin_returns_403(self, monkeypatch: pytest.MonkeyPatch):
        """Test that disallowed origins preserve the old nginx 403 behavior."""
        client, telemetry_client = self._client(
            StudioConfig(
                telemetry_enabled=True,
                otel={"collector_url": "http://collector:4318", "allowed_origins": ["http://studio.test"]},
            ),
            monkeypatch,
        )

        response = client.post("/studio/telemetry/v1/traces", headers={"origin": "http://not-allowed.test"})

        assert response.status_code == 403
        assert telemetry_client.calls == []

    def test_same_origin_request_is_allowed(self, monkeypatch: pytest.MonkeyPatch):
        """Test that same-origin Studio deployments work without hard-coded host config."""
        client, telemetry_client = self._client(
            StudioConfig(
                telemetry_enabled=True,
                otel={"collector_url": "http://collector:4318", "allowed_origins": []},
            ),
            monkeypatch,
        )

        response = client.post("/studio/telemetry/v1/traces", headers={"origin": "http://testserver"})

        assert response.status_code == 200
        assert telemetry_client.calls[0]["url"] == "http://collector:4318/v1/traces"


class TestStaticFilesPath:
    """Tests for static_files_path configuration."""

    def test_default_static_files_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Test that the default path is the packaged static dir."""
        import nhx.studio

        expected = Path(nhx.studio.__file__).parent / "static"
        service = StudioService()
        monkeypatch.setattr(service, "_source_static_files_path", lambda: None)
        monkeypatch.setattr(service, "_container_static_files_path", lambda: tmp_path / "absent")
        path = service._get_static_files_path()
        assert path == expected

    def test_configured_static_files_path_is_used(self, tmp_path: Path):
        """Test that a configured static_files_path is used."""
        # Create a temporary directory with a dummy file
        static_dir = tmp_path / "custom-static"
        static_dir.mkdir()
        (static_dir / "index.html").write_text("<html></html>")

        # Create service with custom config
        config = StudioConfig(static_files_path=static_dir)
        service = StudioService().with_config(config)

        path = service._get_static_files_path()
        assert path == static_dir

    def test_static_files_path_config_default(self):
        """Test that StudioConfig has no configured static_files_path by default."""
        config = StudioConfig()
        assert config.static_files_path is None

    def test_static_files_path_can_be_set_by_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Test that env config can point Studio at source-built assets."""
        static_dir = tmp_path / "static"
        static_dir.mkdir()
        monkeypatch.setenv("NHX_STUDIO_STATIC_FILES_PATH", str(static_dir))

        config = StudioConfig()

        assert config.static_files_path == static_dir

    def test_packaged_static_path_takes_precedence_over_source_dist(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that packaged assets are preferred when they are available."""
        packaged_static = tmp_path / "package-static"
        packaged_static.mkdir()
        (packaged_static / "index.html").write_text("<html></html>")
        source_dist = tmp_path / "repo" / "web" / "packages" / "studio" / "dist"

        service = StudioService()
        monkeypatch.setattr(service, "_packaged_static_files_path", lambda: packaged_static)
        monkeypatch.setattr(service, "_source_static_files_path", lambda: source_dist)

        path = service._get_static_files_path()
        assert path == packaged_static

    def test_source_dist_used_when_packaged_static_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Test that source-built assets are used when package assets are absent."""
        source_root = tmp_path / "repo"
        studio_dir = source_root / "web" / "packages" / "studio"
        studio_dir.mkdir(parents=True)
        (studio_dir / "package.json").write_text('{"name":"nemo-studio-ui"}')

        packaged_static = tmp_path / "package-static"

        service = StudioService()
        monkeypatch.chdir(source_root)
        monkeypatch.setattr(service, "_packaged_static_files_path", lambda: packaged_static)
        monkeypatch.setattr(service, "_container_static_files_path", lambda: tmp_path / "absent")

        path = service._get_static_files_path()
        assert path == studio_dir / "dist"

    def test_container_bundle_used_when_packaged_static_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Test that the container image bundle is used when nothing is configured or packaged."""
        container_static = tmp_path / "static" / "studio"
        container_static.mkdir(parents=True)
        (container_static / "index.html").write_text("<html></html>")

        service = StudioService()
        monkeypatch.setattr(service, "_packaged_static_files_path", lambda: tmp_path / "package-static")
        monkeypatch.setattr(service, "_container_static_files_path", lambda: container_static)

        assert service._get_static_files_path() == container_static

    def test_configured_path_wins_over_container_bundle(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Test that an operator's configured path is never shadowed by the container bundle."""
        container_static = tmp_path / "static" / "studio"
        container_static.mkdir(parents=True)
        (container_static / "index.html").write_text("<html></html>")
        configured = tmp_path / "operator-static"
        configured.mkdir()
        (configured / "index.html").write_text("<html></html>")

        service = StudioService().with_config(StudioConfig(static_files_path=configured))
        monkeypatch.setattr(service, "_container_static_files_path", lambda: container_static)

        assert service._get_static_files_path() == configured

    def test_default_container_static_files_path(self):
        """Test that the container fallback matches where the images place the bundle."""
        assert StudioService()._container_static_files_path() == Path("/static/studio")

    def test_env_static_files_path_shadows_the_config_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """ServiceConfig is environment-first, so images must not bake NHX_STUDIO_STATIC_FILES_PATH."""
        from nhx.common.config import Configuration

        monkeypatch.setenv("NHX_STUDIO_STATIC_FILES_PATH", str(tmp_path / "from-env"))

        config = Configuration.global_settings_to_service_config(
            {"studio": {"static_files_path": str(tmp_path / "from-yaml")}}, StudioConfig
        )

        assert config.static_files_path == tmp_path / "from-env"

    def test_missing_static_files_route_explains_recovery(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Test that missing Studio assets return recovery instructions instead of a bare 404."""
        missing_static = tmp_path / "missing-static"
        service = StudioService()
        monkeypatch.setattr(service, "_get_static_files_path", lambda: missing_static)
        monkeypatch.setattr(service, "_source_static_files_path", lambda: tmp_path / "web-dist")
        app = FastAPI()

        service.configure_app(app)

        client = TestClient(app)
        response = client.get("/studio/")

        assert response.status_code == 503
        assert "make bootstrap-studio" in response.text
        assert "source ~/.nvm/nvm.sh" in response.text
        assert "nvm install 22" in response.text
        assert "pnpm env use --global 22.18.0" in response.text
        assert "Node.js and pnpm engines" in response.text
        assert "web/package.json" in response.text
        assert "nemo services restart" in response.text
        assert str(missing_static) in response.text

    def test_missing_static_files_route_handles_main_studio_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Test that the main Studio path returns build tips when assets are missing."""
        missing_static = tmp_path / "missing-static"
        service = StudioService()
        monkeypatch.setattr(service, "_get_static_files_path", lambda: missing_static)
        monkeypatch.setattr(service, "_source_static_files_path", lambda: tmp_path / "web-dist")
        app = FastAPI()

        service.configure_app(app)

        client = TestClient(app)
        response = client.get("/studio")

        assert response.status_code == 503
        assert "Requested path: <code>/studio</code>" in response.text
        assert "Build tips" in response.text
        assert "make bootstrap-studio" in response.text
        assert "nemo services restart" in response.text

    def test_missing_static_files_route_omits_build_tips_outside_a_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that packaged installs get a docs pointer instead of repo build steps."""
        missing_static = tmp_path / "missing-static"
        service = StudioService()
        monkeypatch.setattr(service, "_get_static_files_path", lambda: missing_static)
        monkeypatch.setattr(service, "_source_static_files_path", lambda: None)
        app = FastAPI()

        service.configure_app(app)

        client = TestClient(app)
        response = client.get("/studio/")

        assert response.status_code == 503
        assert "https://docs.nvidia.com/nemo-helix" in response.text
        assert "make bootstrap-studio" not in response.text
        assert "nvm" not in response.text
        assert "NHX_STUDIO_STATIC_FILES_PATH" not in response.text
        assert str(missing_static) in response.text

    def test_static_dir_without_index_route_explains_recovery(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Test that an incomplete Studio build also returns recovery instructions."""
        incomplete_static = tmp_path / "static"
        incomplete_static.mkdir()
        service = StudioService()
        monkeypatch.setattr(service, "_get_static_files_path", lambda: incomplete_static)
        monkeypatch.setattr(service, "_source_static_files_path", lambda: tmp_path / "web-dist")
        app = FastAPI()

        service.configure_app(app)

        client = TestClient(app)
        response = client.get("/studio/")

        assert response.status_code == 503
        assert "make bootstrap-studio" in response.text
        assert "pnpm env use --global 22.18.0" in response.text
        assert str(incomplete_static) in response.text

    def test_missing_static_files_route_handles_nested_studio_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that nested Studio paths also return the recovery page when assets are missing."""
        missing_static = tmp_path / "missing-static"
        service = StudioService()
        monkeypatch.setattr(service, "_get_static_files_path", lambda: missing_static)
        app = FastAPI()

        service.configure_app(app)

        client = TestClient(app)
        response = client.get("/studio/agents")

        assert response.status_code == 503
        assert "/studio/agents" in response.text

    def test_version_endpoint_is_served_outside_the_api_schema(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """/studio/version.json is answered by the static mount, so it never enters the OpenAPI spec."""
        static_dir = tmp_path / "static"
        static_dir.mkdir()
        (static_dir / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
        service = StudioService()
        monkeypatch.setattr(service, "_get_static_files_path", lambda: static_dir)
        app = FastAPI()

        service.configure_app(app)

        response = TestClient(app).get("/studio/version.json")
        assert response.status_code == 200
        assert response.json()["build"]
        assert "/studio/version.json" not in app.openapi()["paths"]


class TestStudioConfigRuntimeConfig:
    """Tests for StudioConfig.runtime_config property."""

    @pytest.mark.parametrize("enabled", [False, True, "preview"])
    def test_evals_flags_reach_runtime_config(self, monkeypatch: pytest.MonkeyPatch, enabled: bool | str):
        from nhx.common import config as common_config

        monkeypatch.setattr(
            common_config.Configuration,
            "get_global_settings_from_env",
            lambda: {"studio": {"feature_flags": {"evals_enabled": enabled, "evals_benchmarks_enabled": enabled}}},
        )
        settings = StudioConfig().runtime_config
        expected = str(enabled)
        assert settings["VITE_FF_EVALS_ENABLED"] == expected
        assert settings["VITE_FF_EVALS_BENCHMARKS_ENABLED"] == expected
        assert not any("FF_EVALUATOR_" in key for key in settings)

    def test_default_model_env_reaches_the_runtime_config(self, monkeypatch: pytest.MonkeyPatch):
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: {})
        monkeypatch.setenv("NEMO_DEFAULT_MODEL", "default/my-model")

        assert StudioConfig().runtime_config["VITE_DEFAULT_MODEL"] == "default/my-model"

    def test_default_model_setting_is_empty_without_one(self, monkeypatch: pytest.MonkeyPatch):
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: {})
        monkeypatch.delenv("NEMO_DEFAULT_MODEL", raising=False)

        assert StudioConfig().runtime_config["VITE_DEFAULT_MODEL"] == ""

    def test_code_revision_reaches_the_version_setting(self, monkeypatch: pytest.MonkeyPatch):
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: {})
        monkeypatch.setenv("NHX_CODE_REVISION", " 0123abcd \n")

        assert StudioConfig().runtime_config["VITE_VERSION_SHA"] == "0123abcd"

    def test_version_setting_is_empty_without_a_code_revision(self, monkeypatch: pytest.MonkeyPatch):
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: {})
        monkeypatch.delenv("NHX_CODE_REVISION", raising=False)

        assert StudioConfig().runtime_config["VITE_VERSION_SHA"] == ""

    def test_version_setting_ignores_a_same_named_global_setting(self, monkeypatch: pytest.MonkeyPatch):
        """An env_var mapping reads only the process environment, never global settings."""
        from nhx.common import config as common_config

        monkeypatch.setattr(
            common_config.Configuration, "get_global_settings_from_env", lambda: {"NHX_CODE_REVISION": "from-config"}
        )
        monkeypatch.delenv("NHX_CODE_REVISION", raising=False)

        assert StudioConfig().runtime_config["VITE_VERSION_SHA"] == ""

    @pytest.mark.parametrize(
        ("config_path", "field_path", "env_var"),
        [
            ("", "", ""),
            ("studio.default_model", "", "NEMO_DEFAULT_MODEL"),
            ("studio.default_model", "default_model", ""),
            ("", "default_model", "NEMO_DEFAULT_MODEL"),
        ],
        ids=["missing", "config-and-env", "config-and-field", "field-and-env"],
    )
    def test_env_mapping_needs_exactly_one_source(self, config_path: str, field_path: str, env_var: str):
        from nhx.studio.env_mappings import EnvMapping

        with pytest.raises(ValueError, match="exactly one of config_path, field_path, or env_var"):
            EnvMapping(key="VITE_EXAMPLE", config_path=config_path, field_path=field_path, env_var=env_var)

    def test_runtime_config_returns_dict(self):
        """Test that runtime_config returns a dict."""
        config = StudioConfig()
        settings = config.runtime_config
        assert isinstance(settings, dict)

    def test_runtime_config_uses_defaults_when_no_global_settings(self, monkeypatch: pytest.MonkeyPatch):
        """Test that defaults from ENV_MAPPINGS are used when config paths can't be resolved."""
        # Mock get_global_settings_from_env to return empty dict
        from nhx.common import config as common_config
        from nhx.studio.env_mappings import ENV_MAPPINGS

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: {})

        # Create a fresh config after mocking
        config = StudioConfig()
        settings = config.runtime_config

        # Check that mappings with defaults have their default values
        for mapping in ENV_MAPPINGS:
            if mapping.default:
                assert mapping.key in settings
                assert settings[mapping.key] == mapping.default

    def test_runtime_config_resolves_config_paths(self, monkeypatch: pytest.MonkeyPatch):
        """Test that config paths are correctly resolved from global settings."""
        # Mock get_global_settings_from_env to return known values
        mock_settings = {
            "studio": {
                "platform_base_url": "http://test.example.com",
                "telemetry_enabled": "true",
            },
        }
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: mock_settings)

        # Create a fresh config after mocking
        config = StudioConfig()
        settings = config.runtime_config

        # Verify the studio.platform_base_url was resolved
        assert "VITE_PLATFORM_BASE_URL" in settings
        assert settings["VITE_PLATFORM_BASE_URL"] == "http://test.example.com"

        # Verify the studio.telemetry_enabled was resolved
        assert "VITE_TELEMETRY_ENABLED" in settings
        assert settings["VITE_TELEMETRY_ENABLED"] == "true"

    def test_browser_runtime_config_leaves_out_service_only_settings(self, monkeypatch: pytest.MonkeyPatch):
        """URLs only the CSP uses stay out of the page; settings the UI reads stay in."""
        mock_settings = {
            "studio": {
                "platform_base_url": "http://test.example.com",
                "data_store_url": "https://ds.example.com/path?x=1",
                "nim_proxy_url": "https://nim.example.com/v1",
                "nim_proxy_internal_url": "http://nim-proxy.internal:8000",
                "otel": {"collector_url": "http://otel-collector.internal:4318"},
            },
        }
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: mock_settings)

        config = StudioConfig()
        page_settings = config.browser_runtime_config

        assert page_settings["VITE_PLATFORM_BASE_URL"] == "http://test.example.com"
        for key in (
            "VITE_DATA_STORE_MICROSERVICE_URL",
            "VITE_NIM_PROXY_MICROSERVICE_URL",
            "VITE_NIM_PROXY_MICROSERVICE_INTERNAL_URL",
            "VITE_OTEL_COLLECTOR_URL",
        ):
            assert key not in page_settings
            assert config.runtime_config[key]

    def test_browser_runtime_config_includes_unset_settings(self, monkeypatch: pytest.MonkeyPatch):
        """Every browser setting reaches the page even when unset, so the UI never falls back to build values."""
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: {})

        page_settings = StudioConfig().browser_runtime_config

        assert set(page_settings) == {mapping.key for mapping in ENV_MAPPINGS if mapping.browser}

    @pytest.mark.parametrize(("runtime", "expected"), [("kubernetes", "kubernetes"), (None, "docker")])
    def test_runtime_config_publishes_platform_runtime(
        self, monkeypatch: pytest.MonkeyPatch, runtime: str | None, expected: str
    ):
        from nhx.common import config as common_config

        mock_settings = {"platform": {"runtime": runtime}} if runtime else {}
        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: mock_settings)

        assert StudioConfig().browser_runtime_config["VITE_PLATFORM_RUNTIME"] == expected

    @pytest.mark.parametrize(
        ("source", "server_sessions", "expected"),
        [
            ("access_token", False, "access_token"),
            ("id_token", False, "id_token"),
            ("id_token", True, "access_token"),
            ("id_token", "false", "id_token"),
        ],
    )
    def test_runtime_config_publishes_oidc_bearer_token_source(
        self, monkeypatch: pytest.MonkeyPatch, source: str, server_sessions: bool | str, expected: str
    ):
        from nhx.common import config as common_config

        monkeypatch.setattr(
            common_config.Configuration,
            "get_global_settings_from_env",
            lambda: {
                "auth": {
                    "oidc": {
                        "enabled": True,
                        "issuer": "https://idp.example.com",
                        "audience": "helix",
                        "public_client": {
                            "client_id": "studio",
                            "bearer_token_source": source,
                            "server_side_sessions": server_sessions,
                        },
                        "server_sessions": {"encryption_key_env_var": "SESSION_KEY"},
                    }
                }
            },
        )

        settings = StudioConfig().runtime_config

        assert settings["VITE_AUTH_BEARER_TOKEN_SOURCE"] == expected
        assert settings["VITE_AUTH_CLIENT_ID"] == "studio"
        assert settings["VITE_AUTH_SCOPES"] == ""
        assert settings["VITE_AUTH_SCOPE_PREFIX"] == ""

    def test_runtime_config_retains_configured_public_scopes(self, monkeypatch: pytest.MonkeyPatch):
        from nhx.common.config import Configuration

        monkeypatch.setattr(
            Configuration,
            "get_global_settings_from_env",
            lambda: {
                "auth": {
                    "oidc": {
                        "enabled": True,
                        "issuer": "https://idp.example.com",
                        "audience": "helix",
                        "public_client": {
                            "client_id": "public",
                            "default_scopes": "openid platform:read",
                            "scope_prefix": "api://helix",
                        },
                    }
                }
            },
        )

        settings = StudioConfig().runtime_config

        assert settings["VITE_AUTH_SCOPES"] == "openid platform:read"
        assert settings["VITE_AUTH_SCOPE_PREFIX"] == "api://helix"

    @pytest.mark.parametrize(
        ("client_id", "expected_id", "expected_source"),
        [
            (None, "PublicClient", "id_token"),
            ("PublicClient", "PublicClient", "id_token"),
            ("ConfidentialClient", "ConfidentialClient", "access_token"),
            ("confidentialclient", None, None),
        ],
    )
    def test_runtime_config_selects_configured_oidc_client(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client_id: str | None,
        expected_id: str | None,
        expected_source: str | None,
    ):
        from nhx.common.config import Configuration

        monkeypatch.setattr(
            Configuration,
            "get_global_settings_from_env",
            lambda: {
                "auth": {
                    "oidc": {
                        "enabled": True,
                        "issuer": "https://idp.example.com",
                        "audience": "helix",
                        "public_client": {
                            "client_id": "PublicClient",
                            "bearer_token_source": "id_token",
                        },
                        "confidential_client": {
                            "client_id": "ConfidentialClient",
                            "client_secret_env_var": "OIDC_SECRET",
                            "login_redirect_uri": "https://helix.example.com/apis/auth/v2/login/callback",
                            "bearer_token_source": "id_token",
                        },
                        "server_sessions": {"encryption_key_env_var": "SESSION_KEY"},
                    }
                }
            },
        )
        config = StudioConfig(oidc_client_id=client_id)

        if expected_id is None:
            with pytest.raises(ValueError, match="studio.oidc_client_id must match"):
                config.runtime_config
            return

        assert config.runtime_config["VITE_AUTH_CLIENT_ID"] == expected_id
        assert config.runtime_config["VITE_AUTH_BEARER_TOKEN_SOURCE"] == expected_source

    def test_runtime_config_empty_global_setting_falls_back_to_config_field(self, monkeypatch: pytest.MonkeyPatch):
        """Empty global settings do not block an explicit StudioConfig field override."""
        mock_settings = {"studio": {"platform_base_url": ""}}
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: mock_settings)

        config = StudioConfig(platform_base_url="http://fallback.example.com")
        settings = config.runtime_config

        assert settings["VITE_PLATFORM_BASE_URL"] == "http://fallback.example.com"

    def test_runtime_config_empty_platform_base_url_stays_empty(self, monkeypatch: pytest.MonkeyPatch):
        """An explicit empty studio.platform_base_url is published as same-origin."""
        mock_settings = {"studio": {"platform_base_url": ""}}
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: mock_settings)

        config = StudioConfig()
        settings = config.runtime_config

        assert settings["VITE_PLATFORM_BASE_URL"] == ""

    def test_runtime_config_is_cached(self, monkeypatch: pytest.MonkeyPatch):
        """Test that runtime_config is cached and not recomputed."""
        call_count = 0

        def mock_get_settings():
            nonlocal call_count
            call_count += 1
            return {"platform": {"base_url": "http://test.example.com"}}

        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", mock_get_settings)

        config = StudioConfig()

        # Access runtime_config multiple times
        _ = config.runtime_config
        _ = config.runtime_config
        _ = config.runtime_config

        # Should only have called get_global_settings_from_env once (during first access)
        assert call_count == 1

    def test_platform_base_url_stays_empty_without_studio_override(self, monkeypatch: pytest.MonkeyPatch):
        """A blank Studio URL lets the browser use its current origin."""
        mock_settings = {
            "platform": {"base_url": "http://0.0.0.0:8080"},
            "studio": {},
        }
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: mock_settings)

        config = StudioConfig()
        settings = config.runtime_config

        assert settings["VITE_PLATFORM_BASE_URL"] == ""

    def test_platform_base_url_studio_value_takes_precedence(self, monkeypatch: pytest.MonkeyPatch):
        """An explicit Studio browser URL is still supported."""
        mock_settings = {
            "platform": {"base_url": "http://0.0.0.0:8080"},
            "studio": {"platform_base_url": "https://studio.example.com"},
        }
        from nhx.common import config as common_config

        monkeypatch.setattr(common_config.Configuration, "get_global_settings_from_env", lambda: mock_settings)

        config = StudioConfig()
        settings = config.runtime_config

        assert settings["VITE_PLATFORM_BASE_URL"] == "https://studio.example.com"

    def test_resolve_config_path_nested(self):
        """Test that _resolve_config_path handles nested paths."""
        config = StudioConfig()

        # Set a known value for global_settings
        config.__dict__["global_settings"] = {"level1": {"level2": {"level3": "deep_value"}}}

        result = config._resolve_config_path("level1.level2.level3")
        assert result == "deep_value"

    def test_resolve_config_path_returns_none_for_missing(self):
        """Test that _resolve_config_path returns None for missing paths."""
        config = StudioConfig()

        # Set empty global settings
        config.__dict__["global_settings"] = {}

        result = config._resolve_config_path("nonexistent.path")
        assert result is None


class TestConfigureAppPluginRouter:
    """Tests that configure_app wires plugin static files and /apis/plugins."""

    def test_plugins_endpoint_is_registered(self):
        manifests = [PluginManifestResponse(name="ex", bundle_url="/plugin-ui/ex/index.js")]
        with patch("nhx.studio.service.discover_plugins", return_value=manifests):
            service = StudioService()
            app = FastAPI()
            service.configure_app(app)

        client = TestClient(app)
        response = client.get("/apis/plugins")
        assert response.status_code == 200
        data = response.json()
        assert data[0]["name"] == "ex"

    def test_bundle_assets_served_for_each_plugin(self, tmp_path: Path):
        bundle = tmp_path / "index.js"
        bundle.write_text("export function mount(){}")
        (tmp_path / "index.js.map").write_text("{}")
        (tmp_path / "styles.css").write_text("body{}")
        manifests = [PluginManifestResponse(name="ex", bundle_url="/plugin-ui/ex/index.js", bundle_dir=tmp_path)]

        with patch("nhx.studio.service.discover_plugins", return_value=manifests):
            service = StudioService()
            app = FastAPI()
            service.configure_app(app)

        client = TestClient(app)
        response = client.get("/plugin-ui/ex/index.js")
        assert response.status_code == 200
        assert response.text == "export function mount(){}"
        assert response.headers["content-type"].startswith("text/javascript")
        assert client.get("/plugin-ui/ex/index.js.map").status_code == 200
        assert client.get("/plugin-ui/ex/styles.css").status_code == 200

    def test_bundle_assets_allowlist_blocks_non_bundle_files(self, tmp_path: Path):
        """Only direct .js/.js.map/.css children of the bundle dir are reachable."""
        (tmp_path / "index.js").write_text("// bundle")
        (tmp_path / "secrets.py").write_text("TOKEN = 'x'")
        (tmp_path / "config.yaml").write_text("key: value")
        subdir = tmp_path / "sub"
        subdir.mkdir()
        (subdir / "nested.js").write_text("// nested")
        manifests = [PluginManifestResponse(name="ex", bundle_url="/plugin-ui/ex/index.js", bundle_dir=tmp_path)]

        with patch("nhx.studio.service.discover_plugins", return_value=manifests):
            service = StudioService()
            app = FastAPI()
            service.configure_app(app)

        client = TestClient(app)
        assert client.get("/plugin-ui/ex/secrets.py").status_code == 404
        assert client.get("/plugin-ui/ex/config.yaml").status_code == 404
        assert client.get("/plugin-ui/ex/sub/nested.js").status_code == 404
        assert client.get("/plugin-ui/ex/missing.js").status_code == 404
        assert client.get("/plugin-ui/unknown/index.js").status_code == 404

    def test_bundle_asset_symlink_escape_blocked(self, tmp_path: Path):
        """A .js symlink inside the bundle dir must not serve a file outside it."""
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "index.js").write_text("// ok")
        secret = tmp_path / "outside.js"
        secret.write_text("SECRET")
        (bundle / "leak.js").symlink_to(secret)
        manifests = [PluginManifestResponse(name="ex", bundle_url="/plugin-ui/ex/index.js", bundle_dir=bundle)]

        with patch("nhx.studio.service.discover_plugins", return_value=manifests):
            service = StudioService()
            app = FastAPI()
            service.configure_app(app)

        client = TestClient(app)
        assert client.get("/plugin-ui/ex/index.js").status_code == 200
        assert client.get("/plugin-ui/ex/leak.js").status_code == 404

    def test_sidecar_manifest_is_served(self, tmp_path: Path):
        """plugin.manifest.json is served as JSON next to the bundle."""
        (tmp_path / "index.js").write_text("export function mount(){}")
        (tmp_path / "plugin.manifest.json").write_text('{"name": "ex"}')
        manifests = [PluginManifestResponse(name="ex", bundle_url="/plugin-ui/ex/index.js", bundle_dir=tmp_path)]

        with patch("nhx.studio.service.discover_plugins", return_value=manifests):
            app = FastAPI()
            StudioService().configure_app(app)

        client = TestClient(app)
        response = client.get("/plugin-ui/ex/plugin.manifest.json")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        assert response.text == '{"name": "ex"}'
        assert client.get("/plugin-ui/ex/index.js").status_code == 200

    def test_sidecar_allowlist_blocks_other_json(self, tmp_path: Path):
        """Only the exact sidecar name is served; other .json, traversal and nesting are 404."""
        (tmp_path / "plugin.manifest.json").write_text("{}")
        (tmp_path / "secrets.json").write_text("{}")
        (tmp_path / "package.json").write_text("{}")
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "plugin.manifest.json").write_text("{}")
        manifests = [PluginManifestResponse(name="ex", bundle_url="/plugin-ui/ex/index.js", bundle_dir=tmp_path)]

        with patch("nhx.studio.service.discover_plugins", return_value=manifests):
            app = FastAPI()
            StudioService().configure_app(app)

        client = TestClient(app)
        assert client.get("/plugin-ui/ex/plugin.manifest.json").status_code == 200
        assert client.get("/plugin-ui/ex/secrets.json").status_code == 404
        assert client.get("/plugin-ui/ex/package.json").status_code == 404
        assert client.get("/plugin-ui/ex/..%2Fplugin.manifest.json").status_code == 404
        assert client.get("/plugin-ui/ex/%2e%2e/ex/plugin.manifest.json").status_code == 404
        assert client.get("/plugin-ui/ex/sub/plugin.manifest.json").status_code == 404
        assert client.get("/plugin-ui/unknown/plugin.manifest.json").status_code == 404

    @staticmethod
    def _asset_client(bundle_dir: Path) -> TestClient:
        manifests = [PluginManifestResponse(name="ex", bundle_url="/plugin-ui/ex/index.js", bundle_dir=bundle_dir)]
        with patch("nhx.studio.service.discover_plugins", return_value=manifests):
            app = FastAPI()
            StudioService().configure_app(app)
        return TestClient(app)

    def test_plugin_assets_always_revalidate(self, tmp_path: Path):
        """Every served asset carries Cache-Control: no-cache and keeps its ETag."""
        (tmp_path / "index.js").write_text("export function mount(){}")
        (tmp_path / "index.js.map").write_text("{}")
        (tmp_path / "styles.css").write_text("body{}")
        (tmp_path / "plugin.manifest.json").write_text('{"name": "ex"}')
        client = self._asset_client(tmp_path)

        for name in ("plugin.manifest.json", "index.js", "index.js.map", "styles.css"):
            response = client.get(f"/plugin-ui/ex/{name}")
            assert response.status_code == 200, name
            assert "no-cache" in response.headers.get("cache-control", ""), name
            assert response.headers.get("etag"), name

    def test_plugin_asset_conditional_request_returns_304_with_no_cache(self, tmp_path: Path):
        """Revalidating with the returned ETag is a cheap 304 that still says no-cache."""
        (tmp_path / "plugin.manifest.json").write_text('{"name": "ex"}')
        client = self._asset_client(tmp_path)

        first = client.get("/plugin-ui/ex/plugin.manifest.json")
        assert first.status_code == 200
        etag = first.headers["etag"]
        assert "no-cache" in first.headers.get("cache-control", "")

        second = client.get("/plugin-ui/ex/plugin.manifest.json", headers={"If-None-Match": etag})
        assert second.status_code == 304
        assert "no-cache" in second.headers.get("cache-control", "")

    def test_plugin_asset_rejections_stay_404(self, tmp_path: Path):
        """Disallowed files are still 404 (the cache header only applies to served assets)."""
        (tmp_path / "index.js").write_text("// bundle")
        (tmp_path / "secrets.json").write_text("{}")
        client = self._asset_client(tmp_path)

        assert "no-cache" in client.get("/plugin-ui/ex/index.js").headers.get("cache-control", "")
        for path in ("secrets.json", "missing.js", "sub/nested.js"):
            assert client.get(f"/plugin-ui/ex/{path}").status_code == 404, path
        assert client.get("/plugin-ui/unknown/index.js").status_code == 404


class TestBuildCSPHeader:
    """_build_csp_header wires configured runtime-config endpoints into CSP directives."""

    @staticmethod
    def _directive(csp: str, name: str) -> str:
        for part in csp.split(";"):
            part = part.strip()
            if part.startswith(f"{name} "):
                return part[len(name) + 1 :]
        raise AssertionError(f"directive {name!r} not found in {csp!r}")

    def _csp_for(self, settings: dict[str, str]) -> str:
        service = StudioService()
        with patch.object(service, "_get_config", return_value=SimpleNamespace(runtime_config=settings)):
            return service._build_csp_header()

    def test_empty_runtime_config_is_same_origin(self):
        csp = self._csp_for({})
        assert self._directive(csp, "connect-src") == "'self'"
        assert self._directive(csp, "script-src") == "'self'"
        assert self._directive(csp, "frame-src") == "'none'"

    def test_issuer_reaches_connect_and_frame_src(self):
        csp = self._csp_for({"VITE_AUTH_AUTHORITY": "https://issuer.example.com/realms/nhx"})
        assert self._directive(csp, "connect-src") == "'self' https://issuer.example.com"
        assert self._directive(csp, "frame-src") == "'self' https://issuer.example.com"

    def test_platform_base_url_reaches_connect_and_script_src(self):
        csp = self._csp_for({"VITE_PLATFORM_BASE_URL": "https://api.example.com"})
        assert self._directive(csp, "connect-src") == "'self' https://api.example.com"
        assert self._directive(csp, "script-src") == "'self' https://api.example.com"

    def test_microservice_urls_reach_connect_src_only(self):
        csp = self._csp_for(
            {
                "VITE_DATA_STORE_MICROSERVICE_URL": "https://ds.example.com",
                "VITE_NIM_PROXY_MICROSERVICE_URL": "https://nim.example.com",
            }
        )
        assert self._directive(csp, "connect-src") == "'self' https://ds.example.com https://nim.example.com"
        assert self._directive(csp, "script-src") == "'self'"
        assert self._directive(csp, "frame-src") == "'none'"
