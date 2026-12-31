# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package authz_test

import future.keywords.if

test_restricted_service_matches_named_parameters_and_call_type if {
	actor := "service:model-metadata"
	operation := {
		"allowed_restricted_services": [actor],
		"restricted_service_constraints": {actor: {
			"direct": [{"name": "one", "workspace": "system"}, {"name": "two", "workspace": "default"}],
			"delegated": [{"workspace": "shared"}],
		}},
	}
	endpoints := {"/apis/example/{name}/workspaces/{workspace}": {"get": operation}}
	request := {"principal_id": actor, "method": "GET", "path": "/apis/example/one/workspaces/system"}
	data.authz.restricted_service_route_allowed(actor) with input as request with data.authz.endpoints as endpoints
	other := object.union(request, {"path": "/apis/example/one/workspaces/default"})
	not data.authz.restricted_service_route_allowed(actor) with input as other with data.authz.endpoints as endpoints
	delegated := object.union(request, {"on_behalf_of_principal_id": "alice"})
	not data.authz.restricted_service_route_allowed(actor) with input as delegated with data.authz.endpoints as endpoints
	shared := object.union(delegated, {"path": "/apis/example/one/workspaces/shared"})
	data.authz.restricted_service_route_allowed(actor) with input as shared with data.authz.endpoints as endpoints
}

test_restricted_service_matches_complete_path if {
	actor := "service:model-metadata"
	every example in [
		["-/{trailing_uri:path}", "trailing_uri", "-/"],
		["-/{path:path}", "path", "-/"],
		["{path:path}", "path", ""],
	] {
		template := concat("", ["/apis/example/{workspace}/", example[0]])
		base := concat("", ["/apis/example/system/", example[2]])
		operation := {
			"allowed_restricted_services": [actor],
			"restricted_service_constraints": {actor: {"direct": [
				{"workspace": "system", example[1]: "v1"},
				{"workspace": "system", example[1]: "v2/models"},
			]}},
		}
		endpoints := {template: {"get": operation}}
		every suffix in ["v1", "v2/models"] {
			request := {"principal_id": actor, "method": "GET", "path": concat("", [base, suffix])}
			data.authz.restricted_service_route_allowed(actor) with input as request with data.authz.endpoints as endpoints
		}
		every suffix in ["v1/chat/completions", "v1?other", "v1/", "v2", "v2/models/private", "v2//models"] {
			request := {"principal_id": actor, "method": "GET", "path": concat("", [base, suffix])}
			not data.authz.restricted_service_route_allowed(actor) with input as request with data.authz.endpoints as endpoints
		}
	}
}

test_structured_suffix_binds_individual_parameters if {
	template := "/apis/example/{workspace}/-/v1/{model}/{action}"
	request := {"method": "GET", "path": "/apis/example/system/-/v1/one/run"}
	data.authz.restricted_path_params == {"workspace": "system", "model": "one", "action": "run"} with input as request
		with data.authz.endpoints as {template: {"get": {}}}
}

test_endpoint_ranking_counts_inline_parameters if {
	literal := "/apis/items/part-1.25"
	parameterized := "/apis/items/part-{item:float}"
	operations := {
		literal: {"get": {"direct": {"actor_perms": []}}},
		parameterized: {
			"get": {"direct": {"actor_perms": []}},
			"post": {"direct": {"actor_perms": []}},
		},
	}
	data.common.normalize_endpoint(literal, "GET") == literal with data.authz.endpoints as operations
	data.common.normalize_endpoint(literal, "POST") == parameterized with data.authz.endpoints as operations
	data.common.normalize_endpoint("/apis/items/part-2.50", "GET") == parameterized with data.authz.endpoints as operations
}
