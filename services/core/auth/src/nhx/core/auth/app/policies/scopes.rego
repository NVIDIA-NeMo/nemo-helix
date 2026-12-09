# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package authz

import data.authz.allow
import data.authz.has_permissions
import data.authz.has_role

import future.keywords.if
import future.keywords.in

import data.authz.extract_scopes
import data.common.endpoint_scan
import data.common.normalize_endpoint
import data.common.req_method_lower

# Scope Checking Helpers
#
# This module provides helper functions for OAuth2 scope validation.
# Scopes provide coarse-grained authorization at the API level, while
# permissions provide fine-grained authorization at the resource level.
#
# Configured NeMo API scope families (`area:action`) are enforced, while
# OIDC/provider-specific scopes (openid, profile, email, offline_access,
# dotted scopes, provider URNs, multi-colon provider values, or unconfigured
# one-colon values such as external:read) are ignored for authorization.
#
# Direct OIDC access grants must authorize the endpoint. Other credentials
# can rely on role permissions when they carry no NeMo API scopes.

scope_family(scope) := family if {
	parts := split(scope, ":")
	count(parts) == 2
	family := parts[0]
	family != ""
	parts[1] != ""
}

is_platform_scope(scope) if {
	family := scope_family(scope)
	configured_scope_family(family)
}

# O(1) lookup in `data.authz.scope_families`, derived from the endpoints by app/scope_families.py.
# Do not scan data.authz.endpoints here: the cost grows with every route.
configured_scope_family(family) if {
	data.authz.scope_families[family]
}

request_platform_scopes := [scope |
	scope := extract_scopes[_]
	is_platform_scope(scope)
]

scope_check_passed if {
	req_has_required_scopes(request_platform_scopes)
}

scope_check_passed if {
	object.get(input, "require_api_scope", false) == false
	count(request_platform_scopes) == 0
}

# Get required scopes for an endpoint/method combination
get_required_scopes(path, method) := scopes if {
	endpoint := normalize_endpoint(path, method)
	method_lower := lower(method)
	scopes := data.authz.endpoints[endpoint][method_lower].scopes
} else := []

# Check if user has at least one of the required scopes (variant 1: no scopes provided)
# Returns true if provided_scopes is null (optional scope mechanism)
has_required_scopes(path, method, provided_scopes) if {
	provided_scopes == null
}

# Check if user has at least one of the required scopes (variant 2: no scopes required)
# Returns true if no scopes are required for the endpoint
has_required_scopes(path, method, provided_scopes) if {
	required_scopes := get_required_scopes(path, method)
	count(required_scopes) == 0
}

# Check if user has at least one of the required scopes (variant 3: validate provided scopes)
# Returns true if user has at least one of the required scopes
# This function assumes provided_scopes is defined (not undefined)
has_required_scopes(path, method, provided_scopes) if {
	required_scopes := get_required_scopes(path, method)
	some required_scope in required_scopes
	required_scope in provided_scopes
}

# Cached required-scopes for the request endpoint (mirror of
# get_required_scopes(extract_path, extract_method), but using the memoized endpoint).
req_required_scopes := scopes if {
	scopes := data.authz.endpoints[endpoint_scan][req_method_lower].scopes
} else := []

req_has_required_scopes(provided_scopes) if {
	count(req_required_scopes) == 0
}

req_has_required_scopes(provided_scopes) if {
	some required_scope in req_required_scopes
	required_scope in provided_scopes
}
