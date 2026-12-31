# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package authz_test

import data.authz
import future.keywords.if

# Test data for wildcard workspace scenarios (models API — avoids nested-entities deny for user principals)
wildcard_workspace_test_data := {
    "roles": {
        "Viewer": {
            "permissions": ["models.read", "models.list"]
        },
        "Editor": {
            "includes": ["Viewer"],
            "permissions": ["models.create", "models.update", "models.delete"]
        },
        "ServiceSystem": {
            "permissions": ["*"]
        }
    },
    "endpoints": {
        "/apis/models/v2/workspaces/{workspace}/models": {
            "get": {"direct": {"actor_perms": ["models.list"]}, "delegated": {"actor_perms": [], "subject_perms": ["models.list"]}},
            "head": {"direct": {"actor_perms": ["models.list"]}, "delegated": {"actor_perms": [], "subject_perms": ["models.list"]}},
            "post": {"direct": {"actor_perms": ["models.create"]}, "delegated": {"actor_perms": [], "subject_perms": ["models.create"]}}
        },
        "/apis/models/v2/workspaces/{workspace}/models/{name}": {
            "get": {"direct": {"actor_perms": ["models.read"]}, "delegated": {"actor_perms": [], "subject_perms": ["models.read"]}},
            "patch": {"direct": {"actor_perms": ["models.update"]}, "delegated": {"actor_perms": [], "subject_perms": ["models.update"]}},
            "delete": {"direct": {"actor_perms": ["models.delete"]}, "delegated": {"actor_perms": [], "subject_perms": ["models.delete"]}}
        }
    },
    "workspaces": {
        "test-workspace": {},
        "other-workspace": {}
    },
    "principals": {
        # Mirrors the platform seed: wildcard Viewer on "system" (see seeding.py)
        "*": {"workspaces": {"system": ["Viewer"]}},
        "viewer@test.com": {
            "workspaces": {"test-workspace": ["Viewer"]}
        },
        "multi-viewer@test.com": {
            "workspaces": {
                "test-workspace": ["Viewer"],
                "other-workspace": ["Viewer"]
            }
        },
        "no-access@test.com": {
            "workspaces": {}
        }
    }
}

# ============================================================================
# Test: Wildcard workspace "-" in path - allowed via the seeded "*" Viewer on "system"
# ============================================================================

