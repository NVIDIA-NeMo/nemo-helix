# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the WASM policy engine."""

import hashlib
import json
import os
import time
from pathlib import Path
from queue import Queue
from threading import Barrier, Thread
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import httpx
import pytest
import respx
import yaml
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from nemo_deployments_plugin.auth_proxy import build_auth_proxy_container
from nemo_deployments_plugin.deployment_auth import plan_deployment_auth
from nemo_deployments_plugin.entities import DeploymentConfig
from nemo_helix_plugin.auth import AuthContext
from nhx.common.auth.middleware import AuthorizationMiddleware
from nhx.common.auth.workload_proxy import main as workload_proxy
from nhx.common.config import AuthConfig
from nhx.common.service.dependencies import get_entity_client
from nhx.core.auth.app.embedded_pdp import (
    OPAPolicy,
    PolicyEngineError,
    evaluate,
    get_policy,
    get_valid_entrypoints,
    reload_policy,
    set_policy_data,
    validate_entrypoint,
)
from nhx.core.files.api.v2.hf.endpoints import router as hf_router
from wasmtime import Config, Engine, Module


@pytest.fixture
def static_authz_data():
    """Load the static authorization data."""
    path = Path(__file__).parent.parent / "src/nhx/core/auth/assets/static-authz.yaml"
    with open(path) as f:
        return yaml.safe_load(f)


def test_access_key_lifecycle_routes_are_available_to_authenticated_owners(
    static_authz_data: dict[str, Any],
) -> None:
    endpoints = static_authz_data["authz"]["endpoints"]

    for action in ["suspend", "unsuspend"]:
        rule = endpoints[f"/apis/auth/v2/access-keys/{{jti}}/{action}"]["post"]
        # No RBAC permission needed (self-service), but scope still gates self-escalation.
        assert rule == {
            "direct": {"actor_perms": []},
            "delegated": {"actor_perms": [], "subject_perms": []},
            "scopes": ["auth:write", "platform:write"],
        }


@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.parametrize("has_group_grant", [False, True])
@pytest.mark.parametrize("explicit_delegation", [False, True])
def test_legacy_proxy_preserves_creator_group_authorization(
    static_authz_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    delegated: bool,
    has_group_grant: bool,
    explicit_delegation: bool,
) -> None:
    creator = AuthContext(
        principal_id="user:alice",
        principal_groups=["research"],
        principal_email="alice@example.test",
        principal_account_id="account:alice",
        principal_authz_aliases=["user:alice", "alice@example.test"],
    )
    if delegated:
        creator = AuthContext(
            principal_id="service:models",
            principal_groups=["admins"],
            principal_on_behalf_of=creator.principal_id,
            principal_on_behalf_of_groups=creator.principal_groups,
            principal_on_behalf_of_email=creator.principal_email,
            principal_on_behalf_of_account_id=creator.principal_account_id,
            principal_on_behalf_of_authz_aliases=creator.principal_authz_aliases,
        )
    with (
        patch("nemo_deployments_plugin.deployment_auth.platform_auth_enabled", return_value=True),
        patch(
            "nemo_deployments_plugin.deployment_auth.is_workload_identity_token_exchange_enabled", return_value=False
        ),
        patch("nemo_deployments_plugin.auth_proxy.platform_auth_enabled", return_value=True),
        patch("nemo_deployments_plugin.auth_proxy.get_qualified_image", return_value="nhx-api:test"),
        patch("nemo_deployments_plugin.auth_proxy._upstream_base_url", return_value="http://platform.test"),
    ):
        plan = plan_deployment_auth(
            service_identity="models",
            on_behalf_of="user:alice",
            auth_context=creator,
            workload_name="puller",
            workload_label="Model weight puller",
        )
        assert plan.error is None
        container = build_auth_proxy_container(
            DeploymentConfig(
                name="puller",
                workspace="default",
                auth_proxy_sidecar=True,
                auth_proxy_sidecar_identity=plan.auth_proxy_identity,
                auth_proxy_sidecar_on_behalf_of=plan.auth_proxy_on_behalf_of if explicit_delegation else None,
            ),
            auth_context=creator,
        )
    assert container is not None
    for env in container.env:
        assert env.value is not None
        monkeypatch.setenv(env.name, env.value)
    monkeypatch.delenv("NEMO_BASE_URL", raising=False)
    monkeypatch.delenv("NHX_WORKLOAD_IDENTITY_TOKEN_FILE", raising=False)
    _, _, _, _, _, server = workload_proxy._build_server()
    static_authz_data["authz"]["principals"] = {
        "research": {"workspaces": {"default": ["Viewer"] if has_group_grant else []}},
        "admins": {"workspaces": {"default": ["Admin"]}},
    }
    set_policy_data(static_authz_data)
    path = "/apis/files/v2/hf/api/models/default/model/revision/main"

    def authorize(request: httpx.Request) -> httpx.Response:
        result = evaluate(
            "allow",
            {"attributes": {"request": {"http": {"method": "GET", "path": path, "headers": dict(request.headers)}}}},
        )
        return httpx.Response(200 if result["allowed"] else 403)

    with respx.mock:
        route = respx.get(f"http://platform.test{path}").mock(side_effect=authorize)
        assert isinstance(server.config.app, FastAPI)
        with TestClient(server.config.app) as client:
            response = client.get(
                path,
                headers={
                    "x-nhx-principal-on-behalf-of": "user:mallory",
                    "x-nhx-principal-on-behalf-of-groups": "admins",
                    "x-nhx-subject-account-id": "account:mallory",
                    "x-nhx-subject-aliases": "user:mallory",
                },
            )
    assert response.status_code == (200 if has_group_grant else 403)
    sent = route.calls.last.request.headers
    assert sent["x-nhx-principal-id"] == "service:models"
    assert sent["x-nhx-principal-on-behalf-of"] == "user:alice"
    assert sent["x-nhx-principal-on-behalf-of-groups"] == "research"
    assert sent["x-nhx-principal-on-behalf-of-email"] == "alice@example.test"
    assert sent["x-nhx-subject-account-id"] == "account:alice"
    assert sent["x-nhx-subject-aliases"] == "user:alice,alice@example.test"


def test_git_find_files_needs_the_permission_to_create_a_fileset(static_authz_data: dict[str, Any]) -> None:
    rule = static_authz_data["authz"]["endpoints"]["/apis/files/v2/workspaces/{workspace}/git-repositories/find-files"][
        "post"
    ]
    fileset_create_rule = static_authz_data["authz"]["endpoints"]["/apis/files/v2/workspaces/{workspace}/filesets"][
        "post"
    ]
    assert rule == fileset_create_rule


@pytest.fixture
def minimal_authz_data():
    """Minimal authorization data for testing."""
    return {
        "authz": {
            "principals": {
                "test@example.com": {
                    "workspaces": {
                        "test-workspace": ["Editor"],
                        "system": ["HelixAdmin"],
                    }
                },
                "viewer@example.com": {
                    "workspaces": {
                        "test-workspace": ["Viewer"],
                    }
                },
            },
            "roles": {
                "Viewer": {"permissions": ["models.read", "datasets.read"]},
                "Editor": {"permissions": ["models.read", "models.create", "models.update", "datasets.read"]},
                "HelixAdmin": {"permissions": ["*"]},
                "ServiceSystem": {"permissions": ["*"]},
            },
            "endpoints": {
                "/apis/models/v2/workspaces/{workspace_id}/models": {
                    "get": {
                        "direct": {"actor_perms": ["models.read"]},
                        "delegated": {"actor_perms": [], "subject_perms": ["models.read"]},
                    },
                    "post": {
                        "direct": {"actor_perms": ["models.create"]},
                        "delegated": {"actor_perms": [], "subject_perms": ["models.create"]},
                    },
                },
            },
            "workspaces": {
                "public-workspace": {},
            },
        }
    }


