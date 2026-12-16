# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Cross-service authorization contracts exercised through the public decision API."""

from pathlib import Path

import pytest
import yaml
from nhx.core.auth.app.embedded_pdp.engine import evaluate, set_policy_data

BUILD_ACTOR = "system:serviceaccount:helix:jobs"


@pytest.fixture(scope="module", autouse=True)
def publish_shipped_routes():
    path = Path(__file__).parents[1] / "src/nhx/core/auth/assets/static-authz.yaml"
    data = yaml.safe_load(path.read_text())
    data["authz"]["roles"]["BuildSubmitter"] = {
        "permissions": ["evaluator.tasks.read", "evaluator.tasks.image-builds.create"]
    }
    data["authz"]["principals"] = {
        "viewer": {"workspaces": {"team": ["Viewer"]}},
        "editor": {"workspaces": {"team": ["Editor"]}},
        "admin": {"workspaces": {"team": ["Admin"]}},
        "other-admin": {"workspaces": {"other": ["Admin"]}},
        "platform": {"workspaces": {"system": ["HelixAdmin"]}},
        "*": {"workspaces": {"public": ["Viewer"]}},
        BUILD_ACTOR: {"workspaces": {"team": ["TaskImageBuildRunner"]}},
        "creator": {"workspaces": {"team": ["BuildSubmitter"], "other": ["BuildSubmitter"]}},
    }
    set_policy_data(data)
    yield
    set_policy_data({"authz": {"endpoints": {}, "roles": {}, "principals": {}}})


def assert_route(identity, method, path, expected, **claims):
    request = {"principal_id": identity, "method": method, "path": path, **claims}
    assert evaluate("allow", request) == {"allowed": expected, "headers": {"X-NHX-Authorized": str(expected).lower()}}


@pytest.mark.parametrize(
    ("principal", "expected"),
    [
        ("viewer", False),
        ("editor", False),
        ("admin", True),
        ("platform", True),
        ("other-admin", False),
        ("unbound", False),
    ],
)
def test_workspace_deletion_requires_admin(principal, expected):
    assert_route(principal, "DELETE", "/apis/entities/v2/workspaces/team", expected)


@pytest.mark.parametrize(
    ("method", "path"),
    [("PUT", "/apis/entities/v2/workspaces/team"), ("DELETE", "/apis/models/v2/workspaces/team/models/example")],
)
def test_editor_may_edit_workspace_and_remove_its_models(method, path):
    assert_route("editor", method, path, True)


@pytest.mark.parametrize(
    ("method", "suffix"),
    [("POST", ""), ("PUT", "/group"), ("DELETE", "/group"), ("PUT", "/by-id/group-id"), ("DELETE", "/by-id/group-id")],
)
def test_only_entity_owner_may_mutate_job_groups(method, suffix):
    path = "/apis/entities/v2/workspaces/team/entities/platform_job_group" + suffix
    target = {"service": "entities", "entity_type": "platform_job_group"}
    assert_route("service:jobs", method, path, True, target=target)
    assert_route("service:evals", method, path, False, target=target)
    assert_route("service:jobs", method, path, False)


@pytest.mark.parametrize(
    ("method", "entity", "suffix"), [("GET", "platform_job_group", "/group"), ("POST", "platform_job", "")]
)
def test_owner_restriction_does_not_forbid_reads_or_unowned_writes(method, entity, suffix):
    assert_route(
        "service:evals",
        method,
        f"/apis/entities/v2/workspaces/team/entities/{entity}{suffix}",
        True,
        target={"service": "entities", "entity_type": entity},
    )


@pytest.mark.parametrize(
    ("method", "suffix", "expected"),
    [
        ("GET", "task/example", True),
        ("GET", "task_revision", True),
        ("GET", "task_image_build/build-1", True),
        ("PUT", "task_image_build/by-id/build-id", True),
        ("GET", "role_binding/example", False),
        ("PUT", "task/by-id/task-id", False),
        ("DELETE", "task_image_build/by-id/build-id", False),
    ],
)
def test_task_build_runner_is_limited_to_specific_entity_operations(method, suffix, expected):
    assert_route(
        BUILD_ACTOR,
        method,
        f"/apis/entities/v2/workspaces/team/entities/{suffix}",
        expected,
        target={"service": "entities", "entity_type": suffix.split("/")[0]},
        on_behalf_of_principal_id="creator",
        verified_workload_delegation=True,
        nhx_workload_job="task-image-build-ad2465ec926c415d-5",
        nhx_workload_workspace="team",
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"principal_id": "system:serviceaccount:helix:unbound"},
        {"on_behalf_of_principal_id": ""},
        {"on_behalf_of_principal_id": "viewer"},
        {"path": "/apis/entities/v2/workspaces/other/entities/task/example"},
        {"verified_workload_delegation": False},
        {"nhx_workload_job": "some-other-job"},
        {"nhx_workload_job": ""},
        {"nhx_workload_workspace": "other"},
        {"nhx_workload_workspace": ""},
    ],
)
def test_task_build_requires_bound_actor_and_creator_in_verified_job_context(changes):
    request = {
        "principal_id": BUILD_ACTOR,
        "on_behalf_of_principal_id": "creator",
        "method": "GET",
        "path": "/apis/entities/v2/workspaces/team/entities/task/example",
        "target": {"service": "entities", "entity_type": "task"},
        "verified_workload_delegation": True,
        "nhx_workload_job": "task-image-build-ad2465ec926c415d-5",
        "nhx_workload_workspace": "team",
    }
    assert evaluate("allow", {**request, **changes})["allowed"] is False


