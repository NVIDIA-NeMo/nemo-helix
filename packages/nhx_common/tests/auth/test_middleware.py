# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for authorization middleware."""

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.testclient import TestClient
from nemo_helix_plugin.client.errors import (
    InternalServerError,
    NemoResponseValidationError,
    NemoTransportError,
    NotFoundError,
)
from nhx.common.auth.access_key_lifecycle import ACCESS_KEY_LIFECYCLE_CIRCUIT_FAILURE_THRESHOLD
from nhx.common.auth.client import AuthClient, AuthorizationResult
from nhx.common.auth.dependencies import get_auth_client, get_request_authorizer
from nhx.common.auth.jwt import UnsignedJWTRejectedError
from nhx.common.auth.middleware import (
    PUBLIC_GET_PATHS,
    AuthorizationMiddleware,
    _forbidden_detail,
    is_auth_middleware_excluded_path,
)
from nhx.common.auth.models import Principal
from nhx.common.auth.target import workspace_scoped_access
from nhx.common.auth.token_claims import ActorClaims, TokenClaims
from nhx.common.auth.token_resolver import ResolvedBearerToken, ResolvedTokenKind
from nhx.common.config import AuthConfig, Configuration, HelixConfig
from nhx.common.config.base import (
    OIDCConfig,
    OIDCPublicClientConfig,
    OIDCWorkloadConfig,
    TokenSigningConfig,
)
from nhx.common.platform_client_context import current_principal_auth_headers
from starlette.responses import Response


@pytest.fixture(autouse=True)
def _cleanup_config_overrides():
    """Clean up Configuration overrides set by create_test_app to prevent leaking to other tests."""
    yield
    Configuration.clear_override(AuthConfig)


@pytest.fixture
def oidc_config():
    """Create an OIDC config for testing."""
    return OIDCConfig(
        enabled=True,
        audience="test-audience",
        issuer="https://sso.example.com",
        public_client=OIDCPublicClientConfig(client_id="test-client"),
    )


@pytest.fixture
def auth_config_enabled(oidc_config):
    """Create an AuthConfig with auth and OIDC enabled."""
    return AuthConfig(
        enabled=True,
        policy_decision_point_base_url="http://localhost:8181",
        oidc=oidc_config,
    )


@pytest.fixture
def auth_config_token_exchange(auth_config_enabled, tmp_path: Path):
    """Create an AuthConfig with workload token exchange enabled."""
    workload_private_key_file = tmp_path / "workload-private.pem"
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    workload_private_key_file.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return auth_config_enabled.model_copy(
        update={
            "token_signing": TokenSigningConfig(
                key_id="test-workload",
                private_key_file=str(workload_private_key_file),
            ),
            "oidc": auth_config_enabled.oidc.model_copy(
                update={"workload": OIDCWorkloadConfig(client_id="nemo-helix-workload")}
            ),
        }
    )


@pytest.fixture
def auth_config_disabled():
    """Create an AuthConfig with auth disabled."""
    return AuthConfig(
        enabled=False,
        policy_decision_point_base_url="http://localhost:8181",
    )


@pytest.fixture
def auth_config_oidc_disabled():
    """Create an AuthConfig with auth enabled but OIDC disabled."""
    return AuthConfig(
        enabled=True,
        policy_decision_point_base_url="http://localhost:8181",
        oidc=OIDCConfig(enabled=False),
    )


@pytest.fixture
def access_key_lifecycle_middleware(auth_config_oidc_disabled, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("NHX_AUTH_URL", raising=False)

    @asynccontextmanager
    async def make(handler, base_url: str = "https://platform.example.com"):
        config = auth_config_oidc_disabled.model_copy(
            update={"access_keys": auth_config_oidc_disabled.access_keys.model_copy(update={"enabled": True})}
        )
        Configuration.set_override(config)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            middleware = AuthorizationMiddleware(
                FastAPI(),
                service_name="test-service",
                http_client=http_client,
                access_key_lifecycle_http_client=http_client,
            )
            with patch(
                "nhx.common.platform_client_context.Configuration.get_platform_config",
                return_value=HelixConfig(base_url=base_url, services=""),
            ):
                yield middleware

    return make


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "resolve_target"),
    [
        ("POST", "/apis/jobs/v2/workspaces/default/job-groups", False),
        ("PATCH", "/apis/files/v2/workspaces/default/filesets/example", False),
        ("GET", "/apis/entities/v2/workspaces/default/entities/platform_job_group/example", False),
        ("POST", "/apis/entities/v2/workspaces/default/entities/platform_job_group", True),
        ("PUT", "/apis/entities/v2/workspaces/default/entities/platform_job_group/by-id/example", True),
        ("DELETE", "/apis/entities/v2/workspaces/default/entities/platform_job_group/example", True),
    ],
)
async def test_pdp_matches_authorization_target_only_for_entity_workspace_writes(
    auth_config_oidc_disabled: AuthConfig, method: str, path: str, resolve_target: bool
) -> None:
    Configuration.set_override(auth_config_oidc_disabled)
    middleware = AuthorizationMiddleware(FastAPI())
    auth_client = AsyncMock(spec=AuthClient)
    auth_client.principal = Principal(id="service:jobs")
    auth_client.http_client = None
    auth_client.authorize_request.return_value = AuthorizationResult(allowed=True)
    target = {"service": "entities", "entity_type": "platform_job_group"}
    request = Request({"type": "http", "method": method, "path": path})

    with patch("nhx.common.auth.middleware.match_authorization_target", return_value=target) as match:
        assert await middleware._call_pdp(auth_client, request, anonymous_denial_is_401=False) is None

    if resolve_target:
        match.assert_called_once_with(request)
    else:
        match.assert_not_called()
    auth_client.authorize_request.assert_awaited_once_with(
        method=method,
        path=path,
        http_client=auth_client.http_client,
        target=target if resolve_target else None,
    )


def create_test_app(auth_config: AuthConfig) -> FastAPI:
    """Create a test FastAPI app with auth middleware."""
    app = FastAPI()

    @app.get("/test")
    async def test_endpoint():
        return {"status": "ok"}

    @app.get("/health")
    async def health_endpoint():
        return {"status": "healthy"}

    @app.get("/apis/auth/discovery")
    async def discovery_endpoint():
        return {"auth_enabled": True}

    @app.get("/apis/files/v2/hf/{workspace}/{name}/resolve/{revision}/{path:path}")
    async def hf_download_endpoint(workspace: str, name: str, revision: str, path: str):
        return {"workspace": workspace, "name": name, "path": path}

    @app.post("/apis/files/v2/workspaces/{workspace}/filesets/{name}/otlp/v1/logs")
    async def files_otlp_logs_upload(workspace: str, name: str):
        return {"workspace": workspace, "name": name}

    @app.post("/apis/files/v2/workspaces/{workspace}/filesets/{name}/otlp/v1/logs/query")
    async def files_otlp_logs_query(workspace: str, name: str):
        return {"workspace": workspace, "name": name}

    Configuration.set_override(auth_config)
    app.add_middleware(AuthorizationMiddleware, service_name="test-service")

    return app


def create_test_app_with_platform_routes(auth_config: AuthConfig) -> FastAPI:
    """Test app including Entities and IAM routes used by internal-route tests."""
    app = create_test_app(auth_config)

    @app.get("/apis/entities/v2/workspaces")
    async def list_workspaces():
        return {"data": []}

    @app.post("/apis/entities/v2/workspaces")
    async def create_workspace():
        return {"data": {"name": "new-ws"}}

    @app.api_route("/apis/entities/v2/workspaces/{name}", methods=["GET", "PUT", "DELETE"])
    async def workspace_by_name(name: str):
        return {"name": name}

    @app.get("/apis/entities/v2/workspaces/{workspace}/entities/{entity_type}")
    async def nested_entities(workspace: str, entity_type: str):
        return {"workspace": workspace, "entity_type": entity_type}

    @app.get("/apis/auth/v2/iam/role-bindings")
    async def iam_list():
        return {"data": []}

    return app


class TestAuthMiddlewareExcludedPaths:
    """Tests for endpoints excluded from middleware auth checks."""

    def test_auth_middleware_excluded_paths(self):
        """Verify public health/auth endpoints are excluded from middleware auth checks."""
        assert is_auth_middleware_excluded_path("/status")
        assert is_auth_middleware_excluded_path("/health/live")
        assert is_auth_middleware_excluded_path("/health/ready")
        assert is_auth_middleware_excluded_path("/metrics")
        assert is_auth_middleware_excluded_path("/apis/auth/discovery")
        assert is_auth_middleware_excluded_path("/apis/auth/authenticate")
        assert is_auth_middleware_excluded_path("/apis/auth/ext-authz")
        assert is_auth_middleware_excluded_path("/apis/auth/ext-authz/apis/entities/v2/workspaces/default")
        assert is_auth_middleware_excluded_path("/apis/auth/v2/login")
        assert is_auth_middleware_excluded_path("/apis/auth/v2/login/callback")
        assert is_auth_middleware_excluded_path("/apis/auth/v2/logout")
        assert is_auth_middleware_excluded_path("/apis/auth/v2/session")
        assert is_auth_middleware_excluded_path("/apis/auth/v2/authorize/transaction-id")
        assert not is_auth_middleware_excluded_path("/apis/auth/authenticate/apis/entities/v2/workspaces/default")

    def test_root_path_in_public_get_paths(self):
        assert "/" in PUBLIC_GET_PATHS

    @pytest.mark.parametrize("method", ["get", "head"])
    def test_root_bypasses_auth_for_safe_methods(self, auth_config_enabled, method):
        app = FastAPI()

        @app.api_route("/", methods=["GET", "HEAD"])
        async def root_handler():
            return {"status": "ok"}

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")

        client = TestClient(app)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=False)
            response = getattr(client, method)("/")

        assert response.status_code == 200
        mock_authorize.assert_not_called()