@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.parametrize("granted_workspace", ["api", "resolve"])
@pytest.mark.parametrize(
    ("method", "suffix", "workspace"),
    [
        ("GET", "/api/models/resolve/incident", "resolve"),
        ("GET", "/api/models/resolve/incident/revision/main", "resolve"),
        ("GET", "/api/models/resolve/incident/tree/main", "resolve"),
        ("POST", "/api/models/resolve/incident/paths-info/main", "resolve"),
        ("HEAD", "/api/models/resolve/incident/revision/main", None),
        ("GET", "/api/models/resolve/incident/weights/model.bin", None),
        ("HEAD", "/api/models/resolve/incident/weights/model.bin", None),
        ("GET", "/resolve/model/resolve/main/config.json", "resolve"),
        ("HEAD", "/resolve/model/resolve/main/config.json", "resolve"),
        ("GET", "/resolve/model/resolve/main/api/models/nested.bin", "resolve"),
        ("HEAD", "/resolve/model/resolve/main/api/models/nested.bin", "resolve"),
    ],
)
def test_hf_overlapping_routes_use_the_application_workspace(
    static_authz_data: dict[str, Any],
    method: str,
    suffix: str,
    workspace: str | None,
    granted_workspace: str,
    delegated: bool,
) -> None:
    static_authz_data["authz"]["principals"] = {"reader": {"workspaces": {granted_workspace: ["Viewer"]}}}
    set_policy_data(static_authz_data)
    request = {
        "principal_id": "reader",
        "method": method,
        "path": f"/apis/files/v2/hf{suffix}",
        "scopes": ["platform:read"],
    }
    if delegated:
        request["principal_id"] = "system:serviceaccount:cluster:default"
        request["on_behalf_of_principal_id"] = "reader"

    result = evaluate("allow", request)

    assert result["allowed"] is (workspace == granted_workspace)


@pytest.mark.asyncio
async def test_encoded_hf_metadata_prefix_cannot_read_another_workspace(
    static_authz_data: dict[str, Any],
) -> None:
    static_authz_data["authz"]["principals"] = {"reader": {"workspaces": {"resolve": ["Viewer"]}}}
    set_policy_data(static_authz_data)
    decisions: list[bool] = []
    inputs: list[dict[str, Any]] = []

    def authorize(request: httpx.Request) -> httpx.Response:
        policy_input = json.loads(request.content)["input"]
        inputs.append(policy_input)
        result = evaluate("allow", policy_input)
        decisions.append(result["allowed"])
        return httpx.Response(200, json={"result": result})

    # Reaching a metadata/download handler would attempt this dependency. The
    # reserved-prefix handler must reject the full decoded path before any read.
    entity_lookup = MagicMock(side_effect=AssertionError("Encoded HF path reached a fileset read"))
    app = FastAPI()
    app.include_router(hf_router, prefix="/apis/files")
    app.dependency_overrides[get_entity_client] = entity_lookup
    config = AuthConfig(enabled=True, policy_decision_point_base_url="http://policy.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(authorize)) as pdp_client:
        app.add_middleware(AuthorizationMiddleware, service_name="files", http_client=pdp_client)
        with patch("nhx.common.auth.middleware.get_auth_config", return_value=config):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://files.test") as client:
                response = await client.get(
                    "/apis/files/v2/hf/api/models/resolve/incident/revision/main%3F/weights.bin",
                    headers={"X-NHX-Principal-Id": "reader", "X-NHX-Scopes": "platform:read"},
                )

    assert len(inputs) == 1
    assert inputs[0]["principal_id"] == "reader"
    # If path normalization is corrected later, authorization may deny first.
    # Today it can authorize truncated metadata, but routing must still reject.
    assert response.status_code == (404 if decisions[0] else 403)
    if response.status_code == 404:
        assert "regular Files API" in response.json()["detail"]
    entity_lookup.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("template", "route", "grant", "suffix", "allowed"),
    [
        ("{name}", "{name}", {"name": "public"}, "public?download=1", True),
        ("{name}", "{name}", {"name": "public"}, "public%3Fother", False),
        ("{name}", "{name}", {"name": "public?other"}, "public%3Fother", True),
        ("-/{tail:path}", "-/{tail:path}", {"tail": "public"}, "-/public?download=1", True),
        ("-/{tail:path}", "-/{tail:path}", {"tail": "public"}, "-/public%3F/private", False),
        ("-/{tail:path}", "-/{tail:path}", {"tail": "public"}, "-/public/private", False),
        ("{rest:path}", "{rest:path}", {"rest": "org/model"}, "org/model", True),
        ("{rest:path}", "{rest:path}", {"rest": ""}, "", True),
        ("{rest:path}", "{rest:path}", {"rest": "org/model"}, "org/model/", False),
        (
            "{model:path}/-/{tail:path}",
            "{model:path}/-/{tail:path}",
            {"model": "org/model", "tail": "v1/chat"},
            "org/model/-/v1/chat",
            True,
        ),
        (
            "{model:path}/-/{tail:path}",
            "{model:path}/-/{tail:path}",
            {"model": "org/model", "tail": "v1/chat"},
            "org/model/-/v2/chat",
            False,
        ),
        ("{item:int}.json", "{item:int}.json", {"item": "007"}, "007.json", True),
        ("{item:int}.json", "{item:int}.json", {"item": "007"}, "7.json", False),
        ("{item:int}.json", "{item:int}.json", {"item": "007"}, "007Xjson", False),
        ("part-{item:float}", "part-{item:float}", {"item": "1.25"}, "part-1.25", True),
        (
            "{id:uuid}",
            "{id:uuid}",
            {"id": "de305d54-75b4-431b-adb2-eb6b9e546014"},
            "de305d54-75b4-431b-adb2-eb6b9e546014",
            True,
        ),
    ],
)
async def test_restricted_path_constraints_match_fastapi_request(
    static_authz_data: dict[str, Any],
    template: str,
    route: str,
    grant: dict[str, str],
    suffix: str,
    allowed: bool,
) -> None:
    actor = "service:model-metadata"
    prefix = "/apis/fixture/v2/workspaces/{workspace}/example/"
    static_authz_data["authz"]["endpoints"][prefix + template] = {
        "get": {
            "direct": {"actor_perms": []},
            "allowed_restricted_services": [actor],
            "restricted_service_constraints": {actor: {"direct": [{"workspace": "system", **grant}]}},
        }
    }
    set_policy_data(static_authz_data)

    def authorize(request: httpx.Request) -> httpx.Response:
        decision = evaluate("allow", json.loads(request.content)["input"])
        return httpx.Response(200, json={"result": decision})

    app = FastAPI()

    @app.get(prefix + route)
    async def endpoint(request: Request) -> dict[str, str]:
        return {"path": request.scope["path"]}

    config = AuthConfig(enabled=True, policy_decision_point_base_url="http://policy.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(authorize)) as pdp_client:
        app.add_middleware(AuthorizationMiddleware, service_name="fixture", http_client=pdp_client)
        with patch("nhx.common.auth.middleware.get_auth_config", return_value=config):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://app.test") as client:
                response = await client.get(
                    prefix.replace("{workspace}", "system") + suffix,
                    headers={"X-NHX-Principal-Id": actor},
                )

    assert response.status_code == (200 if allowed else 403), response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["7", "7%0A", "7%0D", "7%0D%0A"])
