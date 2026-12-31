# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for IAM role binding CRUD operations."""

import json
import uuid

import pytest
from fastapi.testclient import TestClient

# Default workspace for tests
DEFAULT_WORKSPACE = "default"

SERVICE_PRINCIPAL = "service:integration-test"

# Platform mounts auth at /apis/auth
IAM_ROLE_BINDINGS_PATH = "/apis/auth/v2/iam/role-bindings"
WORKSPACES_PATH = "/apis/entities/v2/workspaces"

# test_client is module-scoped (expensive to boot): keep these tests on one xdist worker so
# they share it instead of each worker re-provisioning it from scratch.
pytestmark = pytest.mark.xdist_group("auth_iam_role_bindings")


class TestIAMRoleBindings:
    """Tests for IAM role binding CRUD operations."""

    def test_list_role_bindings(self, http_client: TestClient):
        """Test listing role bindings."""
        headers = {"X-NHX-Principal-Id": SERVICE_PRINCIPAL}
        response = http_client.get(IAM_ROLE_BINDINGS_PATH, headers=headers)
        assert response.status_code == 200

        data = response.json()
        assert "data" in data
        assert "pagination" in data
        assert isinstance(data["data"], list)

    @pytest.mark.parametrize(
        ("params", "expected_status"),
        [
            ({"filter[principal][$nin]": ""}, 400),
            ({"filter": '{"principal":{"$nin":null}}'}, 400),
            ({"filter": '{"principal":{"$nin":42}}'}, 400),
            ({"filter[principal][$nin]": '["normal"]'}, 200),
            ({"filter[principal][$nin]": "[]"}, 200),
            ({"filter[principal][$nin]": "normal,other"}, 200),
        ],
    )
    def test_principal_nin_filter(self, http_client: TestClient, params: dict[str, str], expected_status: int) -> None:
        response = http_client.get(
            IAM_ROLE_BINDINGS_PATH,
            params=params,
            headers={"X-NHX-Principal-Id": SERVICE_PRINCIPAL},
        )
        assert response.status_code == expected_status, response.text
        if expected_status == 400:
            assert "$nin requires a list" in response.json()["detail"]

    @pytest.mark.parametrize(
        "principal",
        ["a" * 257, "user:" + "a" * 70000, "é" * 12000],
        ids=["above-limit", "oversized-ascii", "oversized-unicode"],
    )
    def test_create_role_binding_rejects_long_principal(self, http_client: TestClient, principal: str) -> None:
        response = http_client.post(
            IAM_ROLE_BINDINGS_PATH,
            json={"principal": principal, "workspace": DEFAULT_WORKSPACE, "role": "Viewer"},
            headers={"X-NHX-Principal-Id": SERVICE_PRINCIPAL},
        )
        assert response.status_code == 422, response.text
        error = response.json()["detail"][0]
        assert error["loc"] == ["body", "principal"]
        assert error["type"] == "string_too_long"
        assert error["ctx"]["max_length"] == 256

    def test_create_role_binding_accepts_max_length_principal(self, http_client: TestClient) -> None:
        principal = "user:" + "a" * 251
        headers = {"X-NHX-Principal-Id": SERVICE_PRINCIPAL}
        response = http_client.post(
            f"{IAM_ROLE_BINDINGS_PATH}?wait_role_propagation=false",
            json={"principal": principal, "workspace": DEFAULT_WORKSPACE, "role": "Viewer"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["principal"] == principal
        name = response.json()["name"]
        revoked = http_client.delete(f"{IAM_ROLE_BINDINGS_PATH}/{name}?wait_role_propagation=false", headers=headers)
        assert revoked.status_code == 200, revoked.text

    def test_role_binding_crud_lifecycle(self, http_client: TestClient):
        """Test full CRUD lifecycle for role bindings."""
        headers = {"X-NHX-Principal-Id": SERVICE_PRINCIPAL}
        test_principal = f"test-user-{uuid.uuid4().hex[:8]}@example.com"
        test_workspace = DEFAULT_WORKSPACE
        test_role = "Viewer"

        # CREATE
        binding_data = {
            "principal": test_principal,
            "workspace": test_workspace,
            "role": test_role,
        }
        response = http_client.post(
            "/apis/auth/v2/iam/role-bindings?wait_role_propagation=false",
            json=binding_data,
            headers=headers,
        )
        assert response.status_code == 200, f"Create failed: {response.text}"
        created = response.json()
        assert created["principal"] == test_principal
        assert created["workspace"] == test_workspace
        assert created["role"] == test_role
        assert "id" in created
        assert "name" in created
        binding_id = created["id"]
        binding_name = created["name"]

        # READ (single) - use name in path
        response = http_client.get(f"/apis/auth/v2/iam/role-bindings/{binding_name}", headers=headers)
        assert response.status_code == 200, f"Get failed: {response.text}"
        fetched = response.json()
        assert fetched["id"] == binding_id
        assert fetched["principal"] == test_principal

        # LIST (verify it appears)
        response = http_client.get("/apis/auth/v2/iam/role-bindings", headers=headers)
        assert response.status_code == 200, f"List failed: {response.text}"
        bindings = response.json()
        assert any(b["id"] == binding_id for b in bindings["data"])

        # DELETE (revoke) - use name in path
        response = http_client.delete(
            f"/apis/auth/v2/iam/role-bindings/{binding_name}?wait_role_propagation=false",
            headers=headers,
        )
        assert response.status_code == 200, f"Delete failed: {response.text}"
        deleted = response.json()
        assert deleted["id"] == binding_id

        # Verify revoked (should still exist but be revoked)
        response = http_client.get(f"/apis/auth/v2/iam/role-bindings/{binding_name}", headers=headers)
        assert response.status_code == 200
        revoked = response.json()
        assert revoked["revoked_at"] is not None

    @pytest.mark.parametrize(
        ("workspace_name", "create_workspace"),
        [
            pytest.param("system", False, id="system"),
            pytest.param("custom-ws", True, id="custom"),
        ],
    )
    def test_role_binding_crud_lifecycle_non_default_workspace(
        self,
        http_client: TestClient,
        workspace_name: str,
        create_workspace: bool,
    ):
        """Test role binding CRUD by name outside the default workspace."""
        headers = {"X-NHX-Principal-Id": SERVICE_PRINCIPAL}
        test_principal = f"{workspace_name}-user-{uuid.uuid4().hex[:8]}@example.com"
        test_workspace = workspace_name
        test_role = "Viewer"

        if create_workspace:
            test_workspace = f"{workspace_name}-{uuid.uuid4().hex[:8]}"
            response = http_client.post(
                WORKSPACES_PATH,
                json={"name": test_workspace, "description": "Role binding lookup regression test"},
                headers=headers,
            )
            assert response.status_code in {200, 201}, f"Create workspace failed: {response.text}"

        try:
            binding_data = {
                "principal": test_principal,
                "workspace": test_workspace,
                "role": test_role,
            }
            response = http_client.post(
                "/apis/auth/v2/iam/role-bindings?wait_role_propagation=false",
                json=binding_data,
                headers=headers,
            )
            assert response.status_code == 200, f"Create failed: {response.text}"
            created = response.json()
            assert created["principal"] == test_principal
            assert created["workspace"] == test_workspace
            assert created["role"] == test_role
            binding_id = created["id"]
            binding_name = created["name"]

            response = http_client.get(f"/apis/auth/v2/iam/role-bindings/{binding_name}", headers=headers)
            assert response.status_code == 200, f"Get failed: {response.text}"
            fetched = response.json()
            assert fetched["id"] == binding_id
            assert fetched["principal"] == test_principal
            assert fetched["workspace"] == test_workspace

            response = http_client.delete(
                f"/apis/auth/v2/iam/role-bindings/{binding_name}?wait_role_propagation=false",
                headers=headers,
            )
            assert response.status_code == 200, f"Delete failed: {response.text}"
            deleted = response.json()
            assert deleted["id"] == binding_id

            response = http_client.get(f"/apis/auth/v2/iam/role-bindings/{binding_name}", headers=headers)
            assert response.status_code == 200
            revoked = response.json()
            assert revoked["workspace"] == test_workspace
            assert revoked["revoked_at"] is not None
        finally:
            if create_workspace:
                response = http_client.delete(f"{WORKSPACES_PATH}/{test_workspace}", headers=headers)
                assert 200 <= response.status_code < 300, f"Delete workspace failed: {response.text}"

    def test_create_duplicate_role_binding_fails(self, http_client: TestClient):
        """Test that creating a duplicate active role binding returns 409."""
        headers = {"X-NHX-Principal-Id": SERVICE_PRINCIPAL}
        test_principal = f"dup-user-{uuid.uuid4().hex[:8]}@example.com"
        test_workspace = DEFAULT_WORKSPACE
        test_role = "Editor"

        binding_data = {
            "principal": test_principal,
            "workspace": test_workspace,
            "role": test_role,
        }

        # Create first binding
        response = http_client.post(
            "/apis/auth/v2/iam/role-bindings?wait_role_propagation=false",
            json=binding_data,
            headers=headers,
        )
        assert response.status_code == 200
        binding_name = response.json()["name"]

        # Try to create duplicate
        response = http_client.post(
            "/apis/auth/v2/iam/role-bindings?wait_role_propagation=false",
            json=binding_data,
            headers=headers,
        )
        assert response.status_code == 409

        # Cleanup - use name from response
        http_client.delete(
            f"/apis/auth/v2/iam/role-bindings/{binding_name}?wait_role_propagation=false",
            headers=headers,
        )

    def test_get_nonexistent_role_binding_returns_404(self, http_client: TestClient):
        """Test that getting a non-existent role binding returns 404."""
        headers = {"X-NHX-Principal-Id": SERVICE_PRINCIPAL}
        # Use a fake name that looks like a hash-based binding name
        fake_name = f"rb-{uuid.uuid4().hex[:24]}"
        response = http_client.get(f"/apis/auth/v2/iam/role-bindings/{fake_name}", headers=headers)
        assert response.status_code == 404

    def test_revoke_already_revoked_binding_returns_409(self, http_client: TestClient):
        """Test that revoking an already revoked binding returns 409."""
        headers = {"X-NHX-Principal-Id": SERVICE_PRINCIPAL}
        test_principal = f"revoke-user-{uuid.uuid4().hex[:8]}@example.com"
        test_workspace = DEFAULT_WORKSPACE
        test_role = "Viewer"

        # Create and immediately revoke a binding
        binding_data = {
            "principal": test_principal,
            "workspace": test_workspace,
            "role": test_role,
        }
        response = http_client.post(
            "/apis/auth/v2/iam/role-bindings?wait_role_propagation=false",
            json=binding_data,
            headers=headers,
        )
        assert response.status_code == 200
        binding_name = response.json()["name"]

        # Revoke it - use name from response
        response = http_client.delete(
            f"/apis/auth/v2/iam/role-bindings/{binding_name}?wait_role_propagation=false",
            headers=headers,
        )
        assert response.status_code == 200

        # Try to revoke again
        response = http_client.delete(
            f"/apis/auth/v2/iam/role-bindings/{binding_name}?wait_role_propagation=false",
            headers=headers,
        )
        assert response.status_code == 409

    def test_regrant_revoked_binding_succeeds(self, http_client: TestClient):
        """Granting a revoked principal/workspace/role again reactivates it; active duplicates still 409."""
        headers = {"X-NHX-Principal-Id": SERVICE_PRINCIPAL}
        binding_data = {
            "principal": f"regrant-user-{uuid.uuid4().hex[:8]}@example.com",
            "workspace": DEFAULT_WORKSPACE,
            "role": "Viewer",
        }
        create_url = f"{IAM_ROLE_BINDINGS_PATH}?wait_role_propagation=false"

        first = http_client.post(create_url, json=binding_data, headers=headers)
        assert first.status_code == 200, first.text
        first_body = first.json()
        name = first_body["name"]

        revoke = http_client.delete(f"{IAM_ROLE_BINDINGS_PATH}/{name}?wait_role_propagation=false", headers=headers)
        assert revoke.status_code == 200, revoke.text

        regrant_headers = {"X-NHX-Principal-Id": "service:jobs"}
        regrant = http_client.post(create_url, json=binding_data, headers=regrant_headers)
        assert regrant.status_code == 200, regrant.text
        regrant_body = regrant.json()
        assert regrant_body["name"] == name
        assert regrant_body["id"] == first_body["id"]
        assert regrant_body["revoked_at"] is None
        assert regrant_body["granted_by"] == "service:jobs"
        assert regrant_body["granted_at"] != first_body["granted_at"]

        fetched = http_client.get(f"{IAM_ROLE_BINDINGS_PATH}/{name}", headers=headers)
        assert fetched.status_code == 200
        assert fetched.json()["revoked_at"] is None

        # Now active again: a further grant is a duplicate, and it can be revoked and re-granted once more.
        duplicate = http_client.post(create_url, json=binding_data, headers=headers)
        assert duplicate.status_code == 409
        revoke_again = http_client.delete(
            f"{IAM_ROLE_BINDINGS_PATH}/{name}?wait_role_propagation=false", headers=headers
        )
        assert revoke_again.status_code == 200, revoke_again.text
        assert http_client.post(create_url, json=binding_data, headers=headers).status_code == 200

    def test_list_role_bindings_with_pagination(self, http_client: TestClient):
        """Test listing role bindings with pagination."""
        headers = {"X-NHX-Principal-Id": SERVICE_PRINCIPAL}
        response = http_client.get("/apis/auth/v2/iam/role-bindings?page=1&page_size=5", headers=headers)
        assert response.status_code == 200

        data = response.json()
        assert "pagination" in data
        assert data["pagination"]["page"] == 1
        assert data["pagination"]["page_size"] == 5

    def test_active_filter_with_pagination(self, http_client: TestClient):
        """Active filtering reaches entity storage before counting and pagination."""
        headers = {"X-NHX-Principal-Id": SERVICE_PRINCIPAL}
        principal = f"active-filter-{uuid.uuid4().hex[:8]}@example.com"
        names: dict[str, str] = {}
        try:
            for role in ("Viewer", "Editor", "Admin"):
                response = http_client.post(
                    IAM_ROLE_BINDINGS_PATH,
                    params={"wait_role_propagation": "false"},
                    headers=headers,
                    json={"principal": principal, "workspace": DEFAULT_WORKSPACE, "role": role},
                )
                assert response.status_code == 200, response.text
                names[role] = response.json()["name"]
            response = http_client.delete(
                f"{IAM_ROLE_BINDINGS_PATH}/{names['Viewer']}",
                params={"wait_role_propagation": "false"},
                headers=headers,
            )
            assert response.status_code == 200, response.text

            base_params = {"filter[principal]": principal, "filter[workspace]": DEFAULT_WORKSPACE}
            response = http_client.get(IAM_ROLE_BINDINGS_PATH, params=base_params, headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["pagination"]["total_results"] == 3

            active_names: set[str] = set()
            for page in (1, 2):
                response = http_client.get(
                    IAM_ROLE_BINDINGS_PATH,
                    params={
                        **base_params,
                        "filter[is_active]": "true",
                        "page_size": "1",
                        "page": str(page),
                        "sort": "name",
                    },
                    headers=headers,
                )
                assert response.status_code == 200, response.text
                body = response.json()
                assert body["pagination"]["total_results"] == 2
                assert body["pagination"]["total_pages"] == 2
                assert len(body["data"]) == 1
                assert body["data"][0]["revoked_at"] is None
                active_names.add(body["data"][0]["name"])
            assert active_names == {names["Editor"], names["Admin"]}

            response = http_client.get(
                IAM_ROLE_BINDINGS_PATH,
                params={**base_params, "filter[is_active]": "false"},
                headers=headers,
            )
            assert response.status_code == 200, response.text
            assert response.json()["pagination"]["total_results"] == 1
            assert [binding["name"] for binding in response.json()["data"]] == [names["Viewer"]]

            # An OR nested beneath the principal constraint must preserve active translation.
            expression = {
                "$and": [
                    {"principal": principal},
                    {"$or": [{"is_active": False}, {"role": "Editor"}]},
                ]
            }
            response = http_client.get(
                IAM_ROLE_BINDINGS_PATH,
                params={"filter": json.dumps(expression)},
                headers=headers,
            )
            assert response.status_code == 200, response.text
            assert response.json()["pagination"]["total_results"] == 2
            assert {binding["name"] for binding in response.json()["data"]} == {
                names["Viewer"],
                names["Editor"],
            }

            for params in ({"filter[is_active]": "null"}, {"filter": '{"is_active":null}'}):
                response = http_client.get(IAM_ROLE_BINDINGS_PATH, params=params, headers=headers)
                assert response.status_code == 422, response.text
        finally:
            for name in names.values():
                http_client.delete(
                    f"{IAM_ROLE_BINDINGS_PATH}/{name}",
                    params={"wait_role_propagation": "false"},
                    headers=headers,
                )