class TestAPIDocumentationBypass:
    """API documentation is public while unsafe methods remain protected."""

    @pytest.mark.parametrize("path", ["/docs", "/openapi.json"])
    def test_documentation_paths_in_public_get_paths(self, path):
        assert path in PUBLIC_GET_PATHS

    @pytest.mark.parametrize("path", ["/docs", "/openapi.json"])
    @pytest.mark.parametrize("method", ["get", "head"])
    def test_documentation_bypasses_auth_for_safe_methods(self, auth_config_enabled, path, method):
        app = FastAPI(docs_url=None, openapi_url=None)

        @app.api_route(path, methods=["GET", "HEAD"])
        async def documentation_handler():
            return {"status": "ok"}

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")

        client = TestClient(app)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=False)
            response = getattr(client, method)(path)

        assert response.status_code == 200
        mock_authorize.assert_not_called()

    @pytest.mark.parametrize("path", ["/docs", "/openapi.json"])
    def test_documentation_unsafe_methods_still_require_auth(self, auth_config_enabled, path):
        app = FastAPI(docs_url=None, openapi_url=None)

        @app.post(path)
        async def documentation_handler():
            return {"status": "ok"}

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")

        client = TestClient(app, raise_server_exceptions=False)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=False)
            response = client.post(path)

        assert response.status_code == 401
        mock_authorize.assert_awaited_once()