async def test_decoded_line_break_cannot_skip_typed_route_deny(static_authz_data: dict[str, Any], suffix: str) -> None:
    route = "/apis/fixture/items/{id:int}"
    static_authz_data["authz"]["endpoints"][route] = {"get": {"deny": True}}
    set_policy_data(static_authz_data)

    def authorize(request: httpx.Request) -> httpx.Response:
        decision = evaluate("allow", json.loads(request.content)["input"])
        return httpx.Response(200, json={"result": decision})

    app = FastAPI()

    @app.get(route)
    async def endpoint(id: int) -> dict[str, int]:
        return {"id": id}

    config = AuthConfig(enabled=True, policy_decision_point_base_url="http://policy.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(authorize)) as pdp_client:
        app.add_middleware(AuthorizationMiddleware, service_name="fixture", http_client=pdp_client)
        with patch("nhx.common.auth.middleware.get_auth_config", return_value=config):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://app.test") as client:
                response = await client.get(
                    "/apis/fixture/items/" + suffix,
                    headers={"X-NHX-Principal-Id": "service:test"},
                )

    assert response.status_code == 403, response.text


@pytest.mark.parametrize(
    ("target", "allowed"),
    [
        ("public", True),
        ("public?download=1", True),
        ("public%3F/private", False),
        ("public/private", False),
        ("publi%63", True),
        ("public%oops", False),
    ],
)
def test_restricted_path_constraints_on_envoy_request_target(
    static_authz_data: dict[str, Any], target: str, allowed: bool
) -> None:
    actor = "service:model-metadata"
    prefix = "/apis/fixture/v2/workspaces/{workspace}/example/"
    static_authz_data["authz"]["endpoints"][prefix + "{rest:path}"] = {
        "get": {
            "direct": {"actor_perms": []},
            "allowed_restricted_services": [actor],
            "restricted_service_constraints": {actor: {"direct": [{"workspace": "system", "rest": "public"}]}},
        }
    }
    set_policy_data(static_authz_data)
    result = evaluate(
        "allow",
        {
            "attributes": {
                "request": {
                    "http": {
                        "method": "GET",
                        "path": prefix.replace("{workspace}", "system") + target,
                        "headers": {"x-nhx-principal-id": actor},
                    }
                }
            }
        },
    )
    assert result["allowed"] is allowed


@pytest.fixture(autouse=True)
def reset_policy():
    """Reset policy state between tests."""
    import nhx.core.auth.app.embedded_pdp.engine as pe

    pe._reset_policy_state_for_testing()
    yield
    pe._reset_policy_state_for_testing()


class TestEntrypointValidation:
    """Tests for entrypoint validation."""

    def test_valid_entrypoints(self):
        assert validate_entrypoint("allow")
        assert validate_entrypoint("has_permissions")
        assert validate_entrypoint("has_role")

    def test_invalid_entrypoint(self):
        assert not validate_entrypoint("invalid")
        assert not validate_entrypoint("")
        assert not validate_entrypoint("ALLOW")

    def test_get_valid_entrypoints(self):
        entrypoints = get_valid_entrypoints()
        assert "allow" in entrypoints
        assert "has_permissions" in entrypoints
        assert "has_role" in entrypoints
        assert len(entrypoints) == 3


class TestPolicyLoading:
    """Tests for policy loading."""

    def test_policy_loads(self):
        policy = get_policy()
        assert policy is not None
        assert isinstance(policy, OPAPolicy)

    def test_policy_reused_within_thread(self):
        policy1 = get_policy()
        policy2 = get_policy()
        assert policy1 is policy2

    def test_policy_runtime_is_thread_local(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        main_policy = get_policy()
        policies = Queue()
        errors = Queue()

        def load_policy_in_thread():
            try:
                policies.put(get_policy())
            except BaseException as exc:
                errors.put(exc)

        thread = Thread(target=load_policy_in_thread)
        thread.start()
        thread.join()

        assert errors.empty(), errors.get()
        worker_policy = policies.get_nowait()
        assert worker_policy is not main_policy
        assert worker_policy._owner_thread_id != main_policy._owner_thread_id

    def test_policy_runtime_rejects_cross_thread_use(self):
        policy = get_policy()
        errors = Queue()

        def evaluate_leaked_policy():
            try:
                policy.evaluate({})
            except BaseException as exc:
                errors.put(exc)

        thread = Thread(target=evaluate_leaked_policy)
        thread.start()
        thread.join()

        error = errors.get_nowait()
        assert isinstance(error, RuntimeError)
        assert "OPAPolicy used from a different thread" in str(error)

    def test_policy_load_forwards_auto_build_config(self, monkeypatch: pytest.MonkeyPatch):
        import nhx.core.auth.app.embedded_pdp.engine as pe
        from nhx.common.config import Configuration
        from nhx.core.auth.config import AuthServiceConfig

        calls: list[bool] = []

        class FakePolicy:
            def __init__(self, *_args, **_kwargs):
                pass

            def set_data(self, _data):
                pass

        monkeypatch.setattr(
            pe,
            "ensure_embedded_policy_wasm",
            lambda *, auto_build: calls.append(auto_build) or Path("/tmp/policy.wasm"),
        )
        monkeypatch.setattr(pe, "OPAPolicy", FakePolicy)
        Configuration.set_override(AuthServiceConfig(embedded_pdp_auto_build_wasm=False))
        try:
            pe.get_policy()
        finally:
            Configuration.clear_override(AuthServiceConfig)

        assert calls == [False]

    def test_reload_policy(self):
        policy1 = get_policy()
        reload_policy()
        policy2 = get_policy()
        assert policy1 is not policy2


class TestAllowEntrypoint:
    """Tests for the 'allow' entrypoint."""

    def test_health_live_endpoint_always_allowed(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate("allow", {"path": "/health/live", "method": "GET"})
        assert result["allowed"] is True

    def test_health_ready_endpoint_always_allowed(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate("allow", {"path": "/health/ready", "method": "GET"})
        assert result["allowed"] is True

    def test_status_endpoint_always_allowed(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate("allow", {"path": "/status", "method": "GET"})
        assert result["allowed"] is True

    def test_metrics_endpoint_always_allowed(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate("allow", {"path": "/metrics", "method": "GET"})
        assert result["allowed"] is True

    def test_unauthenticated_request_denied(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "allow",
            {
                "path": "/apis/models/v2/workspaces/test-workspace/models",
                "method": "GET",
            },
        )
        assert result["allowed"] is False

    def test_authenticated_user_with_permission(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "test@example.com",
                "path": "/apis/models/v2/workspaces/test-workspace/models",
                "method": "GET",
            },
        )
        assert result["allowed"] is True

    def test_service_principal_bypass(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "service:test-service",
                "path": "/apis/models/v2/workspaces/any-workspace/models",
                "method": "POST",
            },
        )
        assert result["allowed"] is True

    def test_platform_admin_bypass(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "test@example.com",  # Has HelixAdmin in system workspace
                "path": "/apis/models/v2/workspaces/any-workspace/anything",
                "method": "DELETE",
            },
        )
        assert result["allowed"] is True


class TestHasPermissionsEntrypoint:
    """Tests for the 'has_permissions' entrypoint."""

    def test_user_has_permission(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "has_permissions",
            {
                "principal_id": "test@example.com",
                "workspace": "test-workspace",
                "permissions": ["models.read"],
            },
        )
        assert result["allowed"] is True

    def test_user_lacks_permission(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "has_permissions",
            {
                "principal_id": "viewer@example.com",
                "workspace": "test-workspace",
                "permissions": ["models.create"],
            },
        )
        assert result["allowed"] is False

    def test_service_principal_bypass(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "has_permissions",
            {
                "principal_id": "service:any-service",
                "workspace": "test-workspace",
                "permissions": ["anything"],
            },
        )
        assert result["allowed"] is True

    def test_unknown_user(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "has_permissions",
            {
                "principal_id": "unknown@example.com",
                "workspace": "test-workspace",
                "permissions": ["models.read"],
            },
        )
        assert result["allowed"] is False


class TestHasRoleEntrypoint:
    """Tests for the 'has_role' entrypoint."""

    def test_user_has_role(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "has_role",
            {
                "principal_id": "test@example.com",
                "workspace": "test-workspace",
                "role": "Editor",
            },
        )
        assert result["has_role"] is True

    def test_user_lacks_role(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "has_role",
            {
                "principal_id": "viewer@example.com",
                "workspace": "test-workspace",
                "role": "Editor",
            },
        )
        assert result["has_role"] is False

    def test_unknown_user(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "has_role",
            {
                "principal_id": "unknown@example.com",
                "workspace": "test-workspace",
                "role": "Viewer",
            },
        )
        assert result["has_role"] is False


class TestInvalidEntrypoint:
    """Tests for invalid entrypoint handling."""

    def test_invalid_entrypoint_raises(self, minimal_authz_data):
        set_policy_data(minimal_authz_data)
        with pytest.raises(PolicyEngineError) as exc_info:
            evaluate("invalid", {})
        assert "Invalid entrypoint" in str(exc_info.value)


class TestResourceLimits:
    """Tests for fuel and memory limits."""

    def test_fuel_exhaustion_raises_policy_error(self, minimal_authz_data):
        """Verify that an absurdly low fuel limit triggers PolicyEngineError."""
        import nhx.core.auth.app.embedded_pdp.engine as pe
        from nhx.common.config import Configuration
        from nhx.core.auth.config import AuthServiceConfig

        Configuration.set_override(AuthServiceConfig(embedded_pdp_cpu_limit=0, embedded_pdp_memory_limit_mb=32))
        try:
            pe.reload_policy()
            set_policy_data(minimal_authz_data)

            with pytest.raises(PolicyEngineError, match="exceeded fuel limit"):
                evaluate(
                    "allow",
                    {
                        "principal_id": "test@example.com",
                        "path": "/apis/models/v2/workspaces/test-workspace/models",
                        "method": "GET",
                    },
                )
        finally:
            Configuration.clear_override(AuthServiceConfig)
            pe._reset_policy_state_for_testing()

    def test_default_fuel_allows_normal_evaluation(self, minimal_authz_data):
        """Verify that the default fuel limit is sufficient for normal evaluations."""
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "test@example.com",
                "path": "/apis/models/v2/workspaces/test-workspace/models",
                "method": "GET",
            },
        )
        assert result["allowed"] is True

    def test_memory_limit_applied(self):
        """Verify that memory limits are set on the WASM store."""
        path = Path(__file__).parent.parent / "src/nhx/core/auth/assets/policy.wasm"
        policy = OPAPolicy(str(path), fuel_limit=100_000_000, memory_limit_mb=16)
        assert policy.store is not None
        assert policy.fuel_limit == 100_000_000

    def test_custom_fuel_limit(self, minimal_authz_data):
        """Verify that a custom fuel limit works when sufficient."""
        import nhx.core.auth.app.embedded_pdp.engine as pe
        from nhx.common.config import Configuration
        from nhx.core.auth.config import AuthServiceConfig

        Configuration.set_override(AuthServiceConfig(embedded_pdp_cpu_limit=50, embedded_pdp_memory_limit_mb=32))
        try:
            pe.reload_policy()
            set_policy_data(minimal_authz_data)

            result = evaluate(
                "allow",
                {
                    "principal_id": "test@example.com",
                    "path": "/apis/models/v2/workspaces/test-workspace/models",
                    "method": "GET",
                },
            )
        finally:
            Configuration.clear_override(AuthServiceConfig)
            pe._reset_policy_state_for_testing()
        assert result["allowed"] is True


class TestDefaultDenyWithoutData:
    """Tests that the PDP denies all requests when policy data is not loaded."""

    AUTHENTICATED_REQUEST = {
        "principal_id": "user@example.com",
        "path": "/apis/models/v2/workspaces/test-workspace/models",
        "method": "GET",
    }

    def test_evaluate_without_set_data_raises(self):
        """OPAPolicy.evaluate() must raise when set_data() was never called."""
        path = Path(__file__).parent.parent / "src/nhx/core/auth/assets/policy.wasm"
        policy = OPAPolicy(str(path))
        with pytest.raises(PolicyEngineError, match="Policy data not loaded"):
            policy.evaluate(self.AUTHENTICATED_REQUEST)

    def test_module_evaluate_without_data_raises(self):
        """Module-level evaluate() must raise when no policy data is set."""
        with pytest.raises(PolicyEngineError, match="Policy data not loaded"):
            evaluate("allow", self.AUTHENTICATED_REQUEST)

    def test_empty_endpoints_denies_authenticated_get(self):
        """Authenticated GET is denied when endpoints dict is empty."""
        set_policy_data({"authz": {"endpoints": {}, "principals": {}, "roles": {}}})
        result = evaluate("allow", self.AUTHENTICATED_REQUEST)
        assert result["allowed"] is False

    def test_empty_endpoints_denies_authenticated_post(self):
        """Authenticated POST is denied when endpoints dict is empty."""
        set_policy_data({"authz": {"endpoints": {}, "principals": {}, "roles": {}}})
        result = evaluate(
            "allow",
            {
                "principal_id": "user@example.com",
                "path": "/apis/models/v2/workspaces/test-workspace/models",
                "method": "POST",
            },
        )
        assert result["allowed"] is False

    def test_empty_endpoints_denies_service_principal(self):
        """Service principals are denied when endpoints dict is empty."""
        set_policy_data({"authz": {"endpoints": {}, "principals": {}, "roles": {}}})
        result = evaluate(
            "allow",
            {
                "principal_id": "service:entity-store",
                "path": "/apis/models/v2/workspaces/test-workspace/models",
                "method": "GET",
            },
        )
        assert result["allowed"] is False

    def test_empty_endpoints_denies_platform_admin(self):
        """Platform admins are denied when endpoints dict is empty."""
        set_policy_data(
            {
                "authz": {
                    "endpoints": {},
                    "principals": {"admin@example.com": {"workspaces": {"system": ["HelixAdmin"]}}},
                    "roles": {"HelixAdmin": {"permissions": ["*"]}},
                }
            }
        )
        result = evaluate(
            "allow",
            {
                "principal_id": "admin@example.com",
                "path": "/apis/models/v2/workspaces/test-workspace/models",
                "method": "GET",
            },
        )
        assert result["allowed"] is False

    def test_health_endpoints_allowed_with_empty_endpoints(self):
        """Health endpoints remain accessible even with empty endpoint data."""
        set_policy_data({"authz": {"endpoints": {}, "principals": {}, "roles": {}}})
        for health_path in ["/health/live", "/health/ready", "/status", "/metrics"]:
            result = evaluate("allow", {"path": health_path, "method": "GET"})
            assert result["allowed"] is True, f"{health_path} should be allowed"

    def test_normal_operation_after_data_loaded(self, minimal_authz_data):
        """Normal authorization works correctly once data is loaded."""
        set_policy_data(minimal_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "test@example.com",
                "path": "/apis/models/v2/workspaces/test-workspace/models",
                "method": "GET",
            },
        )
        assert result["allowed"] is True


