# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package authz_test

import data.authz
import data.common

# Test data with endpoints requiring multiple permissions
mock_multi_permission_data := {
    "roles": {
        "Viewer": {
            "permissions": ["models.read", "models.list"]
        },
        "PartialEditor": {
            "permissions": ["models.read", "models.update"]
        },
        "FullEditor": {
            "permissions": ["models.read", "models.update", "models.delete"]
        }
    },
    "endpoints": {
        "/apis/models/v2/workspaces/{workspace}/models/{name}": {
            "get": {"direct": {"actor_perms": ["models.read"]}, "delegated": {"actor_perms": [], "subject_perms": ["models.read"]}},
            "patch": {"direct": {"actor_perms": ["models.read", "models.update"]}, "delegated": {"actor_perms": [], "subject_perms": ["models.read", "models.update"]}},
            "delete": {"direct": {"actor_perms": ["models.read", "models.update", "models.delete"]}, "delegated": {"actor_perms": [], "subject_perms": ["models.read", "models.update", "models.delete"]}}
        }
    },
    "workspaces": {
        "test-ns": {},
        "public-ns": {}
    },
    "principals": {
        "viewer@test.com": {
            "workspaces": {"test-ns": ["Viewer"]}
        },
        "partial-editor@test.com": {
            "workspaces": {"test-ns": ["PartialEditor"]}
        },
        "full-editor@test.com": {
            "workspaces": {"test-ns": ["FullEditor"]}
        },
        # Wildcard principal grants Viewer access to public-ns for all authenticated users
        "*": {
            "workspaces": {"public-ns": ["Viewer"]}
        }
    }
}

# Test: Single permission requirement (should still work)
test_single_permission_required if {
    result := data.authz.allow with input as {
        "principal_id": "viewer@test.com",
        "method": "GET",
        "path": "/apis/models/v2/workspaces/test-ns/models/123"
    }
    with data.authz.roles as mock_multi_permission_data.roles
    with data.authz.endpoints as mock_multi_permission_data.endpoints
    with data.authz.workspaces as mock_multi_permission_data.workspaces
    with data.authz.principals as mock_multi_permission_data.principals

    result.allowed == true
}

# Test: Multiple permissions - user has all required permissions
test_multiple_permissions_all_satisfied if {
    result := data.authz.allow with input as {
        "principal_id": "partial-editor@test.com",
        "method": "PATCH",
        "path": "/apis/models/v2/workspaces/test-ns/models/123"
    }
    with data.authz.roles as mock_multi_permission_data.roles
    with data.authz.endpoints as mock_multi_permission_data.endpoints
    with data.authz.workspaces as mock_multi_permission_data.workspaces
    with data.authz.principals as mock_multi_permission_data.principals

    result.allowed == true
}

# Test: Multiple permissions - user missing one permission (should fail)
test_multiple_permissions_missing_one if {
    result := data.authz.allow with input as {
        "principal_id": "viewer@test.com",
        "method": "PATCH",
        "path": "/apis/models/v2/workspaces/test-ns/models/123"
    }
    with data.authz.roles as mock_multi_permission_data.roles
    with data.authz.endpoints as mock_multi_permission_data.endpoints
    with data.authz.workspaces as mock_multi_permission_data.workspaces
    with data.authz.principals as mock_multi_permission_data.principals

    result.allowed == false
}

# Test: Three permissions required - user has all
test_three_permissions_all_satisfied if {
    result := data.authz.allow with input as {
        "principal_id": "full-editor@test.com",
        "method": "DELETE",
        "path": "/apis/models/v2/workspaces/test-ns/models/123"
    }
    with data.authz.roles as mock_multi_permission_data.roles
    with data.authz.endpoints as mock_multi_permission_data.endpoints
    with data.authz.workspaces as mock_multi_permission_data.workspaces
    with data.authz.principals as mock_multi_permission_data.principals

    result.allowed == true
}