class TestStudioPluginBypass:
    """Studio plugin manifest and bundles are public — the SPA fetches the manifest
    anonymously and loads bundles via dynamic import(), which cannot send Authorization."""

    def test_plugin_paths_are_public(self):
        assert "/apis/plugins" in PUBLIC_GET_PATHS
        assert is_auth_middleware_excluded_path("/plugin-ui/plugin.js")

    def test_plugins_manifest_get_bypasses_auth(self, auth_config_enabled):
        app = FastAPI()

        @app.get("/apis/plugins")
        async def list_plugins():
            return []

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")

        client = TestClient(app)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=False)
            response = client.get("/apis/plugins")

        assert response.status_code == 200
        mock_authorize.assert_not_called()

    def test_plugin_bundle_get_bypasses_auth(self, auth_config_enabled):
        app = FastAPI()

        @app.get("/plugin-ui/{plugin_name}/{filename}")
        async def serve_bundle(plugin_name: str, filename: str):
            return {"plugin": plugin_name, "filename": filename}

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")

        client = TestClient(app)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=False)
            response = client.get("/plugin-ui/example/index.js")

        assert response.status_code == 200
        mock_authorize.assert_not_called()

    def test_other_paths_still_require_auth(self, auth_config_enabled):
        """The plugin bypasses must not open up other routes."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=False)
            response = client.get("/test")

        assert response.status_code == 401


class TestBearerTokenAuth:
    """Tests for Bearer token authentication in middleware."""

    def test_bearer_token_oidc_not_configured(self, auth_config_oidc_disabled):
        """Test that Bearer token auth fails when OIDC is not configured."""
        app = create_test_app(auth_config_oidc_disabled)
        client = TestClient(app, raise_server_exceptions=False)

        # Mock PDP to allow auth check to pass for the test path
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=False)

            response = client.get(
                "/test",
                headers={"Authorization": "Bearer some-token"},
            )

            # Should return 401 because OIDC is not configured
            assert response.status_code == 401
            assert "Bearer token authentication not configured" in response.json()["detail"]
            mock_authorize.assert_not_called()

    def test_bearer_token_unsigned_jwt_accepted_when_allowed(self):
        """Test that unsigned JWTs are accepted when allow_unsigned_jwt is true, even without OIDC."""
        config = AuthConfig(
            enabled=True,
            allow_unsigned_jwt=True,
            policy_decision_point_base_url="http://localhost:8181",
            oidc=OIDCConfig(enabled=False),
        )
        app = create_test_app(config)
        client = TestClient(app, raise_server_exceptions=False)

        valid_claims = TokenClaims(
            subject="admin@example.com",
            email="admin@example.com",
            groups=[],
            scopes=[],
            raw_claims={},
        )

        with patch("nhx.common.auth.jwt.JWTValidator.validate_token") as mock_validate:
            mock_validate.return_value = valid_claims

            with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
                mock_authorize.return_value = MagicMock(allowed=True)

                response = client.get(
                    "/test",
                    headers={"Authorization": "Bearer unsigned-jwt-token"},
                )

                assert response.status_code == 200

    def test_bearer_token_invalid_token(self, auth_config_enabled):
        """Test that invalid Bearer tokens return 401."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.jwt.JWTValidator.validate_token") as mock_validate:
            mock_validate.return_value = None  # Invalid token

            response = client.get(
                "/test",
                headers={"Authorization": "Bearer invalid-token"},
            )

            assert response.status_code == 401
            assert "Invalid or expired token" in response.json()["detail"]

    @pytest.mark.parametrize(
        "auth_header",
        [
            "Bearer",
            "Bearer ",
            "Bearer token extra",
        ],
    )
    def test_malformed_bearer_token_returns_401(self, auth_config_enabled, auth_header):
        """Malformed Bearer headers fail auth instead of falling through as anonymous requests."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            response = client.get("/test", headers={"Authorization": auth_header})

        assert response.status_code == 401
        assert response.json()["detail"] == "Invalid bearer token"
        mock_authorize.assert_not_called()

    def test_bearer_token_expired_unsigned_jwt_returns_401(self):
        """Expired unsigned JWTs are rejected when allow_unsigned_jwt is true."""
        config = AuthConfig(
            enabled=True,
            allow_unsigned_jwt=True,
            policy_decision_point_base_url="http://localhost:8181",
            oidc=OIDCConfig(enabled=False),
        )
        app = create_test_app(config)
        client = TestClient(app, raise_server_exceptions=False)
        now = int(time.time())
        token = jwt.encode(
            {
                "sub": "admin@example.com",
                "iat": now - 7200,
                "exp": now - 3600,
            },
            key="",
            algorithm="none",
        )

        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            response = client.get(
                "/test",
                headers={"Authorization": f"Bearer {token}"},
            )

        assert response.status_code == 401
        assert "Invalid or expired token" in response.json()["detail"]
        mock_authorize.assert_not_called()

    def test_bearer_token_not_validated_when_auth_disabled(self):
        """Auth disabled allows requests even when local unsigned-JWT support is enabled."""
        config = AuthConfig(
            enabled=False,
            allow_unsigned_jwt=True,
            policy_decision_point_base_url="http://localhost:8181",
            oidc=OIDCConfig(enabled=False),
        )
        app = create_test_app(config)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.jwt.JWTValidator.validate_token") as mock_validate:
            mock_validate.return_value = None

            response = client.get(
                "/test",
                headers={"Authorization": "Bearer not-used"},
            )

            assert response.status_code == 200
            mock_validate.assert_not_called()

    def test_bearer_token_unsigned_token_rejected_message(self, auth_config_enabled):
        """Test that unsigned JWT rejection returns actionable 401 detail."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.jwt.JWTValidator.validate_token") as mock_validate:
            mock_validate.side_effect = UnsignedJWTRejectedError(
                "Unsigned JWTs are not accepted. Set auth.allow_unsigned_jwt=true for local development."
            )

            response = client.get(
                "/test",
                headers={"Authorization": "Bearer unsigned-token"},
            )

            assert response.status_code == 401
            assert "Unsigned JWTs are not accepted" in response.json()["detail"]

    def test_bearer_token_valid_token_auth_disabled(self, auth_config_disabled):
        """Test Bearer token with valid token when auth is disabled."""
        auth_config_disabled.oidc = OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=OIDCPublicClientConfig(client_id="test-client"),
        )
        app = create_test_app(auth_config_disabled)
        client = TestClient(app, raise_server_exceptions=False)

        valid_claims = TokenClaims(
            subject="user@example.com",
            email="user@example.com",
            groups=["users"],
            scopes=["openid"],
            raw_claims={},
        )

        with patch("nhx.common.auth.jwt.JWTValidator.validate_token") as mock_validate:
            mock_validate.return_value = valid_claims

            response = client.get(
                "/test",
                headers={"Authorization": "Bearer valid-token"},
            )

            # Should succeed because auth is disabled
            assert response.status_code == 200

    def test_bearer_token_valid_token_pdp_allows(self, auth_config_enabled):
        """Test Bearer token with valid token when PDP allows."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        valid_claims = TokenClaims(
            subject="user@example.com",
            email="user@example.com",
            groups=["users"],
            scopes=["openid"],
            raw_claims={},
        )

        with patch("nhx.common.auth.jwt.JWTValidator.validate_token") as mock_validate:
            mock_validate.return_value = valid_claims

            with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
                mock_authorize.return_value = MagicMock(allowed=True)

                response = client.get(
                    "/test",
                    headers={"Authorization": "Bearer valid-token"},
                )

                assert response.status_code == 200

    def test_bearer_token_valid_token_pdp_denies(self, auth_config_enabled):
        """Test Bearer token with valid token when PDP denies."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        valid_claims = TokenClaims(
            subject="user@example.com",
            email="user@example.com",
            groups=["users"],
            scopes=["openid"],
            raw_claims={},
        )

        with patch("nhx.common.auth.jwt.JWTValidator.validate_token") as mock_validate:
            mock_validate.return_value = valid_claims

            with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
                mock_authorize.return_value = MagicMock(allowed=False)

                response = client.get(
                    "/test",
                    headers={"Authorization": "Bearer valid-token"},
                )

                assert response.status_code == 403

    def test_bearer_token_scoped_access_key_accepted_without_oidc(self, auth_config_oidc_disabled):
        config = auth_config_oidc_disabled.model_copy(
            update={"access_keys": auth_config_oidc_disabled.access_keys.model_copy(update={"enabled": True})}
        )
        app = create_test_app(config)
        client = TestClient(app, raise_server_exceptions=False)

        valid_claims = TokenClaims(
            subject="alice@example.com",
            email="alice@example.com",
            groups=["team-ml"],
            scopes=[],
            raw_claims={"nhx_token_type": "access_key"},
        )
        resolved = ResolvedBearerToken(claims=valid_claims, token_kind=ResolvedTokenKind.ACCESS_KEY)

        with patch("nhx.common.auth.access_keys.is_access_key_token_candidate", return_value=True):
            with patch.object(
                AuthorizationMiddleware,
                "_authenticate_access_key_lifecycle",
                new_callable=AsyncMock,
                return_value=resolved,
            ) as mock_lifecycle:
                with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
                    mock_authorize.return_value = MagicMock(allowed=True)

                    response = client.get("/test", headers={"Authorization": "Bearer scoped-access-key"})

        assert response.status_code == 200
        mock_lifecycle.assert_called_once()
        mock_authorize.assert_called_once()

    def test_bearer_token_scoped_access_key_invalid_falls_back_to_oidc(self, auth_config_enabled):
        config = auth_config_enabled.model_copy(
            update={"access_keys": auth_config_enabled.access_keys.model_copy(update={"enabled": True})}
        )
        app = create_test_app(config)
        client = TestClient(app, raise_server_exceptions=False)

        oidc_claims = TokenClaims(
            subject="bob@example.com",
            email="bob@example.com",
            groups=[],
            scopes=[],
            raw_claims={},
        )

        # Non-access-key tokens skip validate_access_key_token entirely (is_access_key_token_candidate
        # returns False for OIDC tokens) and fall straight through to OIDC validation.
        with patch("nhx.common.auth.jwt.JWTValidator.validate_token") as mock_oidc_validate:
            mock_oidc_validate.return_value = oidc_claims
            with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
                mock_authorize.return_value = MagicMock(allowed=True)

                response = client.get("/test", headers={"Authorization": "Bearer oidc-token"})

        assert response.status_code == 200
        mock_oidc_validate.assert_called_once()

    def test_scoped_access_key_middleware_mapping_is_skipped_when_access_keys_are_disabled(
        self,
        auth_config_oidc_disabled,
    ):
        app = create_test_app(auth_config_oidc_disabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.access_keys.validate_access_key_token") as mock_validate:
            response = client.get("/test", headers={"Authorization": "Bearer scoped-access-key"})

        assert response.status_code == 401
        assert response.json()["detail"] == "Bearer token authentication not configured"
        mock_validate.assert_not_called()

    @pytest.mark.asyncio
    async def test_access_key_lifecycle_sdk_uses_auth_service_discovery(
        self,
        auth_config_oidc_disabled,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.delenv("NHX_AUTH_URL", raising=False)
        Configuration.set_override(auth_config_oidc_disabled)
        platform_config = HelixConfig(
            base_url="https://platform.example.com",
            service_discovery={"auth": "https://auth.internal:8080"},
            services="",
        )
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "principal": "alice@example.com",
                    "groups": [],
                    "scopes": [],
                    "jti": "ak_example",
                    "token_kind": "access_key",
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            middleware = AuthorizationMiddleware(
                FastAPI(),
                service_name="test-service",
                access_key_lifecycle_http_client=http_client,
            )
            with patch.object(Configuration, "get_platform_config", return_value=platform_config):
                response = await middleware._authenticate_access_key_lifecycle("scoped-access-key")

        assert isinstance(response, ResolvedBearerToken)
        assert requests[0].url == httpx.URL("https://auth.internal:8080/apis/auth/authenticate")

    @pytest.mark.asyncio
    async def test_access_key_lifecycle_callout_allows_active_token(self, access_key_lifecycle_middleware):
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "principal": "alice@example.com",
                    "email": "alice@example.com",
                    "groups": ["team-ml"],
                    "scopes": [],
                    "jti": "ak_example",
                    "token_kind": "access_key",
                },
            )

        async with access_key_lifecycle_middleware(handler) as middleware:
            response = await middleware._authenticate_access_key_lifecycle("scoped-access-key")

        assert isinstance(response, ResolvedBearerToken)
        assert response.claims.subject == "alice@example.com"
        assert requests[0].url == httpx.URL("https://platform.example.com/apis/auth/authenticate")
        assert requests[0].headers["authorization"] == "Bearer scoped-access-key"

    @pytest.mark.asyncio
    async def test_access_key_lifecycle_callout_does_not_use_pdp_transport(self, auth_config_oidc_disabled):
        config = auth_config_oidc_disabled.model_copy(
            update={"access_keys": auth_config_oidc_disabled.access_keys.model_copy(update={"enabled": True})}
        )
        Configuration.set_override(config)

        def reject_pdp_request(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"lifecycle request used PDP transport: {request.url}")

        def authenticate_access_key(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "principal": "alice@example.com",
                    "groups": [],
                    "scopes": [],
                    "jti": "ak_example",
                    "token_kind": "access_key",
                },
            )

        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(reject_pdp_request)) as pdp_client,
            httpx.AsyncClient(transport=httpx.MockTransport(authenticate_access_key)) as lifecycle_client,
        ):
            middleware = AuthorizationMiddleware(
                FastAPI(),
                service_name="test-service",
                http_client=pdp_client,
                access_key_lifecycle_http_client=lifecycle_client,
            )
            with (
                patch(
                    "nhx.common.platform_client_context.Configuration.get_platform_config",
                    return_value=HelixConfig(base_url="http://127.0.0.1:8080", services=""),
                ),
                patch(
                    "nhx.common.platform_endpoint._get_platform_config",
                    return_value=HelixConfig(base_url="http://127.0.0.1:8080", services=""),
                ),
            ):
                response = await middleware._authenticate_access_key_lifecycle("scoped-access-key")

        assert isinstance(response, ResolvedBearerToken)
        assert response.claims.subject == "alice@example.com"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("callout_status", "expected_status", "expected_detail"),
        [
            (401, 401, "Invalid or expired token"),
            (500, 503, "Access-key lifecycle validation unavailable"),
        ],
    )
    async def test_access_key_lifecycle_callout_rejects_token_or_unexpected_status(
        self,
        access_key_lifecycle_middleware,
        callout_status,
        expected_status,
        expected_detail,
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(callout_status)

        async with access_key_lifecycle_middleware(handler) as middleware:
            response = await middleware._authenticate_access_key_lifecycle("scoped-access-key")

        assert isinstance(response, Response)
        assert response.status_code == expected_status
        assert response.body == f'{{"detail":"{expected_detail}"}}'.encode()

    @pytest.mark.asyncio
    async def test_access_key_lifecycle_callout_timeout_returns_504(self, access_key_lifecycle_middleware):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        async with access_key_lifecycle_middleware(handler) as middleware:
            response = await middleware._authenticate_access_key_lifecycle("scoped-access-key")

        assert isinstance(response, Response)
        assert response.status_code == 504
        assert response.body == b'{"detail":"Access-key lifecycle validation timeout"}'

    @pytest.mark.asyncio
    async def test_access_key_lifecycle_callout_opens_circuit_after_repeated_failures(
        self,
        access_key_lifecycle_middleware,
    ):
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise httpx.ConnectError("down", request=request)

        async with access_key_lifecycle_middleware(handler) as middleware:
            response = None
            for _ in range(ACCESS_KEY_LIFECYCLE_CIRCUIT_FAILURE_THRESHOLD):
                response = await middleware._authenticate_access_key_lifecycle("scoped-access-key")

            assert isinstance(response, Response)
            assert response.status_code == 503
            assert "retry-after" in response.headers

            circuit_response = await middleware._authenticate_access_key_lifecycle("scoped-access-key")

        assert calls == ACCESS_KEY_LIFECYCLE_CIRCUIT_FAILURE_THRESHOLD
        assert circuit_response is not None
        assert circuit_response.status_code == 503
        assert "retry-after" in circuit_response.headers

    @pytest.mark.asyncio
    async def test_access_key_lifecycle_malformed_success_opens_circuit(
        self,
        access_key_lifecycle_middleware,
    ):
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                200,
                json={
                    "token_kind": "access_key",
                    "principal": "alice@example.com",
                },
            )

        async with access_key_lifecycle_middleware(handler) as middleware:
            response = None
            for _ in range(ACCESS_KEY_LIFECYCLE_CIRCUIT_FAILURE_THRESHOLD):
                response = await middleware._authenticate_access_key_lifecycle("scoped-access-key")

            assert isinstance(response, Response)
            assert response.status_code == 503
            assert "retry-after" in response.headers

            circuit_response = await middleware._authenticate_access_key_lifecycle("scoped-access-key")

        assert calls == ACCESS_KEY_LIFECYCLE_CIRCUIT_FAILURE_THRESHOLD
        assert circuit_response.status_code == 503
        assert "retry-after" in circuit_response.headers

    @pytest.mark.asyncio
    async def test_access_key_lifecycle_rejects_wrong_typed_sdk_response(
        self,
        access_key_lifecycle_middleware,
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "principal": 123,
                    "groups": [],
                    "scopes": [],
                    "jti": "ak_example",
                    "token_kind": "access_key",
                },
            )

        async with access_key_lifecycle_middleware(handler) as middleware:
            response = await middleware._authenticate_access_key_lifecycle("scoped-access-key")

        assert isinstance(response, Response)
        assert response.status_code == 503
        assert response.body == b'{"detail":"Access-key lifecycle validation unavailable"}'

    def test_bearer_token_request_uses_shared_resolver(self, auth_config_enabled):
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)
        claims = TokenClaims(
            subject="alice@example.com",
            email="alice@example.com",
            groups=["team-ml"],
            scopes=["models:read"],
            raw_claims={},
        )
        resolved = ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.OIDC_ACCESS_TOKEN)

        with patch(
            "nhx.common.auth.middleware.resolve_bearer_token",
            new=AsyncMock(return_value=resolved),
        ) as resolver:
            with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
                mock_authorize.return_value = MagicMock(allowed=True)
                response = client.get("/test", headers={"Authorization": "Bearer oidc-token"})

        assert response.status_code == 200
        resolver.assert_awaited_once()
        mock_authorize.assert_called_once()

    def test_bearer_token_rejects_malformed_service_principal_subject(self, auth_config_enabled):
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)
        claims = TokenClaims(
            subject="service:",
            email=None,
            groups=[],
            scopes=["models:read"],
            raw_claims={},
        )
        resolved = ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.OIDC_ACCESS_TOKEN)

        with (
            patch(
                "nhx.common.auth.middleware.resolve_bearer_token",
                new=AsyncMock(return_value=resolved),
            ) as resolver,
            patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize,
        ):
            response = client.get("/test", headers={"Authorization": "Bearer oidc-token"})

        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid or expired token"}
        resolver.assert_awaited_once()
        mock_authorize.assert_not_called()

    def test_access_key_bearer_uses_authenticate_callout_without_local_resolver(self, auth_config_oidc_disabled):
        app = FastAPI()

        @app.get("/whoami")
        async def whoami(auth_client: AuthClient = Depends(get_auth_client)):
            return {
                "principal": auth_client.principal.id,
                "email": auth_client.principal.email,
                "groups": auth_client.principal.groups,
            }

        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "principal": "alice@example.com",
                    "email": "alice@example.com",
                    "groups": ["team-ml"],
                    "scopes": ["models:read"],
                    "jti": "ak_example",
                    "token_kind": "access_key",
                },
            )

        config = auth_config_oidc_disabled.model_copy(
            update={"access_keys": auth_config_oidc_disabled.access_keys.model_copy(update={"enabled": True})}
        )
        Configuration.set_override(config)
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app.add_middleware(
            AuthorizationMiddleware,
            service_name="test-service",
            http_client=http_client,
            access_key_lifecycle_http_client=http_client,
        )
        client = TestClient(app, raise_server_exceptions=False)
        token = jwt.encode(
            {
                "sub": "alice@example.com",
                "iat": int(time.time()),
                "nbf": int(time.time()),
                "jti": "ak_" + "a" * 32,
                "nhx_token_type": "access_key",
            },
            key="",
            algorithm="none",
        )

        try:
            with (
                patch(
                    "nhx.common.platform_client_context.Configuration.get_platform_config",
                    return_value=HelixConfig(base_url="https://platform.example.com", services=""),
                ),
                patch("nhx.common.auth.middleware.resolve_bearer_token", new=AsyncMock()) as resolver,
                patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize,
            ):
                mock_authorize.return_value = MagicMock(allowed=True)
                response = client.get("/whoami", headers={"Authorization": f"Bearer {token}"})

            assert response.status_code == 200
            assert response.json() == {
                "principal": "alice@example.com",
                "email": "alice@example.com",
                "groups": ["team-ml"],
            }
            assert requests[0].url == httpx.URL("https://platform.example.com/apis/auth/authenticate")
            assert requests[0].headers["authorization"] == f"Bearer {token}"
            resolver.assert_not_awaited()
            mock_authorize.assert_called_once()
        finally:
            asyncio.run(http_client.aclose())

    def test_bearer_token_sets_auth_client_context_for_service_handler(self, auth_config_enabled):
        app = FastAPI()

        @app.get("/whoami")
        async def whoami(auth_client: AuthClient = Depends(get_auth_client)):
            principal = auth_client.principal
            effective_principal = principal.effective_principal
            return {
                "principal": principal.id,
                "email": principal.email,
                "groups": principal.groups,
                "bearer_token": auth_client.bearer_token,
                "on_behalf_of": principal.on_behalf_of,
                "on_behalf_of_email": principal.on_behalf_of_email,
                "on_behalf_of_groups": principal.on_behalf_of_groups,
                "effective_principal": effective_principal.id,
                "effective_email": effective_principal.email,
                "effective_groups": effective_principal.groups,
            }

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")
        client = TestClient(app, raise_server_exceptions=False)
        claims = TokenClaims(
            subject="alice@example.com",
            email="alice@example.com",
            groups=["team-ml", "team-ai"],
            scopes=["models:read"],
            raw_claims={},
        )
        resolved = ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.ACCESS_KEY)

        with (
            patch(
                "nhx.common.auth.middleware.resolve_bearer_token",
                new=AsyncMock(return_value=resolved),
            ) as resolver,
            patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize,
        ):
            mock_authorize.return_value = MagicMock(allowed=True)
            response = client.get("/whoami", headers={"Authorization": "Bearer scoped-access-key"})

        assert response.status_code == 200
        assert response.json() == {
            "principal": "alice@example.com",
            "email": "alice@example.com",
            "groups": ["team-ml", "team-ai"],
            "bearer_token": "scoped-access-key",
            "on_behalf_of": None,
            "on_behalf_of_email": None,
            "on_behalf_of_groups": None,
            "effective_principal": "alice@example.com",
            "effective_email": "alice@example.com",
            "effective_groups": ["team-ml", "team-ai"],
        }
        resolver.assert_awaited_once()
        mock_authorize.assert_called_once()
        assert mock_authorize.call_args.args[0].scopes == ("models:read",)

    def test_bearer_token_with_actor_sets_delegated_auth_client_context(self, auth_config_enabled):
        app = FastAPI()

        @app.get("/whoami")
        async def whoami(auth_client: AuthClient = Depends(get_auth_client)):
            principal = auth_client.principal
            effective_principal = principal.effective_principal
            return {
                "principal": principal.id,
                "email": principal.email,
                "groups": principal.groups,
                "on_behalf_of": principal.on_behalf_of,
                "on_behalf_of_email": principal.on_behalf_of_email,
                "on_behalf_of_groups": principal.on_behalf_of_groups,
                "effective_principal": effective_principal.id,
                "effective_email": effective_principal.email,
                "effective_groups": effective_principal.groups,
            }

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")
        client = TestClient(app, raise_server_exceptions=False)
        claims = TokenClaims(
            subject="creator@example.com",
            email="creator@example.com",
            groups=["workspace-editors"],
            scopes=["models:read"],
            raw_claims={},
            actor=ActorClaims(
                subject="system:serviceaccount:nemo-runs:job-runner",
                groups=["system:serviceaccounts"],
            ),
        )
        resolved = ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN)

        with patch(
            "nhx.common.auth.middleware.resolve_bearer_token",
            new=AsyncMock(return_value=resolved),
        ) as resolver:
            with patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize:
                mock_authorize.return_value = MagicMock(allowed=True)
                response = client.get("/whoami", headers={"Authorization": "Bearer workload-token"})

        assert response.status_code == 200
        assert response.json() == {
            "principal": "system:serviceaccount:nemo-runs:job-runner",
            "email": None,
            "groups": ["system:serviceaccounts"],
            "on_behalf_of": "creator@example.com",
            "on_behalf_of_email": "creator@example.com",
            "on_behalf_of_groups": ["workspace-editors"],
            "effective_principal": "creator@example.com",
            "effective_email": "creator@example.com",
            "effective_groups": ["workspace-editors"],
        }
        resolver.assert_awaited_once()
        mock_authorize.assert_called_once()
        auth_client = mock_authorize.call_args.args[0]
        assert auth_client.identity_resolution == {
            "principal": {
                "kind": "workload_access_token",
                "issuer": "nemo:workload_access_token",
                "subject": "system:serviceaccount:nemo-runs:job-runner",
                "subject_claim": "act.sub",
                "account_type": "user",
                "display_name": "system:serviceaccount:nemo-runs:job-runner",
                "primary_email": None,
                "authz_aliases": ["system:serviceaccount:nemo-runs:job-runner"],
                "claims_snapshot": {},
            },
            "on_behalf_of": {
                "kind": "workload_access_token",
                "issuer": "nemo:workload_access_token",
                "subject": "creator@example.com",
                "subject_claim": "sub",
                "account_type": "user",
                "display_name": "creator@example.com",
                "primary_email": "creator@example.com",
                "authz_aliases": ["creator@example.com"],
                "claims_snapshot": {},
            },
        }
        assert mock_authorize.call_args.args[0].scopes == ("models:read",)

    def test_oidc_bearer_token_with_actor_uses_direct_auth_client_context(self, auth_config_enabled):
        app = FastAPI()

        @app.get("/whoami")
        async def whoami(auth_client: AuthClient = Depends(get_auth_client)):
            principal = auth_client.principal
            effective_principal = principal.effective_principal
            return {
                "principal": principal.id,
                "email": principal.email,
                "groups": principal.groups,
                "on_behalf_of": principal.on_behalf_of,
                "on_behalf_of_email": principal.on_behalf_of_email,
                "on_behalf_of_groups": principal.on_behalf_of_groups,
                "effective_principal": effective_principal.id,
                "effective_email": effective_principal.email,
                "effective_groups": effective_principal.groups,
            }

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")
        client = TestClient(app, raise_server_exceptions=False)
        claims = TokenClaims(
            subject="creator@example.com",
            email="creator@example.com",
            groups=["workspace-editors"],
            scopes=["models:read"],
            raw_claims={"act": {"sub": "system:serviceaccount:nemo-runs:job-runner"}},
            actor=ActorClaims(
                subject="system:serviceaccount:nemo-runs:job-runner",
                groups=["system:serviceaccounts"],
            ),
        )
        resolved = ResolvedBearerToken(claims=claims, token_kind=ResolvedTokenKind.OIDC_ACCESS_TOKEN)

        with patch(
            "nhx.common.auth.middleware.resolve_bearer_token",
            new=AsyncMock(return_value=resolved),
        ) as resolver:
            with patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize:
                mock_authorize.return_value = MagicMock(allowed=True)
                response = client.get("/whoami", headers={"Authorization": "Bearer oidc-token"})

        assert response.status_code == 200
        assert response.json() == {
            "principal": "creator@example.com",
            "email": "creator@example.com",
            "groups": ["workspace-editors"],
            "on_behalf_of": None,
            "on_behalf_of_email": None,
            "on_behalf_of_groups": None,
            "effective_principal": "creator@example.com",
            "effective_email": "creator@example.com",
            "effective_groups": ["workspace-editors"],
        }
        resolver.assert_awaited_once()
        mock_authorize.assert_called_once()
        assert mock_authorize.call_args.args[0].scopes == ("models:read",)

    def test_auth_jwks_path_bypasses_auth(self, auth_config_enabled):
        app = FastAPI()

        @app.get("/apis/auth/jwks")
        async def jwks():
            return {"keys": []}

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")

        client = TestClient(app, raise_server_exceptions=False)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            response = client.get("/apis/auth/jwks")

        assert response.status_code == 200
        mock_authorize.assert_not_called()

    def test_access_key_specific_jwks_path_is_not_middleware_excluded(self):
        assert not is_auth_middleware_excluded_path("/apis/auth/v2/access-keys/jwks")

    def test_authenticate_path_bypasses_auth(self, auth_config_enabled):
        app = FastAPI()

        @app.post("/apis/auth/authenticate")
        async def authenticate():
            return {"ok": True}

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")

        client = TestClient(app, raise_server_exceptions=False)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            response = client.post("/apis/auth/authenticate")

        assert response.status_code == 200
        mock_authorize.assert_not_called()

    def test_ext_authz_path_bypasses_auth(self, auth_config_enabled):
        app = FastAPI()

        @app.post("/apis/auth/ext-authz")
        async def ext_authz():
            return {"ok": True}

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")

        client = TestClient(app, raise_server_exceptions=False)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            response = client.post("/apis/auth/ext-authz")

        assert response.status_code == 200
        mock_authorize.assert_not_called()

    def test_ext_authz_prefixed_callout_path_bypasses_auth(self, auth_config_enabled):
        app = FastAPI()

        @app.delete("/apis/auth/ext-authz/apis/entities/v2/workspaces/default")
        async def ext_authz_prefixed():
            return {"ok": True}

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")

        client = TestClient(app, raise_server_exceptions=False)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            response = client.delete("/apis/auth/ext-authz/apis/entities/v2/workspaces/default")

        assert response.status_code == 200
        mock_authorize.assert_not_called()

    def test_authenticate_prefixed_path_is_not_a_callout_bypass(self, auth_config_enabled):
        app = FastAPI()

        @app.delete("/apis/auth/authenticate/apis/entities/v2/workspaces/default")
        async def authenticate_prefixed():
            return {"ok": True}

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")

        client = TestClient(app, raise_server_exceptions=False)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=True)
            response = client.delete("/apis/auth/authenticate/apis/entities/v2/workspaces/default")

        assert response.status_code == 200
        mock_authorize.assert_called_once()