class TestWithStaticAuthzData:
    """Tests using the full static authorization data."""

    def test_loads_full_data(self, static_authz_data):
        set_policy_data(static_authz_data)
        result = evaluate("allow", {"path": "/health/live", "method": "GET"})
        assert result["allowed"] is True

    @pytest.mark.parametrize(
        ("method", "scopes", "expected"),
        [
            ("GET", [], False),
            ("GET", ["openid", "profile"], False),
            ("GET", ["platform:read"], True),
            ("DELETE", ["platform:read"], False),
            ("DELETE", ["platform:write"], True),
        ],
    )
    def test_direct_oidc_access_requires_a_granted_api_scope(self, static_authz_data, method, scopes, expected):
        static_authz_data["authz"]["principals"] = {"admin@test.com": {"workspaces": {"system": ["HelixAdmin"]}}}
        set_policy_data(static_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "admin@test.com",
                "path": "/apis/entities/v2/workspaces/my-ws",
                "method": method,
                "require_api_scope": True,
                "scopes": scopes,
            },
        )
        assert result["allowed"] is expected

    def test_viewer_role_has_permissions(self, static_authz_data):
        # Add a test principal with Viewer role
        static_authz_data["authz"]["principals"] = {"viewer@test.com": {"workspaces": {"my-ws": ["Viewer"]}}}
        set_policy_data(static_authz_data)

        result = evaluate(
            "has_permissions",
            {
                "principal_id": "viewer@test.com",
                "workspace": "my-ws",
                "permissions": ["models.read"],
            },
        )
        assert result["allowed"] is True

    def test_job_runner_can_upload_otlp_logs_without_editor(self, static_authz_data):
        static_authz_data["authz"]["principals"] = {
            "viewer@test.com": {"workspaces": {"my-ws": ["Viewer"]}},
            "editor@test.com": {"workspaces": {"my-ws": ["Editor"]}},
            "job-runner@test.com": {"workspaces": {"my-ws": ["Viewer", "JobRunner"]}},
        }
        set_policy_data(static_authz_data)

        path = "/apis/files/v2/workspaces/my-ws/filesets/job-fileset-test/otlp/v1/logs"
        viewer_result = evaluate(
            "allow",
            {
                "principal_id": "viewer@test.com",
                "method": "POST",
                "path": path,
            },
        )
        editor_result = evaluate(
            "allow",
            {
                "principal_id": "editor@test.com",
                "method": "POST",
                "path": path,
            },
        )
        job_runner_result = evaluate(
            "allow",
            {
                "principal_id": "job-runner@test.com",
                "method": "POST",
                "path": path,
            },
        )

        assert viewer_result["allowed"] is False
        assert editor_result["allowed"] is False
        assert job_runner_result["allowed"] is True

    def test_job_runner_otlp_logs_allow_identity_only_workload_scopes(self, static_authz_data):
        static_authz_data["authz"]["principals"] = {
            "nemo-workloads": {"workspaces": {"my-ws": ["Viewer", "JobRunner"]}},
        }
        set_policy_data(static_authz_data)

        result = evaluate(
            "allow",
            {
                "principal_id": "nemo-workloads",
                "method": "POST",
                "path": "/apis/files/v2/workspaces/my-ws/filesets/job-fileset-test/otlp/v1/logs",
                "scopes": ["openid", "email", "groups"],
            },
        )

        assert result["allowed"] is True

    def test_job_runner_otlp_logs_endpoint_is_not_file_scope_gated(self, static_authz_data):
        post_config = static_authz_data["authz"]["endpoints"][
            "/apis/files/v2/workspaces/{workspace}/filesets/{name}/otlp/v1/logs"
        ]["post"]

        assert post_config == {
            "direct": {"actor_perms": ["jobs.logs.create"]},
            "delegated": {"actor_perms": ["jobs.logs.create"], "subject_perms": []},
            "scopes": [],
        }


