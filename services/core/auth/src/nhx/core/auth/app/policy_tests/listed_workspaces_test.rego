# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package authz_test

import data.authz
import future.keywords.if

listed_workspaces_test_data := {
	"roles": {
		"Viewer": {"permissions": ["models.read", "models.list"]},
		"JobRunner": {"permissions": ["jobs.logs.create"]},
		"ServiceSystem": {"permissions": ["*"]},
	},
	"endpoints": {"/apis/models/v2/workspaces/{workspace}/models": {"get": {
		"direct": {"actor_perms": ["models.list"]},
		"delegated": {"actor_perms": [], "subject_perms": ["models.list"]},
	}}},
	"workspaces": {"mine": {}, "default": {}, "jobs-only": {}},
	"principals": {
		"*": {"workspaces": {"system": ["Viewer"]}},
		"user@test.com": {"workspaces": {"mine": ["Viewer"], "default": ["Viewer"], "jobs-only": ["JobRunner"]}},
		"service:models": {"workspaces": {}},
	},
}

list_across(principal, extra) := result if {
	request := object.union(
		{"principal_id": principal, "method": "GET", "path": "/apis/models/v2/workspaces/-/models"},
		extra,
	)
	result := authz.allow with input as request
		with data.authz.roles as listed_workspaces_test_data.roles
		with data.authz.endpoints as listed_workspaces_test_data.endpoints
		with data.authz.workspaces as listed_workspaces_test_data.workspaces
		with data.authz.principals as listed_workspaces_test_data.principals
}

test_listed_workspaces_keep_permitted_ones_in_order if {
	result := list_across("user@test.com", {"listed_workspaces": ["default", "jobs-only", "unknown", "mine"]})
	result.allowed == true
	result.listed_workspaces == ["default", "mine"]
}

test_listed_workspaces_never_include_the_all_workspaces_marker if {
	result := list_across("user@test.com", {"listed_workspaces": ["-", "mine"]})
	result.listed_workspaces == ["mine"]
}

test_listed_workspaces_check_the_subject_when_delegated if {
	result := list_across("service:models", {
		"on_behalf_of_principal_id": "user@test.com",
		"listed_workspaces": ["mine", "jobs-only"],
	})
	result.allowed == true
	result.listed_workspaces == ["mine"]
}

test_no_listed_workspaces_without_the_input if {
	result := list_across("user@test.com", {})
	result.allowed == true
	not "listed_workspaces" in object.keys(result)
}

test_malformed_listed_workspaces_are_left_out if {
	every invalid in ["mine", ["mine", 1], {}] {
		result := list_across("user@test.com", {"listed_workspaces": invalid})
		result.allowed == true
		not "listed_workspaces" in object.keys(result)
	}
}