# Test: Three permissions required - user has only two (should fail)
test_three_permissions_missing_one if {
    result := data.authz.allow with input as {
        "principal_id": "partial-editor@test.com",
        "method": "DELETE",
        "path": "/apis/models/v2/workspaces/test-ns/models/123"
    }
    with data.authz.roles as mock_multi_permission_data.roles
    with data.authz.endpoints as mock_multi_permission_data.endpoints
    with data.authz.workspaces as mock_multi_permission_data.workspaces
    with data.authz.principals as mock_multi_permission_data.principals

    result.allowed == false
}

# Test: User missing a permission that they don't have in their role
test_missing_delete_permission if {
    result := data.authz.allow with input as {
        "principal_id": "viewer@test.com",
        "method": "DELETE",
        "path": "/apis/models/v2/workspaces/test-ns/models/123"
    }
    with data.authz.roles as mock_multi_permission_data.roles
    with data.authz.endpoints as mock_multi_permission_data.endpoints
    with data.authz.workspaces as mock_multi_permission_data.workspaces
    with data.authz.principals as mock_multi_permission_data.principals

    result.allowed == false
}

# Test: all_permissions_satisfied helper function directly
test_all_permissions_satisfied_helper if {
    # Test with all permissions present
    common.all_permissions_satisfied(
        ["models.read", "models.update"],
        {"models.read", "models.update", "models.delete"}
    )
}

# Test: all_permissions_satisfied helper function with missing permission
test_all_permissions_satisfied_helper_missing if {
    not common.all_permissions_satisfied(
        ["models.read", "models.export"],
        {"models.read", "models.update", "models.delete"}
    )
}

# Test: all_permissions_satisfied with empty required permissions
test_all_permissions_satisfied_empty if {
    common.all_permissions_satisfied(
        [],
        {"models.read", "models.update"}
    )
}

# Test: Wildcard principal with multiple permissions (should work if all are in Viewer role)
test_public_workspace_multiple_permissions if {
    result := data.authz.allow with input as {
        "principal_id": "anyone@test.com",
        "method": "GET",
        "path": "/apis/models/v2/workspaces/public-ns/models/123"
    }
    with data.authz.roles as mock_multi_permission_data.roles
    with data.authz.endpoints as mock_multi_permission_data.endpoints
    with data.authz.workspaces as mock_multi_permission_data.workspaces
    # Include wildcard principal that grants Viewer access to public-ns
    with data.authz.principals as {
        "anyone@test.com": {"workspaces": {}},
        "*": {"workspaces": {"public-ns": ["Viewer"]}}
    }

    result.allowed == true
}

# Test for allow with multiple permissions
test_allow_multiple_permissions if {
    result := data.authz.allow with input as {
        "principal_id": "partial-editor@test.com",
        "method": "PATCH",
        "path": "/apis/models/v2/workspaces/test-ns/models/123"
    }
    with data.authz.roles as mock_multi_permission_data.roles
    with data.authz.endpoints as mock_multi_permission_data.endpoints
    with data.authz.workspaces as mock_multi_permission_data.workspaces
    with data.authz.principals as mock_multi_permission_data.principals

    result.allowed == true
}

# Test for allow with missing permissions
test_allow_missing_permissions if {
    result := data.authz.allow with input as {
        "principal_id": "viewer@test.com",
        "method": "PATCH",
        "path": "/apis/models/v2/workspaces/test-ns/models/123"
    }
    with data.authz.roles as mock_multi_permission_data.roles
    with data.authz.endpoints as mock_multi_permission_data.endpoints
    with data.authz.workspaces as mock_multi_permission_data.workspaces
    with data.authz.principals as mock_multi_permission_data.principals

    result.allowed == false
}