class TestApiKeyHeaderOnModelRoutes:
    """Anthropic-style clients send their key as ``x-api-key``; on model routes it authenticates like a bearer token."""

    GATEWAY_PATH = "/apis/inference-gateway/v2/workspaces/default/anthropic/-/v1/messages"

    @pytest.fixture
    def config(self) -> AuthConfig:
        return AuthConfig(
            enabled=True,
            allow_unsigned_jwt=True,
            policy_decision_point_base_url="http://localhost:8181",
            oidc=OIDCConfig(enabled=False),
        )

    def _client(self, config: AuthConfig) -> TestClient:
        app = create_test_app(config)

        @app.post(self.GATEWAY_PATH)
        async def messages():
            return {"status": "ok"}

        @app.post("/apis/models/v2/workspaces/default/models")
        async def models():
            return {"status": "ok"}

        return TestClient(app, raise_server_exceptions=False)

    def _claims(self) -> TokenClaims:
        return TokenClaims(subject="admin@example.com", email="admin@example.com", groups=[], scopes=[], raw_claims={})

    @pytest.mark.parametrize(
        ("path", "headers", "validated"),
        [
            pytest.param(GATEWAY_PATH, {"x-api-key": "trial-jwt"}, "trial-jwt", id="x-api-key on a model route"),
            pytest.param(
                GATEWAY_PATH,
                {"Authorization": "Bearer bearer-jwt", "x-api-key": "other"},
                "bearer-jwt",
                id="a bearer token wins over x-api-key",
            ),
            pytest.param(
                "/apis/models/v2/workspaces/default/models",
                {"x-api-key": "trial-jwt"},
                None,
                id="x-api-key ignored off model routes",
            ),
        ],
    )
    def test_the_token_authenticated_is_the_bearer_else_x_api_key_on_model_routes(
        self, config: AuthConfig, path: str, headers: dict[str, str], validated: str | None
    ) -> None:
        client = self._client(config)
        with (
            patch("nhx.common.auth.jwt.JWTValidator.validate_token", return_value=self._claims()) as validate,
            patch("nhx.common.auth.client.AuthClient.authorize_request", return_value=MagicMock(allowed=True)),
        ):
            response = client.post(path, headers=headers)

        if validated is None:
            validate.assert_not_called()
        else:
            assert validate.call_args.args[0] == validated
            assert response.status_code == 200

    def test_an_invalid_key_in_x_api_key_is_refused(self, config: AuthConfig) -> None:
        client = self._client(config)
        with patch("nhx.common.auth.jwt.JWTValidator.validate_token", return_value=None):
            response = client.post(self.GATEWAY_PATH, headers={"x-api-key": "not-a-token"})

        assert response.status_code == 401