test_wildcard_workspace_get_authenticated if {
    # Authenticated user with roles should be allowed to use GET with wildcard workspace
    result := data.authz.allow
        with input as {
            "principal_id": "viewer@test.com",
            "method": "GET",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == true
}

test_wildcard_workspace_head_authenticated if {
    # Authenticated user with roles should be allowed to use HEAD with wildcard workspace
    result := data.authz.allow
        with input as {
            "principal_id": "viewer@test.com",
            "method": "HEAD",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == true
}

test_wildcard_workspace_get_unauthenticated if {
    # Unauthenticated user should be denied even with wildcard workspace
    result := data.authz.allow
        with input as {
            "principal_id": "",
            "method": "GET",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == false
}

test_wildcard_workspace_get_authenticated_no_roles if {
    # A user with no role bindings is allowed only through the seeded "*" Viewer on "system"
    # (see wildcard_workspace_test_data); the service then filters the result.
    result := data.authz.allow
        with input as {
            "principal_id": "no-access@test.com",
            "method": "GET",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == true
}

# ============================================================================
# Test: Wildcard workspace should NOT work for write operations
# ============================================================================

test_wildcard_workspace_post_denied if {
    # POST with wildcard workspace should be denied (only GET/HEAD allowed with wildcard)
    result := data.authz.allow
        with input as {
            "principal_id": "viewer@test.com",
            "method": "POST",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == false
}

test_wildcard_workspace_put_denied if {
    # PATCH with wildcard workspace should be denied for non-service principals
    result := data.authz.allow
        with input as {
            "principal_id": "viewer@test.com",
            "method": "PATCH",
            "path": "/apis/models/v2/workspaces/-/models/my-model"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == false
}

test_wildcard_workspace_delete_denied if {
    # DELETE with wildcard workspace should be denied
    result := data.authz.allow
        with input as {
            "principal_id": "viewer@test.com",
            "method": "DELETE",
            "path": "/apis/models/v2/workspaces/-/models/my-model"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == false
}

# ============================================================================
# Test: Normal workspace access should still work
# ============================================================================

test_normal_workspace_get_authorized if {
    # GET on a specific workspace should work if user has access
    result := data.authz.allow
        with input as {
            "principal_id": "viewer@test.com",
            "method": "GET",
            "path": "/apis/models/v2/workspaces/test-workspace/models/my-model"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == true
}

test_normal_workspace_get_unauthorized if {
    # GET on a workspace user doesn't have access to should be denied
    result := data.authz.allow
        with input as {
            "principal_id": "viewer@test.com",
            "method": "GET",
            "path": "/apis/models/v2/workspaces/other-workspace/models/my-model"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == false
}

test_normal_workspace_post_authorized if {
    # POST on a specific workspace should work if user has Editor role
    result := data.authz.allow
        with input as {
            "principal_id": "editor@test.com",
            "method": "POST",
            "path": "/apis/models/v2/workspaces/test-workspace/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as {
            "editor@test.com": {
                "workspaces": {"test-workspace": ["Editor"]}
            }
        }

    result.allowed == true
}

# ============================================================================
# Test: Service principal bypass
# ============================================================================

test_service_principal_wildcard_workspace if {
    # Service principal should be allowed regardless of workspace
    result := data.authz.allow
        with input as {
            "principal_id": "service:entity-store",
            "method": "GET",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == true
}

test_service_principal_wildcard_workspace_post if {
    # Service principal should be allowed for write operations too
    result := data.authz.allow
        with input as {
            "principal_id": "service:entity-store",
            "method": "POST",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == true
}

# ============================================================================
# Test: Platform admin bypass
# ============================================================================

test_platform_admin_wildcard_workspace if {
    # Platform admin should be allowed regardless of workspace
    result := data.authz.allow
        with input as {
            "principal_id": "admin@test.com",
            "method": "GET",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as {
            "admin@test.com": {
                "workspaces": {"system": ["HelixAdmin"]}
            }
        }

    result.allowed == true
}

test_platform_admin_wildcard_workspace_post if {
    # Platform admin should be allowed for write operations too
    result := data.authz.allow
        with input as {
            "principal_id": "admin@test.com",
            "method": "POST",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as {
            "admin@test.com": {
                "workspaces": {"system": ["HelixAdmin"]}
            }
        }

    result.allowed == true
}

# ============================================================================
# Test: Edge cases
# ============================================================================

test_wildcard_workspace_multiple_workspace_roles if {
    # User with roles in multiple workspaces should be allowed
    result := data.authz.allow
        with input as {
            "principal_id": "multi-viewer@test.com",
            "method": "GET",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    result.allowed == true
}

test_wildcard_not_confused_with_real_workspace if {
    # Ensure "-" is treated as wildcard, not a failure to match workspace
    result := data.authz.allow
        with input as {
            "principal_id": "viewer@test.com",
            "method": "GET",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_workspace_test_data.roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_workspace_test_data.principals

    # Allowed via the seeded "*" Viewer on "system" (direct caller, route permission satisfied)
    result.allowed == true
}


# ============================================================================
# Test: "-" GET/HEAD enforces the route's declared permissions (checked in "system")
# ============================================================================

# Without the seeded wildcard binding, nobody holds models.list in "system" by default.
wildcard_unseeded_principals := object.remove(wildcard_workspace_test_data.principals, ["*"])

wildcard_enforcement_roles := object.union(wildcard_workspace_test_data.roles, {
    "NoList": {"permissions": ["models.read"]}
})

wildcard_enforcement_principals := object.union(wildcard_unseeded_principals, {
    "limited@test.com": {"workspaces": {"system": ["NoList"], "test-workspace": ["Viewer"]}},
    "system-lister@test.com": {"workspaces": {"system": ["Viewer"]}},
    "service:no-list": {"workspaces": {"system": ["NoList"]}},
    "service:lister": {"workspaces": {"system": ["Viewer"]}}
})

wildcard_get_allowed(principal_id, method, principals) := result.allowed if {
    result := data.authz.allow
        with input as {
            "principal_id": principal_id,
            "method": method,
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_enforcement_roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as principals
}

# Rego has no parameterized tests; this helper runs one case for both methods.
wildcard_methods_allowed(principal_id, principals) := {method |
    some method in ["GET", "HEAD"]
    wildcard_get_allowed(principal_id, method, principals) == true
}

test_wildcard_get_and_head_denied_for_user_without_list_permission_in_system if {
    wildcard_methods_allowed("viewer@test.com", wildcard_enforcement_principals) == set()
}

test_wildcard_get_denied_for_user_with_system_role_lacking_list_permission if {
    wildcard_get_allowed("limited@test.com", "GET", wildcard_enforcement_principals) == false
}

test_wildcard_get_allowed_for_user_with_list_permission_in_system if {
    wildcard_get_allowed("system-lister@test.com", "GET", wildcard_enforcement_principals) == true
}

test_wildcard_get_allowed_for_role_less_user_when_wildcard_viewer_seeded if {
    wildcard_get_allowed("no-access@test.com", "GET", wildcard_workspace_test_data.principals) == true
}

test_wildcard_get_and_head_denied_for_service_principal_lacking_list_permission if {
    wildcard_methods_allowed("service:no-list", wildcard_enforcement_principals) == set()
}

test_wildcard_get_allowed_for_service_principal_with_list_permission if {
    wildcard_get_allowed("service:lister", "GET", wildcard_enforcement_principals) == true
}

test_wildcard_get_allowed_for_service_principal_with_default_role if {
    # No explicit bindings means ServiceSystem ("*"), so existing internal callers keep working.
    wildcard_get_allowed("service:entity-store", "GET", wildcard_enforcement_principals) == true
}

test_wildcard_get_allowed_for_platform_admin_without_seeded_binding if {
    admins := object.union(wildcard_unseeded_principals, {"admin@test.com": {"workspaces": {"system": ["HelixAdmin"]}}})
    wildcard_get_allowed("admin@test.com", "GET", admins) == true
}

test_wildcard_get_allowed_without_declared_permissions if {
    # Control: a route with empty permissions is admitted by the separate `req_permissions == []`
    # rule, not by wildcard_list_permitted. The denial cases above cover routes that declare permissions.
    result := data.authz.allow
        with input as {
            "principal_id": "viewer@test.com",
            "method": "GET",
            "path": "/apis/open/v2/workspaces/-/things"
        }
        with data.authz.roles as wildcard_enforcement_roles
        with data.authz.endpoints as {
            "/apis/open/v2/workspaces/{workspace}/things": {
                "get": {"direct": {"actor_perms": []}, "delegated": {"actor_perms": [], "subject_perms": []}}
            }
        }
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_enforcement_principals

    result.allowed == true
}

test_wildcard_get_delegated_request_unchanged if {
    # Delegated requests are gated by selected_route_permissions_passed (actor permissions only).
    result := data.authz.allow
        with input as {
            "principal_id": "service:no-list",
            "on_behalf_of_principal_id": "viewer@test.com",
            "method": "GET",
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_enforcement_roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as wildcard_enforcement_principals

    result.allowed == true
}

# A verified group is not an internal service: a service-shaped group name must not pick up the
# implicit ServiceSystem role.
wildcard_group_get_allowed(groups, principals) := wildcard_group_allowed(groups, "GET", principals)

wildcard_group_allowed(groups, method, principals) := result.allowed if {
    result := data.authz.allow
        with input as {
            "principal_id": "user@test.com",
            "principal_groups": groups,
            "method": method,
            "path": "/apis/models/v2/workspaces/-/models"
        }
        with data.authz.roles as wildcard_enforcement_roles
        with data.authz.endpoints as wildcard_workspace_test_data.endpoints
        with data.authz.workspaces as wildcard_workspace_test_data.workspaces
        with data.authz.principals as principals
}

test_wildcard_get_denied_for_service_shaped_group_without_binding if {
    wildcard_group_get_allowed(["service:fake"], wildcard_enforcement_principals) == false
}

test_wildcard_get_allowed_for_group_with_list_permission_in_system if {
    principals := object.union(wildcard_enforcement_principals, {"team-a": {"workspaces": {"system": ["Viewer"]}}})
    wildcard_group_get_allowed(["team-a"], principals) == true
}

test_wildcard_get_and_head_allowed_for_service_shaped_group_with_explicit_binding if {
    principals := object.union(wildcard_enforcement_principals, {"service:team": {"workspaces": {"system": ["Viewer"]}}})
    wildcard_group_allowed(["service:team"], "GET", principals) == true
    wildcard_group_allowed(["service:team"], "HEAD", principals) == true
}

test_wildcard_get_and_head_allowed_for_service_shaped_group_with_helix_admin if {
    principals := object.union(wildcard_enforcement_principals, {"service:admins": {"workspaces": {"system": ["HelixAdmin"]}}})
    wildcard_group_allowed(["service:admins"], "GET", principals) == true
    wildcard_group_allowed(["service:admins"], "HEAD", principals) == true
}


test_wildcard_get_and_head_combine_explicit_service_shaped_group_grants if {
    roles := object.union(wildcard_enforcement_roles, {"ListOnly": {"permissions": ["models.list"]}})
    principals := {"listers": {"workspaces": {"system": ["ListOnly"]}}}
    bound_principals := object.union(principals, {"service:readers": {"workspaces": {"system": ["NoList"]}}})
    contract := {"direct": {"actor_perms": ["models.list", "models.read"]}}
    endpoints := {"/apis/models/v2/workspaces/{workspace}/models": {"get": contract, "head": contract}}

    every method in ["GET", "HEAD"] {
        request := {
            "principal_id": "user@test.com",
            "principal_groups": ["listers", "service:readers"],
            "method": method,
            "path": "/apis/models/v2/workspaces/-/models",
        }
        denied := data.authz.allow with input as request
            with data.authz.roles as roles
            with data.authz.endpoints as endpoints
            with data.authz.principals as principals
        denied.allowed == false
        allowed := data.authz.allow with input as request
            with data.authz.roles as roles
            with data.authz.endpoints as endpoints
            with data.authz.principals as bound_principals
        allowed.allowed == true
    }
}