class TestIntakeAuthorization:
    """Verify active Intake endpoints are workspace-scoped in static authz data."""

    def _setup_principals(self, static_authz_data):
        static_authz_data["authz"]["principals"] = {
            "viewer@test.com": {"workspaces": {"my-ws": ["Viewer"]}},
            "editor@test.com": {"workspaces": {"my-ws": ["Editor"]}},
            "admin@test.com": {"workspaces": {"my-ws": ["Admin"]}},
            "platform-admin@test.com": {"workspaces": {"system": ["HelixAdmin"]}},
        }
        static_authz_data["authz"]["workspaces"] = {"my-ws": {}, "other-ws": {}}
        set_policy_data(static_authz_data)

    def test_viewer_can_list_spans_in_workspace(self, static_authz_data):
        self._setup_principals(static_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "viewer@test.com",
                "method": "GET",
                "path": "/apis/intake/v2/workspaces/my-ws/spans",
            },
        )
        assert result["allowed"] is True

    def test_viewer_cannot_create_annotations(self, static_authz_data):
        self._setup_principals(static_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "viewer@test.com",
                "method": "POST",
                "path": "/apis/intake/v2/workspaces/my-ws/annotations",
            },
        )
        assert result["allowed"] is False

    def test_editor_can_create_annotations(self, static_authz_data):
        self._setup_principals(static_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "editor@test.com",
                "method": "POST",
                "path": "/apis/intake/v2/workspaces/my-ws/annotations",
            },
        )
        assert result["allowed"] is True

    def test_viewer_cannot_read_other_workspace(self, static_authz_data):
        self._setup_principals(static_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "viewer@test.com",
                "method": "GET",
                "path": "/apis/intake/v2/workspaces/other-ws/spans",
            },
        )
        assert result["allowed"] is False

    def test_ingest_is_write_scoped(self, static_authz_data):
        self._setup_principals(static_authz_data)
        write_scoped = evaluate(
            "allow",
            {
                "principal_id": "editor@test.com",
                "method": "POST",
                "path": "/apis/intake/v2/workspaces/my-ws/ingest/chat-completions",
                "scopes": ["intake:write"],
            },
        )
        assert write_scoped["allowed"] is True

        read_scoped = evaluate(
            "allow",
            {
                "principal_id": "editor@test.com",
                "method": "POST",
                "path": "/apis/intake/v2/workspaces/my-ws/ingest/chat-completions",
                "scopes": ["intake:read"],
            },
        )
        assert read_scoped["allowed"] is False

    @pytest.mark.parametrize(
        ("principal", "allowed"),
        [
            ("viewer@test.com", False),
            ("editor@test.com", False),
            ("admin@test.com", True),
            ("platform-admin@test.com", True),
        ],
    )
    def test_session_delete_requires_admin(self, static_authz_data, principal, allowed):
        self._setup_principals(static_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": principal,
                "method": "DELETE",
                "path": "/apis/intake/v2/workspaces/my-ws/sessions/target",
                "scopes": ["intake:write"],
            },
        )
        assert result["allowed"] is allowed

    @pytest.mark.parametrize("principal", ["admin@test.com", "platform-admin@test.com"])
    @pytest.mark.parametrize(
        ("scope", "allowed"),
        [
            ("intake:write", True),
            ("platform:write", True),
            ("intake:read", False),
            ("platform:read", False),
            ("jobs:write", False),
        ],
    )
    def test_session_delete_requires_write_scope(self, static_authz_data, principal, scope, allowed):
        self._setup_principals(static_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": principal,
                "method": "DELETE",
                "path": "/apis/intake/v2/workspaces/my-ws/sessions/target",
                "scopes": [scope],
            },
        )
        assert result["allowed"] is allowed

    def test_workspace_admin_cannot_delete_other_workspace_telemetry(self, static_authz_data):
        self._setup_principals(static_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "admin@test.com",
                "method": "DELETE",
                "path": "/apis/intake/v2/workspaces/other-ws/sessions/target",
                "scopes": ["intake:write"],
            },
        )
        assert result["allowed"] is False

    def test_platform_admin_can_delete_telemetry_across_workspaces(self, static_authz_data):
        self._setup_principals(static_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "platform-admin@test.com",
                "method": "DELETE",
                "path": "/apis/intake/v2/workspaces/other-ws/sessions/target",
            },
        )
        assert result["allowed"] is True