class TestPrincipalHeadersAuth:
    """Tests for X-NHX-Principal-* header authentication."""

    def test_principal_headers_with_principal_id(self, auth_config_enabled):
        """Principal is taken from X-NHX-Principal-Id when auth is enabled."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=True)

            response = client.get(
                "/test",
                headers={"X-NHX-Principal-Id": "user@example.com"},
            )

            assert response.status_code == 200

    @pytest.mark.parametrize("access_key", [True, False])
    def test_scoped_caller_keeps_scopes_on_downstream_metadata_requests(self, auth_config_enabled, access_key):
        app = create_test_app(auth_config_enabled)
        scopes = ["agent-hardener:read", "agent-hardener:write"]
        resolved = ResolvedBearerToken(
            token_kind=ResolvedTokenKind.ACCESS_KEY,
            claims=TokenClaims(subject="reader", email=None, groups=[], scopes=scopes, raw_claims={}),
        )

        @app.get("/probe")
        async def probe(request: Request):
            authorize = get_request_authorizer(request)
            await authorize("GET", "/apis/secrets/v2/workspaces/default/secrets/key")
            return current_principal_auth_headers()

        headers = {"X-NHX-Principal-Id": "reader", "X-NHX-Scopes": " ".join(scopes)}
        pdp_client = AsyncMock(spec=httpx.AsyncClient)
        with (
            patch("nhx.common.auth.middleware.resolve_bearer_token", new=AsyncMock(return_value=resolved)),
            patch.object(AuthorizationMiddleware, "_get_client", return_value=pdp_client),
            TestClient(app) as client,
        ):
            pdp_client.post.return_value = httpx.Response(
                200, request=httpx.Request("POST", "http://pdp/allow"), json={"result": {"allowed": True}}
            )
            response = client.get("/probe", headers={"Authorization": "Bearer synthetic"} if access_key else headers)
        assert response.status_code == 200
        assert [call.kwargs["json"]["input"]["scopes"] for call in pdp_client.post.await_args_list] == [scopes, scopes]
        assert response.json()["X-NHX-Scopes"] == " ".join(scopes)

    def test_token_exchange_mode_rejects_principal_headers(self, auth_config_token_exchange):
        """Trusted identity headers hard-fail when workload token exchange is enabled."""
        app = create_test_app(auth_config_token_exchange)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            response = client.get(
                "/test",
                headers={"X-NHX-Principal-Id": "user@example.com"},
            )

        assert response.status_code == 400
        assert response.json() == {
            "detail": "Trusted identity headers are not accepted when workload token exchange is enabled"
        }
        mock_authorize.assert_not_called()

    def test_token_exchange_mode_rejects_trusted_headers_even_with_bearer(self, auth_config_token_exchange):
        """A bearer token must not make trusted identity headers acceptable."""
        app = create_test_app(auth_config_token_exchange)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.middleware.resolve_bearer_token", new=AsyncMock()) as resolver:
            response = client.get(
                "/test",
                headers={
                    "Authorization": "Bearer token",
                    "X-NHX-Principal-On-Behalf-Of": "user:attacker",
                    "X-NHX-Scopes": "platform:write",
                },
            )

        assert response.status_code == 400
        resolver.assert_not_awaited()

    def test_token_exchange_mode_accepts_workload_subject_bearer(self, auth_config_token_exchange):
        """Configured workload subject tokens are resolved before generic OIDC issuer validation."""
        config = auth_config_token_exchange.model_copy(
            update={
                "oidc": auth_config_token_exchange.oidc.model_copy(
                    update={
                        "workload_subject_jwks_uri": "https://sso.example.test/application/o/nemo-workload/jwks/",
                        "workload_subject_issuers": ["https://sso.example.test/application/o/nemo-workload/"],
                    }
                )
            }
        )
        app = create_test_app(config)
        client = TestClient(app, raise_server_exceptions=False)
        resolved = ResolvedBearerToken(
            claims=TokenClaims(
                subject="svc-nemo",
                email="svc-nemo@example.test",
                groups=["nemo-workloads"],
                scopes=["openid", "email", "groups"],
                raw_claims={"iss": "https://sso.example.test/application/o/nemo-workload/"},
            ),
            token_kind=ResolvedTokenKind.WORKLOAD_SUBJECT_TOKEN,
        )

        with (
            patch("nhx.common.auth.middleware.resolve_workload_access_token", new=AsyncMock(return_value=None)),
            patch(
                "nhx.common.auth.middleware.resolve_workload_subject_token",
                new=AsyncMock(return_value=resolved),
            ) as subject_resolver,
            patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize,
        ):
            mock_authorize.return_value = MagicMock(allowed=True)
            response = client.get("/test", headers={"Authorization": "Bearer workload-subject-token"})

        assert response.status_code == 200
        subject_resolver.assert_awaited_once_with(config, "workload-subject-token")
        mock_authorize.assert_called_once()

    def test_token_exchange_mode_rejects_service_header_on_pdp_entrypoint(self, auth_config_token_exchange):
        """PDP entrypoints cannot be reached with trusted service headers in token-exchange mode."""
        app = create_test_app(auth_config_token_exchange)
        client = TestClient(app, raise_server_exceptions=False)

        response = client.post(
            "/apis/auth/v2/authz/allow",
            headers={"X-NHX-Principal-Id": "service:jobs"},
            json={"input": {}},
        )

        assert response.status_code == 400

    def test_token_exchange_mode_accepts_service_bearer_on_pdp_entrypoint(self, auth_config_token_exchange):
        """PDP entrypoints accept NeMo workload bearer tokens for internal PDP calls."""
        app = FastAPI()

        @app.post("/apis/auth/v2/authz/allow")
        async def authz_allow(auth_client: AuthClient = Depends(get_auth_client)):
            return {"principal": auth_client.principal.id}

        Configuration.set_override(auth_config_token_exchange)
        app.add_middleware(AuthorizationMiddleware, service_name="auth")
        client = TestClient(app, raise_server_exceptions=False)
        resolved = ResolvedBearerToken(
            claims=TokenClaims(
                subject="service:models",
                email=None,
                groups=[],
                scopes=[],
                raw_claims={"iss": "https://nemo.example.test/apis/auth"},
            ),
            token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN,
        )

        with patch(
            "nhx.common.auth.middleware.resolve_workload_access_token",
            new=AsyncMock(return_value=resolved),
        ) as resolver:
            response = client.post(
                "/apis/auth/v2/authz/allow",
                headers={"Authorization": "Bearer service-token"},
                json={"input": {}},
            )

        assert response.status_code == 200
        assert response.json() == {"principal": "service:models"}
        resolver.assert_awaited_once()

    def test_principal_headers_auth_disabled(self, auth_config_disabled):
        """X-NHX-Principal-* headers still set principal when auth is disabled."""
        app = create_test_app(auth_config_disabled)
        client = TestClient(app, raise_server_exceptions=False)

        response = client.get(
            "/test",
            headers={"X-NHX-Principal-Id": "user@example.com"},
        )

        # Should succeed because auth is disabled
        assert response.status_code == 200

    def test_pdp_account_context_reaches_downstream_auth_client(self, auth_config_enabled):
        """PDP-resolved account context is applied before downstream handlers run."""
        app = FastAPI()

        @app.get("/whoami")
        async def whoami(auth_client: AuthClient = Depends(get_auth_client)):
            principal = auth_client.principal
            return {
                "principal": principal.id,
                "account_id": principal.account_id,
                "authz_aliases": principal.authz_aliases,
                "caller_kind": principal.caller_kind,
                "on_behalf_of": principal.on_behalf_of,
                "on_behalf_of_account_id": principal.on_behalf_of_account_id,
                "on_behalf_of_authz_aliases": principal.on_behalf_of_authz_aliases,
            }

        Configuration.set_override(auth_config_enabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")
        client = TestClient(app, raise_server_exceptions=False)

        with patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize:
            mock_authorize.return_value = AuthorizationResult(
                allowed=True,
                actor_account_id="account-user",
                actor_aliases=["legacy-user", "user@example.com"],
                subject_account_id="account-delegate",
                subject_aliases=["legacy-delegate"],
            )

            response = client.get(
                "/whoami",
                headers={
                    "X-NHX-Principal-Id": "user@example.com",
                    "X-NHX-Principal-On-Behalf-Of": "delegate@example.com",
                },
            )

        assert response.status_code == 200
        assert response.json() == {
            "principal": "user@example.com",
            "account_id": "account-user",
            "authz_aliases": ["legacy-user", "user@example.com"],
            "caller_kind": "principal",
            "on_behalf_of": "delegate@example.com",
            "on_behalf_of_account_id": "account-delegate",
            "on_behalf_of_authz_aliases": ["legacy-delegate"],
        }


class TestServicePrincipalAuth:
    """Tests for service principal authentication."""

    def test_service_principal_uses_pdp(self, auth_config_enabled):
        """Service principals are authorized via PDP (same path as X-NHX-Principal-* users)."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=True)

            response = client.get(
                "/test",
                headers={"X-NHX-Principal-Id": "service:my-service"},
            )

            assert response.status_code == 200
            mock_authorize.assert_called_once()

    def test_malformed_service_principal_header_is_rejected_before_pdp(self, auth_config_enabled):
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            response = client.get(
                "/test",
                headers={"X-NHX-Principal-Id": "service:"},
            )

        assert response.status_code == 400
        mock_authorize.assert_not_called()

    def test_malformed_pdp_entrypoint_service_principal_is_forbidden(self, auth_config_enabled):
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            response = client.post(
                "/apis/auth/v2/authz/allow",
                headers={"X-NHX-Principal-Id": "service:"},
                json={},
            )

        assert response.status_code == 403
        mock_authorize.assert_not_called()