test_route_and_query_combine_permissions_from_separate_groups if {
    principals := {
        "readers": {"workspaces": {"test-ns": ["Viewer"]}},
        "updaters": {"workspaces": {"test-ns": ["Updater"]}},
    }
    roles := object.union(mock_multi_permission_data.roles, {"Updater": {"permissions": ["models.update"]}})
    identity := {"principal_id": "alice", "principal_groups": ["readers", "updaters"]}
    request := object.union(identity, {
        "method": "PATCH",
        "path": "/apis/models/v2/workspaces/test-ns/models/123",
    })
    query := object.union(identity, {
        "workspace": "test-ns",
        "actor_permissions": ["models.read", "models.update"],
    })
    data.authz.allow.allowed with input as request
        with data.authz.endpoints as mock_multi_permission_data.endpoints
        with data.authz.workspaces as mock_multi_permission_data.workspaces
        with data.authz.principals as principals
        with data.authz.roles as roles
    data.authz.has_permissions.allowed with input as query
        with data.authz.principals as principals
        with data.authz.roles as roles
}

test_delegated_query_combines_subject_groups_but_keeps_actor_grants_separate if {
    principals := {
        "worker": {"workspaces": {"test-ns": ["Updater"]}},
        "readers": {"workspaces": {"test-ns": ["Viewer"]}},
        "updaters": {"workspaces": {"test-ns": ["Updater"]}},
    }
    roles := object.union(mock_multi_permission_data.roles, {"Updater": {"permissions": ["models.update"]}})
    query := {
        "principal_id": "worker",
        "on_behalf_of_principal_id": "alice",
        "principal_groups": ["readers", "updaters"],
        "workspace": "test-ns",
        "actor_permissions": ["models.update"],
        "subject_permissions": ["models.read", "models.update"],
    }
    data.authz.has_permissions.allowed with input as query
        with data.authz.principals as principals
        with data.authz.roles as roles
    not data.authz.has_permissions.allowed with input as object.union(query, {"principal_groups": ["readers"]})
        with data.authz.principals as principals
        with data.authz.roles as roles
}


test_restricted_actor_does_not_combine_its_application_role_with_group_grants if {
    principals := {"readers": {"workspaces": {"test-ns": ["Viewer"]}}}
    roles := object.union(mock_multi_permission_data.roles, {"Updater": {"permissions": ["models.update"]}})
    query := {
        "principal_id": "service:model-metadata",
        "principal_groups": ["readers"],
        "workspace": "test-ns",
        "actor_permissions": ["models.read", "models.update"],
    }
    not data.authz.has_permissions.allowed with input as query
        with data.authz.restricted_service_roles as {"service:model-metadata": "Updater"}
        with data.authz.principals as principals
        with data.authz.roles as roles
}


# A service-shaped group can contribute its own grants, for either side of a query.
test_service_shaped_groups_only_contribute_explicit_grants if {
    cases := [
        {"group": "service:model-metadata", "permissions": ["models.read", "models.update"]},
        {"group": "service:team", "permissions": ["test-ns/models.read", "other-ns/models.update"]},
    ]
    roles := object.union(mock_multi_permission_data.roles, {
        "Updater": {"permissions": ["models.update"]},
        "ServiceSystem": {"permissions": ["*"]},
    })

    every item in cases {
        principals := {
            "readers": {"workspaces": {"test-ns": ["Viewer"]}},
            item.group: {"workspaces": {"test-ns": ["Viewer"]}},
        }
        explicit_grants := object.union(principals, {
            item.group: {"workspaces": {"test-ns": ["Updater"], "other-ns": ["Updater"]}},
        })
        queries := [
            {"principal_id": "alice", "actor_permissions": item.permissions},
            {"principal_id": "service:worker", "on_behalf_of_principal_id": "alice", "subject_permissions": item.permissions},
        ]
        every query in queries {
            input_data := object.union(query, {
                "workspace": "test-ns",
                "principal_groups": ["readers", item.group],
            })
            result := data.authz.has_permissions with input as input_data
                with data.authz.restricted_service_roles as {"service:model-metadata": "Updater"}
                with data.authz.principals as principals
                with data.authz.roles as roles
            result.allowed == false
            data.authz.has_permissions.allowed with input as input_data
                with data.authz.restricted_service_roles as {"service:model-metadata": "Updater"}
                with data.authz.principals as explicit_grants
                with data.authz.roles as roles
        }
    }
}