class TestGenericEntitiesApiBlocked:
    """Verify that Viewer/Editor roles cannot access the generic Entities API.

    The entities.* permissions are intentionally not assigned to any role,
    so only HelixAdmin and service principals can access these endpoints.
    """

    # /apis/entities/v2/entities/{id} is excluded because it has no workspace segment,
    # so the cross-workspace GET rule allows any authenticated user (tracked in #3992).
    ENTITY_ENDPOINTS: ClassVar[list[tuple[str, str, str]]] = [
        ("GET", "/apis/entities/v2/workspaces/my-ws/entities/evaluation_config", "evaluation_config"),
        ("POST", "/apis/entities/v2/workspaces/my-ws/entities/evaluation_config", "evaluation_config"),
        ("GET", "/apis/entities/v2/workspaces/my-ws/entities/guardrail_config/cfg-1", "guardrail_config"),
        ("PUT", "/apis/entities/v2/workspaces/my-ws/entities/role_binding/rb-1", "role_binding"),
        ("DELETE", "/apis/entities/v2/workspaces/my-ws/entities/evaluation_config/eval-1", "evaluation_config"),
    ]

    def _setup_principals(self, static_authz_data, principals):
        static_authz_data["authz"]["principals"] = principals
        set_policy_data(static_authz_data)

    @pytest.mark.parametrize("method,path,entity_type", ENTITY_ENDPOINTS)
    def test_viewer_denied(self, static_authz_data, method, path, entity_type):
        self._setup_principals(
            static_authz_data,
            {
                "viewer@test.com": {"workspaces": {"my-ws": ["Viewer"]}},
            },
        )
        result = evaluate(
            "allow",
            {
                "principal_id": "viewer@test.com",
                "method": method,
                "path": path,
                "target": {"service": "entities", "entity_type": entity_type},
            },
        )
        assert result["allowed"] is False, f"Viewer should be denied {method} {path}"

    @pytest.mark.parametrize("method,path,entity_type", ENTITY_ENDPOINTS)
    def test_editor_denied(self, static_authz_data, method, path, entity_type):
        self._setup_principals(
            static_authz_data,
            {
                "editor@test.com": {"workspaces": {"my-ws": ["Editor"]}},
            },
        )
        result = evaluate(
            "allow",
            {
                "principal_id": "editor@test.com",
                "method": method,
                "path": path,
                "target": {"service": "entities", "entity_type": entity_type},
            },
        )
        assert result["allowed"] is False, f"Editor should be denied {method} {path}"

    @pytest.mark.parametrize("method,path,entity_type", ENTITY_ENDPOINTS)
    def test_admin_allowed(self, static_authz_data, method, path, entity_type):
        self._setup_principals(
            static_authz_data,
            {
                "admin@test.com": {"workspaces": {"system": ["HelixAdmin"]}},
            },
        )
        result = evaluate(
            "allow",
            {
                "principal_id": "admin@test.com",
                "method": method,
                "path": path,
                "target": {"service": "entities", "entity_type": entity_type},
            },
        )
        assert result["allowed"] is True, f"HelixAdmin should be allowed {method} {path}"

    @pytest.mark.parametrize("method,path,entity_type", ENTITY_ENDPOINTS)
    def test_service_principal_allowed(self, static_authz_data, method, path, entity_type):
        set_policy_data(static_authz_data)
        result = evaluate(
            "allow",
            {
                "principal_id": "service:evaluator",
                "method": method,
                "path": path,
                "target": {"service": "entities", "entity_type": entity_type},
            },
        )
        assert result["allowed"] is True, f"Service principal should be allowed {method} {path}"

    def test_viewer_can_still_list_workspaces(self, static_authz_data):
        """Non-entity endpoints under /apis/entities/ are unaffected."""
        # Listing workspaces is a no-{workspace} GET, so its permission is checked in the
        # system workspace. A viewer holds workspaces.list there via a system binding (on a
        # real platform that's the seeded wildcard Viewer@system).
        self._setup_principals(
            static_authz_data,
            {
                "viewer@test.com": {"workspaces": {"my-ws": ["Viewer"], "system": ["Viewer"]}},
            },
        )
        result = evaluate(
            "allow", {"principal_id": "viewer@test.com", "method": "GET", "path": "/apis/entities/v2/workspaces"}
        )
        assert result["allowed"] is True

    def test_viewer_can_still_read_workspace(self, static_authz_data):
        """Non-entity endpoints under /apis/entities/ are unaffected."""
        self._setup_principals(
            static_authz_data,
            {
                "viewer@test.com": {"workspaces": {"my-ws": ["Viewer"]}},
            },
        )
        result = evaluate(
            "allow", {"principal_id": "viewer@test.com", "method": "GET", "path": "/apis/entities/v2/workspaces/my-ws"}
        )
        assert result["allowed"] is True

    def test_workspace_create_uses_system_scoped_permission(self, static_authz_data):
        static_authz_data["authz"]["principals"] = {
            "*": {"workspaces": {"system": ["WorkspaceCreator"]}},
            "admin@test.com": {"workspaces": {"system": ["HelixAdmin"]}},
            "group:ml-leads": {"workspaces": {"system": ["WorkspaceCreator"]}},
        }
        set_policy_data(static_authz_data)

        wildcard_allowed = evaluate(
            "allow",
            {
                "principal_id": "plain-user@test.com",
                "method": "POST",
                "path": "/apis/entities/v2/workspaces",
                "scopes": ["entities:write", "platform:write"],
            },
        )
        assert wildcard_allowed["allowed"] is True

        static_authz_data["authz"]["principals"] = {
            "admin@test.com": {"workspaces": {"system": ["HelixAdmin"]}},
            "group:ml-leads": {"workspaces": {"system": ["WorkspaceCreator"]}},
        }
        set_policy_data(static_authz_data)

        plain_denied = evaluate(
            "allow",
            {
                "principal_id": "plain-user@test.com",
                "method": "POST",
                "path": "/apis/entities/v2/workspaces",
                "scopes": ["entities:write", "platform:write"],
            },
        )
        group_allowed = evaluate(
            "allow",
            {
                "principal_id": "lead-user@test.com",
                "principal_groups": ["group:ml-leads"],
                "method": "POST",
                "path": "/apis/entities/v2/workspaces",
                "scopes": ["entities:write", "platform:write"],
            },
        )

        assert plain_denied["allowed"] is False
        assert group_allowed["allowed"] is True

    def test_workspace_deletion_status_is_system_scoped(self, static_authz_data):
        path = "/apis/entities/v2/workspace-deletions/team-a"
        static_authz_data["authz"]["principals"] = {
            "creator@test.com": {"workspaces": {"system": ["WorkspaceCreator"]}},
            "plain-user@test.com": {"workspaces": {"system": ["Viewer"]}},
            "admin@test.com": {"workspaces": {"system": ["HelixAdmin"]}},
        }
        set_policy_data(static_authz_data)

        creator = evaluate(
            "allow",
            {
                "principal_id": "creator@test.com",
                "method": "GET",
                "path": path,
                "scopes": ["entities:read", "platform:read"],
            },
        )
        plain = evaluate(
            "allow",
            {
                "principal_id": "plain-user@test.com",
                "method": "GET",
                "path": path,
                "scopes": ["entities:read", "platform:read"],
            },
        )
        admin = evaluate(
            "allow",
            {
                "principal_id": "admin@test.com",
                "method": "GET",
                "path": path,
                "scopes": ["entities:read", "platform:read"],
            },
        )
        posted = evaluate(
            "allow",
            {
                "principal_id": "creator@test.com",
                "method": "POST",
                "path": path,
                "scopes": ["entities:write", "platform:write"],
            },
        )

        assert creator["allowed"] is True
        assert plain["allowed"] is False
        assert admin["allowed"] is True
        assert posted["allowed"] is False


class TestPerAreaScopes:
    """Validate that every endpoint in static-authz.yaml has per-area scopes.

    Each endpoint should have both an area-specific scope (e.g. models:read)
    and the corresponding platform catch-all scope (platform:read/platform:write),
    unless the endpoint has intentionally empty scopes (e.g. workspace creation).
    """

    # Map URL prefix to expected scope area
    AREA_MAP: ClassVar[dict[str, str]] = {
        "/apis/audit/": "audit",
        "/apis/auth/": "auth",
        "/apis/data-designer/": "data-designer",
        "/apis/entities/": "entities",
        "/apis/files/": "files",
        "/apis/guardrails/": "guardrails",
        "/apis/inference-gateway/": "inference",
        "/apis/intake/": "intake",
        "/apis/jobs/": "jobs",
        "/apis/models/": "models",
        "/apis/safe-synthesizer/": "safe-synthesizer",
        "/apis/secrets/": "secrets",
        "/apis/studio/": "studio",
    }

    READ_METHODS: ClassVar[set[str]] = {"get", "head"}
    WRITE_METHODS: ClassVar[set[str]] = {"post", "put", "patch", "delete"}

    # POST endpoints that are semantically read operations (e.g. query endpoints).
    # These correctly use :read scopes despite being POST methods.
    READ_POST_ENDPOINTS: ClassVar[set[str]] = {
        "/apis/files/v2/hf/api/models/{workspace}/{name}/paths-info/{revision}",
        "/apis/files/v2/workspaces/{workspace}/filesets/{name}/otlp/v1/logs/query",
    }

    def _get_area(self, endpoint_path: str) -> str:
        for prefix, area in self.AREA_MAP.items():
            if endpoint_path.startswith(prefix):
                return area
        return ""

    def _expected_scope_type(self, method: str, path: str) -> str:
        """Determine whether an endpoint is a read or write operation.

        Most methods map directly: GET/HEAD → read, POST/PUT/PATCH/DELETE → write.
        Some POST endpoints are semantically reads (e.g. query endpoints).
        """
        method_lower = method.lower()
        if method_lower in self.READ_METHODS:
            return "read"
        if method_lower == "post" and path in self.READ_POST_ENDPOINTS:
            return "read"
        if method_lower in self.WRITE_METHODS:
            return "write"
        return ""

    def test_all_endpoints_have_area_scope(self, static_authz_data):
        """Every endpoint with non-empty scopes must include the area-specific scope."""
        endpoints = static_authz_data["authz"]["endpoints"]
        missing = []

        for path, methods in endpoints.items():
            area = self._get_area(path)
            assert area, f"No area mapping for endpoint: {path}"

            for method, config in methods.items():
                scopes = config.get("scopes", [])
                if not scopes:
                    continue

                scope_type = self._expected_scope_type(method, path)
                if not scope_type:
                    continue

                expected_area_scope = f"{area}:{scope_type}"
                if expected_area_scope not in scopes:
                    missing.append(f"{method.upper()} {path} missing {expected_area_scope}")

        assert not missing, "Endpoints missing per-area scopes:\n" + "\n".join(missing)

    def test_all_endpoints_have_platform_scope(self, static_authz_data):
        """Every endpoint with non-empty scopes must include a platform:* catch-all scope."""
        endpoints = static_authz_data["authz"]["endpoints"]
        missing = []

        for path, methods in endpoints.items():
            for method, config in methods.items():
                scopes = config.get("scopes", [])
                if not scopes:
                    continue

                scope_type = self._expected_scope_type(method, path)
                if not scope_type:
                    continue

                expected = f"platform:{scope_type}"
                if expected not in scopes:
                    missing.append(f"{method.upper()} {path} missing {expected}")

        assert not missing, "Endpoints missing platform scope:\n" + "\n".join(missing)

    def test_scope_read_write_consistency(self, static_authz_data):
        """GET/HEAD should have :read scopes, mutation methods should have :write scopes."""
        endpoints = static_authz_data["authz"]["endpoints"]
        inconsistent = []

        for path, methods in endpoints.items():
            for method, config in methods.items():
                scopes = config.get("scopes", [])
                if not scopes:
                    continue

                method_lower = method.lower()
                platform_scopes = [s for s in scopes if ":" in s]

                # Some POST endpoints are semantically reads (e.g. query endpoints)
                is_semantic_read = method_lower == "post" and path in self.READ_POST_ENDPOINTS

                if method_lower in self.READ_METHODS or is_semantic_read:
                    for scope in platform_scopes:
                        if scope.endswith(":write"):
                            inconsistent.append(f"{method.upper()} {path} has write scope: {scope}")
                elif method_lower in self.WRITE_METHODS:
                    for scope in platform_scopes:
                        if scope.endswith(":read"):
                            inconsistent.append(f"{method.upper()} {path} has read scope: {scope}")

        assert not inconsistent, "Inconsistent read/write scopes:\n" + "\n".join(inconsistent)

    def test_workspace_creation_requires_write_scopes_and_permission(self, static_authz_data):
        """POST /apis/entities/v2/workspaces should participate in normal write-scope RBAC."""
        ws_endpoint = static_authz_data["authz"]["endpoints"].get("/apis/entities/v2/workspaces", {})
        post_config = ws_endpoint.get("post", {})
        assert post_config.get("scopes") == ["entities:write", "platform:write"]
        assert post_config["direct"]["actor_perms"] == ["workspaces.create"]
        assert post_config["delegated"] == {"actor_perms": [], "subject_perms": ["workspaces.create"]}

    def test_audit_workspace_endpoints_have_audit_scopes(self, static_authz_data):
        """All workspace-scoped audit endpoints should have audit:read/audit:write scopes."""
        endpoints = static_authz_data["authz"]["endpoints"]
        missing = []

        for path, methods in endpoints.items():
            if not path.startswith("/apis/audit/v2/workspaces/"):
                continue
            for method, config in methods.items():
                scopes = config.get("scopes", [])
                has_audit = any(s.startswith("audit:") for s in scopes)
                if not has_audit:
                    missing.append(f"{method.upper()} {path}")

        assert not missing, "Workspace audit endpoints missing audit:* scope:\n" + "\n".join(missing)