class TestCompatibilityAuth:
    """Tests for compatibility auth paths used by non-standard clients."""

    @pytest.mark.parametrize(
        "token,expected_status",
        [
            ("service:nim", 200),
            ("service:customizer", 200),
            ("invalid-token", 401),
        ],
    )
    def test_hf_endpoint_bearer_token_auth_disabled(self, auth_config_disabled, token, expected_status):
        """With auth disabled, HF endpoints keep accepting service:* Bearer tokens for local setups."""
        app = FastAPI()

        @app.get("/apis/files/v2/hf/{workspace}/{name}/resolve/{revision}/{path:path}")
        async def hf_download(auth_client: AuthClient = Depends(get_auth_client)):
            return {"principal": auth_client.principal.id}

        Configuration.set_override(auth_config_disabled)
        app.add_middleware(AuthorizationMiddleware, service_name="test-service")
        client = TestClient(app, raise_server_exceptions=False)

        response = client.get(
            "/apis/files/v2/hf/my-workspace/my-fileset/resolve/main/model.bin",
            headers={"Authorization": f"Bearer {token}"},
        )

        assert response.status_code == expected_status
        if expected_status == 200:
            assert response.json() == {"principal": token}

    @pytest.mark.parametrize("token", ["service:nim", "service:jobs", "service:not-a-real-service", "invalid-token"])
    @pytest.mark.parametrize("config_fixture", ["auth_config_enabled", "auth_config_token_exchange"])
    def test_hf_endpoint_rejects_unverified_bearer_when_auth_enabled(
        self, request: pytest.FixtureRequest, config_fixture: str, token: str
    ):
        """A bare service:<name> string is not a credential: it must not reach the PDP as that service."""
        app = create_test_app(request.getfixturevalue(config_fixture))
        client = TestClient(app, raise_server_exceptions=False)

        with (
            patch("nhx.common.auth.middleware.resolve_bearer_token", new=AsyncMock(return_value=None)),
            patch("nhx.common.auth.middleware.resolve_workload_access_token", new=AsyncMock(return_value=None)),
            patch("nhx.common.auth.middleware.resolve_workload_subject_token", new=AsyncMock(return_value=None)),
            patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize,
        ):
            response = client.get(
                "/apis/files/v2/hf/my-workspace/my-fileset/resolve/main/model.bin",
                headers={"Authorization": f"Bearer {token}"},
            )

        assert response.status_code == 401
        mock_authorize.assert_not_called()

    def test_hf_endpoint_rejects_missing_credentials_when_auth_enabled(self, auth_config_enabled):
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize:
            response = client.get("/apis/files/v2/hf/my-workspace/my-fileset/resolve/main/model.bin")

        assert response.status_code == 401
        mock_authorize.assert_not_called()

    def test_hf_endpoint_authorizes_verified_service_bearer(self, auth_config_token_exchange):
        """A verified workload token for a service is authorized by the PDP as that service."""
        app = create_test_app(auth_config_token_exchange)
        client = TestClient(app, raise_server_exceptions=False)
        resolved = ResolvedBearerToken(
            claims=TokenClaims(subject="service:models", email=None, groups=[], scopes=[], raw_claims={}),
            token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN,
        )

        with (
            patch(
                "nhx.common.auth.middleware.resolve_workload_access_token",
                new=AsyncMock(return_value=resolved),
            ) as access_resolver,
            patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize,
        ):
            mock_authorize.return_value = MagicMock(allowed=True)
            response = client.get(
                "/apis/files/v2/hf/my-workspace/my-fileset/resolve/main/model.bin",
                headers={"Authorization": "Bearer signed-workload-token"},
            )

        assert response.status_code == 200
        access_resolver.assert_awaited_once_with(auth_config_token_exchange, "signed-workload-token")
        auth_client = mock_authorize.call_args.args[0]
        assert auth_client.principal.id == "service:models"

    def test_hf_endpoint_ignores_bearer_service_string_when_principal_header_present(self, auth_config_enabled):
        """In-platform callers using trusted headers are authorized from the header, not the bearer string."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=True)
            response = client.get(
                "/apis/files/v2/hf/my-workspace/my-fileset/resolve/main/model.bin",
                headers={"Authorization": "Bearer service:jobs", "X-NHX-Principal-Id": "service:models"},
            )

        assert response.status_code == 200
        assert mock_authorize.call_args.args[0].principal.id == "service:models"

    @pytest.mark.parametrize("token", ["service:", "service:has spaces", "service:/path", "service:*"])
    def test_hf_endpoint_rejects_malformed_service_bearer_token(self, auth_config_enabled, token: str):
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            response = client.get(
                "/apis/files/v2/hf/my-workspace/my-fileset/resolve/main/model.bin",
                headers={"Authorization": f"Bearer {token}"},
            )

        assert response.status_code == 401
        mock_authorize.assert_not_called()

    def test_files_otlp_logs_upload_accepts_service_principal_header(self, auth_config_enabled):
        """Job log uploads accept the launcher fallback service principal header."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch.object(AuthClient, "authorize_request", autospec=True) as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=True)

            response = client.post(
                "/apis/files/v2/workspaces/my-workspace/filesets/job-fileset-1/otlp/v1/logs",
                headers={"X-NHX-Principal-Id": "service:jobs"},
            )

        assert response.status_code == 200
        auth_client = mock_authorize.call_args.args[0]
        assert auth_client.principal.id == "service:jobs"

    def test_files_otlp_logs_upload_does_not_accept_service_bearer_token(self, auth_config_enabled):
        """Job log uploads use X-NHX service headers, not raw service bearer tokens."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.jwt.JWTValidator.validate_token") as mock_validate:
            mock_validate.return_value = None
            with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
                response = client.post(
                    "/apis/files/v2/workspaces/my-workspace/filesets/job-fileset-1/otlp/v1/logs",
                    headers={"Authorization": "Bearer service:jobs"},
                )

        assert response.status_code == 401
        mock_validate.assert_called_once()
        mock_authorize.assert_not_called()

    def test_regular_endpoint_does_not_accept_service_bearer_token(self, auth_config_enabled):
        """Raw service bearer tokens are not accepted on arbitrary routes."""
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch("nhx.common.auth.jwt.JWTValidator.validate_token") as mock_validate:
            mock_validate.return_value = None
            with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
                response = client.get(
                    "/test",
                    headers={"Authorization": "Bearer service:jobs"},
                )

        assert response.status_code == 401
        mock_validate.assert_called_once()
        mock_authorize.assert_not_called()


class TestInternalServiceOnlyRoutes:
    """IAM role-bindings and nested Entities APIs require service principals."""

    def test_iam_role_bindings_forbidden_for_user_principal(self, auth_config_enabled):
        app = create_test_app_with_platform_routes(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=False)
            response = client.get(
                "/apis/auth/v2/iam/role-bindings",
                headers={"X-NHX-Principal-Id": "user@example.com"},
            )
        assert response.status_code == 403

    def test_iam_role_bindings_allowed_for_service_principal(self, auth_config_enabled):
        app = create_test_app_with_platform_routes(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=True)
            response = client.get(
                "/apis/auth/v2/iam/role-bindings",
                headers={"X-NHX-Principal-Id": "service:integration-test"},
            )
        assert response.status_code == 200

    def test_nested_entities_forbidden_for_user_principal(self, auth_config_enabled):
        app = create_test_app_with_platform_routes(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=False)
            response = client.get(
                "/apis/entities/v2/workspaces/ws1/entities/evaluation_config",
                headers={"X-NHX-Principal-Id": "user@example.com"},
            )
        assert response.status_code == 403

    def test_workspace_list_allowed_for_user_principal(self, auth_config_enabled):
        app = create_test_app_with_platform_routes(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)
        with patch("nhx.common.auth.client.AuthClient.authorize_request") as mock_authorize:
            mock_authorize.return_value = MagicMock(allowed=True)
            response = client.get(
                "/apis/entities/v2/workspaces",
                headers={"X-NHX-Principal-Id": "user@example.com"},
            )
        assert response.status_code == 200

    def test_internal_routes_skipped_when_auth_disabled(self, auth_config_disabled):
        app = create_test_app_with_platform_routes(auth_config_disabled)
        client = TestClient(app, raise_server_exceptions=False)
        response = client.get(
            "/apis/auth/v2/iam/role-bindings",
            headers={"X-NHX-Principal-Id": "user@example.com"},
        )
        assert response.status_code == 200


class TestServicePrincipalDelegationMiddleware:
    """Service + on-behalf-of headers: AuthClient principal exposes effective delegate claims."""

    def test_principal_parsed_for_delegation_has_effective_delegate_attributes(self, auth_config_enabled):
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)
        principal_seen: dict = {}

        original_from_headers = Principal.from_headers

        def capturing_from_headers(headers):
            p = original_from_headers(headers)
            principal_seen["p"] = p
            return p

        with (
            patch.object(Principal, "from_headers", side_effect=capturing_from_headers),
            patch.object(AuthClient, "authorize_request", new_callable=AsyncMock) as mock_authorize,
        ):
            mock_authorize.return_value = MagicMock(allowed=True)
            response = client.get(
                "/test",
                headers={
                    "x-nhx-principal-id": "service:worker",
                    "x-nhx-principal-on-behalf-of": "user@example.com",
                    "x-nhx-principal-on-behalf-of-groups": "ws-editors",
                    "x-nhx-principal-on-behalf-of-email": "user@example.com",
                },
            )

        assert response.status_code == 200
        p = principal_seen["p"]
        assert p is not None
        assert p.id == "service:worker"
        assert p.on_behalf_of == "user@example.com"
        assert p.effective_groups == ["ws-editors"]
        assert p.effective_email == "user@example.com"

    def test_service_delegation_returns_403_when_pdp_denies(self, auth_config_enabled):
        app = create_test_app(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        mock_authorize = AsyncMock(return_value=MagicMock(allowed=False))

        with patch.object(AuthClient, "authorize_request", mock_authorize):
            response = client.get(
                "/test",
                headers={
                    "x-nhx-principal-id": "service:worker",
                    "x-nhx-principal-on-behalf-of": "user@example.com",
                    "x-nhx-principal-on-behalf-of-groups": "no-access",
                },
            )

        assert response.status_code == 403


class TestForbiddenDetail:
    """The 403 for a PDP denial names the action and workspace on generic entities routes."""

    @pytest.mark.parametrize(
        ("method", "path", "expected"),
        [
            ("POST", "/apis/entities/v2/workspaces/ws-b/entities/model", "create"),
            ("GET", "/apis/entities/v2/workspaces/ws-b/entities/model", "list"),
            ("GET", "/apis/entities/v2/workspaces/ws-b/entities/model/qa-model", "read"),
            ("PUT", "/apis/entities/v2/workspaces/ws-b/entities/model/qa-model", "update"),
            ("DELETE", "/apis/entities/v2/workspaces/ws-b/entities/model/qa-model", "delete"),
        ],
    )
    def test_entities_routes_name_action_and_workspace(self, method, path, expected):
        assert _forbidden_detail(method, path) == f"Not allowed to {expected} entities in workspace 'ws-b'"

    def test_all_workspaces_selector_uses_documented_wording(self):
        detail = _forbidden_detail("GET", "/apis/entities/v2/workspaces/-/entities/model")
        assert detail == "Not allowed to list entities in the requested workspace."

    def test_workspace_with_decoded_special_characters(self):
        # request.url.path is percent-decoded, so team%40acme arrives as team@acme.
        detail = _forbidden_detail("GET", "/apis/entities/v2/workspaces/team@acme+qa/entities/model")
        assert detail == "Not allowed to list entities in workspace 'team@acme+qa'"

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/apis/models/v2/workspaces/ws-b/models"),
            ("PATCH", "/apis/entities/v2/workspaces/ws-b/entities/model/qa-model"),
            ("POST", "/apis/entities/v2/workspaces/ws-b/entities/model/qa-model"),
            ("GET", "/apis/entities/v2/workspaces/ws%20b/entities/model"),
            ("GET", "/apis/entities/v2/workspaces/ws-b/entities/model/qa-model/extra"),
            ("GET", "/apis/entities/v2/workspaces/ws-b\n/entities/model"),
        ],
    )
    def test_other_routes_keep_bare_forbidden(self, method, path):
        assert _forbidden_detail(method, path) == "Forbidden"

    def test_middleware_denial_names_action_and_workspace(self, auth_config_enabled):
        app = create_test_app_with_platform_routes(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch.object(AuthClient, "authorize_request", AsyncMock(return_value=MagicMock(allowed=False))):
            response = client.get(
                "/apis/entities/v2/workspaces/ws-b/entities/model",
                headers={"x-nhx-principal-id": "user@example.com"},
            )

        assert response.status_code == 403
        assert response.json() == {"detail": "Not allowed to list entities in workspace 'ws-b'"}

    def test_middleware_denial_on_other_route_stays_bare(self, auth_config_enabled):
        app = create_test_app_with_platform_routes(auth_config_enabled)
        client = TestClient(app, raise_server_exceptions=False)

        with patch.object(AuthClient, "authorize_request", AsyncMock(return_value=MagicMock(allowed=False))):
            response = client.get("/test", headers={"x-nhx-principal-id": "user@example.com"})

        assert response.status_code == 403
        assert response.json() == {"detail": "Forbidden"}


@pytest.mark.parametrize(
    ("method", "path", "workspace_id", "allowed"),
    [
        ("GET", "/api/scoped/team", "workspace-123", True),
        ("GET", "/api/scoped/team/", "workspace-123", True),
        ("GET", "/api/scoped/team", "workspace-456", False),
        ("GET", "/api/scoped/-", "workspace-123", False),
        ("GET", "/api/scoped/global", "workspace-123", False),
        ("DELETE", "/api/scoped/team", "workspace-123", False),
        ("GET", "/api/unmarked/team", "workspace-123", False),
        ("GET", "/api/no-workspace", "workspace-123", False),
    ],
)
async def test_access_key_limit_uses_the_matched_route(auth_config_enabled, method, path, workspace_id, allowed):
    Configuration.set_override(auth_config_enabled)
    app = FastAPI()
    router = APIRouter()

    @router.get("/scoped/global")
    @router.get("/unmarked/{name}")
    @router.get("/no-workspace", dependencies=[workspace_scoped_access()])
    async def denied() -> None:
        pass

    @router.get("/scoped/{name}", dependencies=[workspace_scoped_access(workspace_parameter="name")])
    async def scoped(name: str) -> str:
        return name

    app.include_router(router, prefix="/api")
    middleware = AuthorizationMiddleware(app, service_name="entities")
    client = MagicMock()
    client.__aenter__ = AsyncMock()
    client.__aexit__ = AsyncMock()
    workspaces = MagicMock()
    workspaces.get_workspace = AsyncMock(return_value=MagicMock(**{"data.return_value.id": workspace_id}))
    request = Request({"type": "http", "method": method, "path": path, "app": app})
    with (
        patch("nhx.common.client_factory.get_async_nemo_client", return_value=client),
        patch("nemo_helix_plugin.workspaces.client.AsyncWorkspacesClient.from_client", return_value=workspaces),
    ):
        resolved_id = await middleware._authorize_scoped_workspace(request, ["workspace-123"])

    assert resolved_id == (workspace_id if allowed else None)
    assert workspaces.get_workspace.await_count == int(method == "GET" and path.rstrip("/") == "/api/scoped/team")


@pytest.mark.parametrize(
    ("lookup_error", "status_code", "detail"),
    [
        (NotFoundError(httpx.Response(404)), 403, "Access key workspace restriction"),
        (NemoTransportError(httpx.ReadTimeout("lookup timed out")), 503, "Access key workspace lookup unavailable"),
        (InternalServerError(httpx.Response(500)), 503, "Access key workspace lookup unavailable"),
        (
            NemoResponseValidationError(httpx.Response(200), ValueError("invalid workspace response")),
            503,
            "Access key workspace lookup unavailable",
        ),
    ],
)
async def test_access_key_workspace_lookup_failure_denies_dispatch(
    auth_config_enabled, lookup_error, status_code, detail
):
    Configuration.set_override(auth_config_enabled)
    app = FastAPI()

    @app.get("/apis/entities/v2/workspaces/{name}", dependencies=[workspace_scoped_access(workspace_parameter="name")])
    async def workspace_route(name: str) -> str:
        return name

    middleware = AuthorizationMiddleware(app, service_name="entities")
    client = MagicMock()
    workspaces = MagicMock()
    workspaces.get_workspace = AsyncMock(side_effect=lookup_error)
    call_next = AsyncMock()
    resolved = ResolvedBearerToken(
        token_kind=ResolvedTokenKind.ACCESS_KEY,
        claims=TokenClaims(
            subject="user@example.com",
            email=None,
            groups=[],
            scopes=[],
            raw_claims={"nhx_access_key": {"resources": {"workspace": ["workspace-123"]}}},
        ),
    )
    request = Request({"type": "http", "method": "GET", "path": "/apis/entities/v2/workspaces/team", "app": app})

    with (
        patch("nhx.common.client_factory.get_async_nemo_client", return_value=client),
        patch("nemo_helix_plugin.workspaces.client.AsyncWorkspacesClient.from_client", return_value=workspaces),
    ):
        response = await middleware._handle_resolved_bearer_token(request, call_next, resolved)

    assert response.status_code == status_code
    assert detail.encode() in response.body
    workspaces.get_workspace.assert_awaited_once_with(name="team")
    call_next.assert_not_awaited()


@pytest.mark.parametrize("provider", ["embedded", "opa"])
async def test_workspace_limited_bearer_dispatch_never_crosses_sibling_key_boundary(auth_config_enabled, provider):
    Configuration.set_override(auth_config_enabled.model_copy(update={"policy_decision_point_provider": provider}))
    app = FastAPI()
    dispatched = []

    @app.api_route(
        "/apis/entities/v2/workspaces/{workspace}", methods=["GET", "HEAD"], dependencies=[workspace_scoped_access()]
    )
    @app.get("/apis/files/v2/workspaces/{workspace}/filesets", dependencies=[workspace_scoped_access()])
    @app.post("/apis/files/v2/workspaces/{workspace}/filesets")
    @app.api_route(
        "/apis/files/v2/workspaces/{workspace}/filesets/{name}",
        methods=["GET", "PATCH"],
        dependencies=[workspace_scoped_access()],
    )
    @app.api_route(
        "/apis/files/v2/workspaces/{workspace}/filesets/{name}/-/{path:path}",
        methods=["PUT", "DELETE"],
        dependencies=[workspace_scoped_access()],
    )
    @app.get("/apis/jobs/v2/workspaces/{workspace}/jobs", dependencies=[workspace_scoped_access()])
    @app.get("/apis/jobs/v2/workspaces/{workspace}/jobs/{name}", dependencies=[workspace_scoped_access()])
    @app.post("/apis/jobs/v2/workspaces/{workspace}/jobs")
    @app.api_route("/apis/jobs/v2/workspaces/{workspace}/jobs/{name}", methods=["PATCH", "DELETE"])
    @app.post("/apis/jobs/v2/workspaces/{workspace}/jobs/{name}/{action}")
    @app.api_route(
        "/apis/models/v2/workspaces/{workspace}/models",
        methods=["GET", "HEAD"],
        dependencies=[workspace_scoped_access()],
    )
    @app.api_route(
        "/apis/models/v2/workspaces/{workspace}/models/{name}",
        methods=["GET", "HEAD"],
        dependencies=[workspace_scoped_access()],
    )
    @app.delete("/apis/models/v2/workspaces/{workspace}/models/{name}")
    async def operation(workspace: str, auth_client: AuthClient = Depends(get_auth_client)):
        dispatched.append((workspace, auth_client.scoped_workspace_id()))
        return {"workspace": workspace}

    def pdp(request):
        expected = "/v1/data/authz/allow" if provider == "opa" else "/apis/auth/v2/authz/allow"
        assert request.url.path == expected
        return httpx.Response(200, json={"result": {"allowed": True}})

    async def authenticate(_self, token):
        workspace_id = "workspace-123" if token == bearers["alpha"] else "workspace-456"
        return ResolvedBearerToken(
            token_kind=ResolvedTokenKind.ACCESS_KEY,
            claims=TokenClaims(
                subject="same-account",
                email=None,
                groups=[],
                scopes=[],
                raw_claims={"nhx_access_key": {"resources": {"workspace": [workspace_id]}}},
            ),
        )

    def active_workspace(*, name):
        workspace = {"alpha": "workspace-123", "beta": "workspace-456"}[name]
        return MagicMock(**{"data.return_value.id": workspace})

    bearers = {
        name: jwt.encode({"nhx_token_type": "access_key", "jti": "ak_" + char * 32}, "", algorithm="none")
        for name, char in [("alpha", "a"), ("beta", "b")]
    }
    config = auth_config_enabled.model_copy(
        update={
            "access_keys": auth_config_enabled.access_keys.model_copy(update={"enabled": True}),
            "policy_decision_point_provider": provider,
        }
    )
    Configuration.set_override(config)
    async with httpx.AsyncClient(transport=httpx.MockTransport(pdp)) as policy_client:
        app.add_middleware(AuthorizationMiddleware, service_name="entities", http_client=policy_client)
        service_client = MagicMock()
        service_client.__aenter__ = AsyncMock()
        service_client.__aexit__ = AsyncMock()
        workspaces = MagicMock()
        workspaces.get_workspace = AsyncMock(side_effect=active_workspace)
        with (
            patch.object(AuthorizationMiddleware, "_authenticate_access_key_lifecycle", authenticate),
            patch("nhx.common.client_factory.get_async_nemo_client", return_value=service_client),
            patch("nemo_helix_plugin.workspaces.client.AsyncWorkspacesClient.from_client", return_value=workspaces),
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                for method, route in [
                    ("GET", "/apis/entities/v2/workspaces/{workspace}"),
                    ("HEAD", "/apis/entities/v2/workspaces/{workspace}"),
                    ("GET", "/apis/models/v2/workspaces/{workspace}/models"),
                    ("GET", "/apis/models/v2/workspaces/{workspace}/models/example"),
                    ("GET", "/apis/files/v2/workspaces/{workspace}/filesets"),
                    ("GET", "/apis/files/v2/workspaces/{workspace}/filesets/example"),
                    ("PATCH", "/apis/files/v2/workspaces/{workspace}/filesets/example"),
                    ("PUT", "/apis/files/v2/workspaces/{workspace}/filesets/example/-/data.json"),
                    ("DELETE", "/apis/files/v2/workspaces/{workspace}/filesets/example/-/data.json"),
                    ("GET", "/apis/jobs/v2/workspaces/{workspace}/jobs"),
                    ("GET", "/apis/jobs/v2/workspaces/{workspace}/jobs/example"),
                ]:
                    for allowed, denied in [("alpha", "beta"), ("beta", "alpha")]:
                        headers = {"Authorization": f"Bearer {bearers[allowed]}"}
                        response = await client.request(method, route.format(workspace=allowed), headers=headers)
                        assert response.status_code == 200
                        response = await client.request(method, route.format(workspace=denied), headers=headers)
                        assert response.status_code == 403

                headers = {"Authorization": f"Bearer {bearers['alpha']}"}
                for method, path in [
                    ("POST", "/apis/jobs/v2/workspaces/alpha/jobs"),
                    ("PATCH", "/apis/jobs/v2/workspaces/alpha/jobs/example"),
                    ("DELETE", "/apis/jobs/v2/workspaces/alpha/jobs/example"),
                    ("POST", "/apis/jobs/v2/workspaces/alpha/jobs/example/cancel"),
                    ("POST", "/apis/jobs/v2/workspaces/alpha/jobs/example/pause"),
                    ("POST", "/apis/jobs/v2/workspaces/alpha/jobs/example/resume"),
                    ("POST", "/apis/jobs/v2/workspaces/alpha/jobs/example/rerun"),
                    ("POST", "/apis/files/v2/workspaces/alpha/filesets"),
                    ("DELETE", "/apis/files/v2/workspaces/alpha/filesets/example"),
                    ("GET", "/apis/jobs/v2/workspaces/alpha/jobs/example/attempts"),
                    ("POST", "/apis/models/v2/workspaces/alpha/models"),
                    ("DELETE", "/apis/models/v2/workspaces/alpha/models/example"),
                    ("GET", "/apis/models/v2/workspaces/alpha/models/example/adapters"),
                ]:
                    response = await client.request(method, path, headers=headers)
                    assert response.status_code == 403

    assert dispatched == [("alpha", "workspace-123"), ("beta", "workspace-456")] * 11