@pytest.mark.parametrize("gateway", ["openai", "model/example", "provider/example"])
@pytest.mark.parametrize(
    ("principal", "workspace", "expected"),
    [
        ("editor", "team", True),
        ("viewer", "team", True),
        ("unbound", "public", True),
        ("viewer", "other", False),
        ("unbound", "team", False),
        ("", "public", False),
    ],
)
def test_inference_gateway_catchall_keeps_workspace_authority(gateway, principal, workspace, expected):
    path = f"/apis/inference-gateway/v2/workspaces/{workspace}/{gateway}/-/v1/chat/completions"
    request = {
        "attributes": {
            "request": {"http": {"method": "POST", "path": path, "headers": {"X-NHX-Principal-ID": principal}}}
        }
    }
    assert evaluate("allow", request)["allowed"] is expected


@pytest.mark.parametrize("principal", ["service:", "service:has spaces", "service:/path", "service:*"])
def test_invalid_service_identity_never_gets_default_role(principal):
    assert_route(principal, "GET", "/apis/files/v2/workspaces/team/filesets/private", False)
    assert evaluate("has_role", {"principal_id": principal, "workspace": "team", "role": "ServiceSystem"}) == {
        "has_role": False
    }


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ({"principal_email": "viewer"}, True),
        ({"principal_groups": ["other", "viewer"]}, True),
        ({"principal_email": "editor", "principal_groups": ["unknown"]}, False),
    ],
)
def test_role_membership_uses_claims_but_not_role_inheritance(claims, expected):
    assert evaluate("has_role", {"principal_id": "unbound", "workspace": "team", "role": "Viewer", **claims}) == {
        "has_role": expected
    }


@pytest.mark.parametrize(
    ("method", "suffix", "expected"),
    [("POST", "", False), ("GET", "", False), ("DELETE", "/example", False), ("POST", "/example/rotate", False)],
)
def test_unrelated_scopes_do_not_enable_key_management(method, suffix, expected):
    assert_route(
        "platform", method, "/apis/auth/v2/access-keys" + suffix, expected, scopes=["models:read", "models:write"]
    )


@pytest.mark.parametrize("scopes", [["auth:write"], ["platform:write"], [], ["openid", "urn:provider:claims"]])
def test_key_creation_requires_appropriate_api_scope_when_present(scopes):
    assert_route("viewer", "POST", "/apis/auth/v2/access-keys", True, scopes=scopes)


@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("GET", "api/models/team/model"),
        ("GET", "api/models/team/model/revision/main"),
        ("GET", "api/models/team/model/tree/main"),
        ("POST", "api/models/team/model/paths-info/main"),
        ("HEAD", "team/model/resolve/main/weights/model.safetensors"),
        ("GET", "team/model/resolve/main/weights/model.safetensors"),
    ],
)
def test_model_download_requires_creator_read_permission_and_matching_scope(method, suffix):
    path = f"/apis/files/v2/hf/{suffix}"
    for creator, scopes, expected in [
        ("viewer", ["platform:read"], True),
        ("outsider", ["platform:read"], False),
        ("viewer", ["files:write"], False),
    ]:
        assert_route("platform", method, path, expected, on_behalf_of_principal_id=creator, scopes=scopes)


@pytest.mark.parametrize(
    ("method", "suffix", "expected"),
    [
        ("GET", "", True),
        ("GET", "/credential", True),
        ("DELETE", "/credential", True),
        ("GET", "/credential/access?ref=latest", False),
    ],
)
def test_platform_admin_secret_management_does_not_include_reading_values(method, suffix, expected):
    assert_route("platform", method, "/apis/secrets/v2/workspaces/team/secrets" + suffix, expected)


@pytest.mark.parametrize("principal", ["unbound", "viewer", "platform"])
def test_empty_permission_query_requires_identity_not_a_workspace_grant(principal):
    query = {"workspace": "team", "permissions": []}
    assert evaluate("has_permissions", {**query, "principal_id": principal}) == {"allowed": True}
    assert evaluate("has_permissions", {**query, "principal_id": ""}) == {"allowed": False}