class TestWasmNativeBuiltins:
    """The embedded engine stubs host-provided builtins (env::opa_builtin*) to return 0.

    Any rego that calls an SDK-dependent builtin (sprintf, glob.match, ...) therefore
    silently evaluates to undefined in production: allow rules fail closed, but DENY
    rules fail OPEN — and ``opa test`` cannot catch it because the Go evaluator
    implements every builtin. These tests pin the policy to wasm-native builtins only.
    """

    def test_policy_wasm_requires_no_host_builtins(self):
        """The compiled policy must not depend on any host-provided builtin."""
        policy = get_policy()
        required = policy._read_json(policy.exports["builtins"](policy.store))
        assert required == {}, (
            f"policy.wasm requires host builtins {list(required)} which the embedded "
            "engine stubs out — rewrite the policy using wasm-native builtins only "
            "(a deny rule depending on a stubbed builtin silently never fires)."
        )

    def test_namespace_fence_denies_subpaths_in_wasm(self, static_authz_data):
        """Regression: the fence's subpath arm was written with sprintf and never fired in WASM."""
        static_authz_data["authz"].setdefault("config", {})["denied_plugin_prefixes"] = ["/apis/brokenplugin"]
        set_policy_data(static_authz_data)
        cases = [
            ("/apis/brokenplugin/sub/route", False),  # subpath fenced (the bug: this was allowed)
            ("/apis/brokenplugin", False),  # bare prefix fenced
            ("/apis/brokenplugin-extra/x", True),  # sibling prefix not collaterally fenced
        ]
        for path, expect in cases:
            result = evaluate("allow", {"principal_id": "service:probe", "method": "GET", "path": path})
            assert result["allowed"] is expect, f"GET {path} as service:probe: expected allowed={expect}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "method", "path", "allowed"),
    [
        ("evaluator:read", "GET", "/apis/evals/v2/workspaces/source/tasks/task", True),
        ("evaluator:write", "GET", "/apis/evals/v2/workspaces/source/tasks/task", False),
        ("evaluator:read", "GET", "/apis/evals/v2/workspaces/inaccessible/tasks/task", False),
        ("evaluator:write", "GET", "/apis/evals/v2/workspaces/inaccessible/tasks/task", False),
        ("evaluator:write", "POST", "/apis/jobs/v2/workspaces/source/jobs", False),
        ("evaluator:write jobs:write", "POST", "/apis/files/v2/workspaces/source/filesets", False),
    ],
)
async def test_request_authorizer_preserves_caller_access(static_authz_data, scope, method, path, allowed):
    """Exercise the injected authorizer against real policy, not a canned 403 response."""
    from fastapi import HTTPException
    from nhx.common.auth.client import AuthClient
    from nhx.common.auth.dependencies import auth_client_context, get_request_authorizer
    from nhx.common.auth.models import Principal
    from nhx.common.config import AuthConfig
    from starlette.requests import Request

    data = static_authz_data["authz"]
    data["principals"] = {"member@test.com": {"workspaces": {"source": ["TaskReader"]}}}
    data["roles"]["TaskReader"] = {"permissions": ["evaluator.tasks.read"]}
    data["endpoints"]["/apis/evals/v2/workspaces/{workspace}/tasks/{name}"] = {
        "get": {
            "direct": {"actor_perms": ["evaluator.tasks.read"]},
            "delegated": {"actor_perms": [], "subject_perms": ["evaluator.tasks.read"]},
            "scopes": ["evaluator:read", "platform:read"],
        }
    }
    set_policy_data(static_authz_data)

    def decide(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": evaluate("allow", json.loads(request.content)["input"])})

    async with httpx.AsyncClient(transport=httpx.MockTransport(decide)) as http_client:
        client = AuthClient(
            principal=Principal(id="member@test.com"),
            config=AuthConfig(enabled=True, policy_decision_point_base_url="http://pdp"),
            scopes=tuple(scope.split()),
            http_client=http_client,
        )
        token = auth_client_context.set(client)
        try:
            request = Request({"type": "http", "headers": []})
            check = get_request_authorizer(request)
            if allowed:
                await check(method, path)
            else:
                with pytest.raises(HTTPException) as denied:
                    await check(method, path)
                assert denied.value.status_code == 403
                assert denied.value.detail == f"Access denied for {method} {path}"
        finally:
            auth_client_context.reset(token)


def test_policy_snapshot_rejects_shorthand_before_publication() -> None:
    with pytest.raises(ValueError, match="shorthand"):
        set_policy_data({"authz": {"endpoints": {"/api/x": {"get": {"permissions": []}}}}})


@pytest.mark.asyncio
@pytest.mark.parametrize("preloaded", [False, True])
async def test_policy_reload_only_publishes_complete_document(static_authz_data, monkeypatch, preloaded):
    """Neither cold nor warm reload publishes incomplete static bootstrap data."""
    import nhx.core.auth.app.embedded_pdp.data as pdp_data

    full = {**static_authz_data, "authz": {**static_authz_data["authz"], "principals": {"admin@example.com": {}}}}

    async def read():
        return []

    async def build(*, role_bindings):
        assert role_bindings == []
        return full

    applied: list[bool] = []

    def record(data):
        applied.append(bool(data["authz"].get("principals")))
        set_policy_data(data)

    if preloaded:
        set_policy_data(full)
    monkeypatch.setattr(pdp_data, "_read_role_bindings", read)
    monkeypatch.setattr(pdp_data, "build_authorization_data", build)
    monkeypatch.setattr(pdp_data, "set_policy_data", record)

    assert await pdp_data.load_policy_data()
    assert applied == [True]


def _with_custom_section(wasm: bytes, payload: bytes) -> bytes:
    """Append a custom section: it changes the module's bytes but not what the policy does."""
    name = b"nhx-test"
    body = bytes([len(name)]) + name + payload
    assert len(body) < 0x80, "one-byte LEB128 section size"
    return wasm + b"\x00" + bytes([len(body)]) + body


class TestPolicyModuleCache:
    """The policy module is compiled once per process, not once per OPAPolicy."""

    ALLOWED_REQUEST: ClassVar[dict[str, str]] = {
        "principal_id": "test@example.com",
        "path": "/apis/models/v2/workspaces/test-workspace/models",
        "method": "GET",
    }

    @pytest.fixture
    def compiled(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """Record the SHA-256 of every module the engine compiles."""
        import nhx.core.auth.app.embedded_pdp.engine as pe

        compiled: list[str] = []

        class CountingModule(Module):
            def __init__(self, engine: Engine, wasm: str | bytes) -> None:
                compiled.append(hashlib.sha256(wasm.encode() if isinstance(wasm, str) else wasm).hexdigest())
                super().__init__(engine, wasm)

        monkeypatch.setattr(pe, "Module", CountingModule)
        return compiled

    @pytest.fixture
    def policy_wasm(self) -> bytes:
        from nhx.core.auth.app.embedded_pdp import ensure_embedded_policy_wasm

        return ensure_embedded_policy_wasm().read_bytes()

    def test_policies_from_one_file_share_one_compile(
        self, tmp_path: Path, policy_wasm: bytes, compiled: list[str], minimal_authz_data: dict[str, Any]
    ) -> None:
        path = tmp_path / "policy.wasm"
        path.write_bytes(policy_wasm)

        first = OPAPolicy(str(path))
        second = OPAPolicy(str(path))

        assert compiled == [hashlib.sha256(policy_wasm).hexdigest()]
        assert first.store is not second.store
        for policy in (first, second):
            policy.set_data(minimal_authz_data)
            assert policy.evaluate(self.ALLOWED_REQUEST)[0]["result"]["allowed"] is True

    def test_rebuilt_file_is_compiled_again(self, tmp_path: Path, policy_wasm: bytes, compiled: list[str]) -> None:
        """OPA builds stamp policy.wasm with mtime 0, so a rebuild can keep the file's mtime and size."""
        path = tmp_path / "policy.wasm"
        before = _with_custom_section(policy_wasm, b"a")
        after = _with_custom_section(policy_wasm, b"b")

        path.write_bytes(before)
        os.utime(path, (0, 0))
        OPAPolicy(str(path))
        stat_before = path.stat()

        path.write_bytes(after)
        os.utime(path, (0, 0))
        assert (path.stat().st_mtime_ns, path.stat().st_size) == (stat_before.st_mtime_ns, stat_before.st_size)
        OPAPolicy(str(path))
        OPAPolicy(str(path))

        assert compiled == [hashlib.sha256(before).hexdigest(), hashlib.sha256(after).hexdigest()]

    def test_concurrent_first_use_builds_one_engine(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, policy_wasm: bytes
    ) -> None:
        """Threads that build their first policies at once share one Engine, so no module meets a foreign Store."""
        import nhx.core.auth.app.embedded_pdp.engine as pe

        real_engine = pe.Engine
        built: list[Engine] = []

        def slow_engine(config: Config) -> Engine:
            time.sleep(0.05)  # widen the window in which a second thread can also find no Engine
            engine = real_engine(config)
            built.append(engine)
            return engine

        monkeypatch.setattr(pe, "Engine", slow_engine)
        monkeypatch.setattr(pe, "_engine", None)
        path = tmp_path / "policy.wasm"
        path.write_bytes(policy_wasm)
        barrier = Barrier(2)
        errors: Queue[BaseException] = Queue()

        def build_policy() -> None:
            barrier.wait()
            try:
                OPAPolicy(str(path))
            except BaseException as exc:
                errors.put(exc)

        threads = [Thread(target=build_policy) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors.empty(), errors.get()
        assert len(built) == 1


@pytest.mark.parametrize(
    "method,suffix,permission",
    [
        ("PUT", "", "prepare"),
        ("POST", "/publish", "publish"),
        ("POST", "/cancel", "cancel"),
    ],
)
@pytest.mark.parametrize("delegated", [False, True])
def test_group_attempt_routes_require_service_actor(static_authz_data, method, suffix, permission, delegated):
    path = f"/apis/jobs/v2/workspaces/my-ws/jobs/job-1/attempts/att-1{suffix}"
    static_authz_data["authz"]["principals"] = {
        "editor@test.com": {"workspaces": {"my-ws": ["Editor", "JobsController"]}},
    }
    set_policy_data(static_authz_data)
    assert static_authz_data["authz"]["roles"]["JobsController"]["service_only"] is True
    assert f"jobs.attempts.{permission}" in static_authz_data["authz"]["roles"]["JobsController"]["permissions"]
    request = {"principal_id": "service:jobs", "method": method, "path": path}
    if delegated:
        request["on_behalf_of_principal_id"] = "editor@test.com"
    assert evaluate("allow", request)["allowed"] is True
    request["principal_id"] = "editor@test.com"
    request.pop("on_behalf_of_principal_id", None)
    assert evaluate("allow", request)["allowed"] is False


@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.parametrize("subject_can_create", [False, True])
def test_group_member_creation_requires_service_actor(static_authz_data, delegated, subject_can_create):
    static_authz_data["authz"]["principals"] = {
        "submitter": {"workspaces": {"my-ws": ["Editor"] if subject_can_create else ["Viewer"]}},
        "human": {"workspaces": {"my-ws": ["Editor", "JobsController"]}},
    }
    set_policy_data(static_authz_data)
    request = {
        "principal_id": "service:jobs",
        "method": "PUT",
        "path": "/apis/jobs/v2/workspaces/my-ws/job-groups/group-1/members/0/job",
    }
    if delegated:
        request["on_behalf_of_principal_id"] = "submitter"
    # Both policy and handler enforce the submitter's current create grant.
    assert evaluate("allow", request)["allowed"] is (not delegated or subject_can_create)
    request["principal_id"] = "human"
    request.pop("on_behalf_of_principal_id", None)
    assert evaluate("allow", request)["allowed"] is False


@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.parametrize("method,suffix", [("PATCH", "members"), ("PUT", "admissions/attempt")])
def test_group_member_reports_require_service_actor(static_authz_data, delegated, method, suffix):
    static_authz_data["authz"]["principals"] = {"human": {"workspaces": {"my-ws": ["Editor", "JobsController"]}}}
    set_policy_data(static_authz_data)
    request = {
        "principal_id": "service:jobs",
        "method": method,
        "path": f"/apis/jobs/v2/workspaces/my-ws/job-groups/group-1/{suffix}",
    }
    if delegated:
        request["on_behalf_of_principal_id"] = "human"
    assert evaluate("allow", request)["allowed"] is True
    request["principal_id"] = "human"
    request.pop("on_behalf_of_principal_id", None)
    assert evaluate("allow", request)["allowed"] is False


@pytest.mark.parametrize("action", ["rerun", "resume"])
@pytest.mark.parametrize("delegated", [True, False])
@pytest.mark.parametrize(
    ("workspace", "role", "allowed"),
    [("other", "Editor", False), ("deepswe-e2e", "Viewer", False), ("deepswe-e2e", "Editor", True)],
)
def test_direct_job_restart_requires_workspace_update_permission(
    static_authz_data, action, delegated, workspace, role, allowed
):
    static_authz_data["authz"]["principals"] = {"caller": {"workspaces": {workspace: [role]}}}
    set_policy_data(static_authz_data)
    request = {
        "principal_id": "caller",
        "method": "POST",
        "path": f"/apis/jobs/v2/workspaces/deepswe-e2e/jobs/pilot/{action}",
        "scopes": ["platform:write"],
    }
    if delegated:
        request.update(principal_id="system:serviceaccount:cluster:default", on_behalf_of_principal_id="caller")
    assert evaluate("allow", request)["allowed"] is allowed
