# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package plugin_callbacks_test

import data.authz
import future.keywords.if
import future.keywords.in

actor := "service:plugin-phoenix"
generation := "aaaaaaaa-1111-4222-8333-444444444444"
role := concat(":", ["PluginCallback", actor, generation, "demo"])
req := {"principal_id": actor, "verified_plugin_installation_id": generation, "path": "/apis/intake/v2/workspaces/demo/spans", "method": "GET", "scopes": ["intake:read"]}
principals := {actor: {"workspaces": {"demo": [role, "Editor"], "system": ["HelixAdmin"]}}, "*": {"workspaces": {"demo": ["Editor"]}}, "admin": {"workspaces": {"system": ["HelixAdmin"]}}}
grant := {"service_only": true, "permissions": ["intake.spans.list"]}

test_retired_sidecar_denied_even_with_matching_proof_and_role if {
	result := authz.allow with input as req with data.authz.principals as principals with data.authz.roles as {role: grant}
	not result.allowed
}

test_intake_write_and_unscoped_paths_are_not_implied_by_read if {
	every change in [
		{"method": "POST", "path": "/apis/intake/v2/workspaces/demo/ingest/spans", "scopes": ["intake:write"]},
		{"path": "/apis/intake/v2/workspaces/demo/spans/groups"},
		{"path": "/apis/intake/v2/workspaces/other/spans"},
		{"path": "/apis/intake/v2/workspaces/-/spans"},
		{"path": "/unmatched"},
		{"path": "/apis/entities/v2/workspaces"},
		{"verified_plugin_installation_id": "bbbbbbbb-1111-4222-8333-444444444444"},
		{"verified_plugin_installation_id": true},
		{"on_behalf_of_principal_id": "admin"},
		{"principal_id": "service:agent", "on_behalf_of_principal_id": actor},
		{"scopes": ["intake:write"]},
	] {
		result := authz.allow with input as object.union(req, change) with data.authz.scope_families as {"intake": true} with data.authz.principals as principals with data.authz.roles as {role: grant}
		not result.allowed
	}
}

test_no_ambient_authority_when_grant_missing_or_malformed if {
	no_proof := authz.allow with input as object.remove(req, {"verified_plugin_installation_id"}) with data.authz.principals as principals with data.authz.roles as {role: grant}
	not no_proof.allowed
	revoked := authz.allow with input as req with data.authz.principals as {} with data.authz.roles as {role: grant}
	not revoked.allowed
	every bad in [{}, {"service_only": false, "permissions": ["intake.spans.list"]}, {"service_only": true, "permissions": ["*"]}, object.union(grant, {"includes": ["ServiceSystem"]})] {
		result := authz.allow with input as req with data.authz.principals as principals with data.authz.roles as {role: bad}
		not result.allowed
	}
}

test_callback_role_cannot_be_transferred_to_another_holder_or_workspace if {
	bindings := {"service:other": {"workspaces": {"demo": [role]}}, "ordinary-user": {"workspaces": {"demo": [role]}}, actor: {"workspaces": {"other": [role]}}}
	every change in [{"principal_id": "service:other"}, {"principal_id": "ordinary-user"}, {"path": "/apis/intake/v2/workspaces/other/spans"}] {
		result := authz.allow with input as object.union(req, change) with data.authz.principals as bindings with data.authz.roles as {role: grant}
		not result.allowed
	}
}

test_callback_permission_queries_use_the_same_ceiling if {
	result := authz.has_permissions with input as object.union(req, {"workspaces": ["demo", "other", "-"], "actor_permissions": ["intake.spans.list"]}) with data.authz.principals as principals with data.authz.roles as {role: grant}
	result.allowed_workspaces == []
	every change in [
		{"permissions": ["intake.spans.list", "intake.ingest.create"]},
		{"actor_permissions": ["intake.spans.list"], "subject_permissions": ["intake.spans.list"]},
		{"permissions": ["other/intake.spans.list"]},
		{"actor_permissions": ["intake.ingest.create"], "actor_aliases": ["admin"]},
		{"on_behalf_of_principal_id": "admin", "permissions": ["intake.spans.list"]},
	] {
		query := object.union(object.union(req, {"workspace": "demo"}), change)
		response := authz.has_permissions with input as query with data.authz.principals as principals with data.authz.roles as {role: grant}
		not response.allowed
	}
	res := authz.has_role with input as object.union(req, {"workspace": "system", "role": "HelixAdmin"}) with data.authz.principals as principals
	not res.has_role
}
