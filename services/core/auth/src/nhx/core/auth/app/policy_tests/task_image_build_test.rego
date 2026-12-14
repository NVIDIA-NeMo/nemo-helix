# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package authz_test

import data.authz
import future.keywords.if
import future.keywords.in

build_actor := "system:serviceaccount:helix:jobs"

build_principals := {
	build_actor: {"workspaces": {"default": ["TaskImageBuildRunner"]}},
	"creator": {"workspaces": {"default": ["BuildSubmitter"], "other": ["BuildSubmitter"]}},
	"viewer": {"workspaces": {"default": ["Viewer"]}},
}

# The entities routes send the entity type from the path as the authorization target.
build_input(method, path, actor, subject) := {
	"method": method,
	"path": path,
	"target": {"service": "entities", "entity_type": split(path, "/")[7]},
	"principal_id": actor,
	"on_behalf_of_principal_id": subject,
	"verified_workload_delegation": true,
	"nhx_workload_job": "task-image-build-ad2465ec926c415d-5",
	"nhx_workload_workspace": "default",
	"scopes": ["platform:read", "platform:write"],
}

build_input_allowed(request_input) := allowed if {
	result := authz.allow with input as request_input
		with data.authz.principals as build_principals
		with data.authz.roles.BuildSubmitter as {"permissions": ["evaluator.tasks.read", "evaluator.tasks.image-builds.create"]}
		with data.authz.scope_families as {"entities": true, "platform": true}
	allowed := result.allowed
}

build_request_allowed(method, path, actor, subject) := build_input_allowed(build_input(method, path, actor, subject))

test_task_image_build_runner_reads_inputs_and_updates_build if {
	every path in ["task/example", "task_revision", "task_image_build/build-1"] {
		build_request_allowed("GET", sprintf("/apis/entities/v2/workspaces/default/entities/%s", [path]), build_actor, "creator")
	}
	build_request_allowed("PUT", "/apis/entities/v2/workspaces/default/entities/task_image_build/by-id/build-id", build_actor, "creator")
}

test_task_image_build_runner_grant_is_limited if {
	not build_request_allowed("GET", "/apis/entities/v2/workspaces/default/entities/task/example", build_actor, "")
	not build_request_allowed("GET", "/apis/entities/v2/workspaces/default/entities/task/example", build_actor, "viewer")
	not build_request_allowed("GET", "/apis/entities/v2/workspaces/default/entities/task/example", "system:serviceaccount:helix:unbound", "creator")
	not build_request_allowed("GET", "/apis/entities/v2/workspaces/other/entities/task/example", build_actor, "creator")
	not build_request_allowed("GET", "/apis/entities/v2/workspaces/default/entities/role_binding/example", build_actor, "creator")
	not build_request_allowed("PUT", "/apis/entities/v2/workspaces/default/entities/task/by-id/task-id", build_actor, "creator")
	not build_request_allowed("DELETE", "/apis/entities/v2/workspaces/default/entities/task_image_build/by-id/build-id", build_actor, "creator")
}

test_task_image_build_runner_needs_a_build_job_token if {
	request_input := build_input("GET", "/apis/entities/v2/workspaces/default/entities/task/example", build_actor, "creator")
	every invalid_context in [
		{"verified_workload_delegation": false},
		{"nhx_workload_job": "some-other-job"},
		{"nhx_workload_job": ""},
		{"nhx_workload_workspace": "other"},
		{"nhx_workload_workspace": ""},
	] {
		not build_input_allowed(object.union(request_input, invalid_context))
	}
}
