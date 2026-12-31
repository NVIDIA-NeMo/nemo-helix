# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package authz_test

import future.keywords.if
import future.keywords.in

test_openshell_private_operations_only_admit_the_driver if {
	paths := [
		"/apis/secrets/v2/internal/openshell/bindings/access",
		"/apis/secrets/v2/workspaces/openshell-internal/internal/openshell/credentials",
		"/apis/secrets/v2/workspaces/openshell-internal/internal/openshell/credentials/access",
		"/apis/secrets/v2/workspaces/openshell-internal/internal/openshell/credentials/delete",
	]
	every path in paths {
		driver_request := {"principal_id": "service:openshell-credential-driver", "method": "POST", "path": path}
		allowed := data.authz.allow with input as driver_request
		delegated := data.authz.allow with input as object.union(driver_request, {"on_behalf_of_principal_id": "alice"})
		foreign := data.authz.allow with input as object.union(driver_request, {"principal_id": "service:other"})
		admin := data.authz.allow with input as object.union(driver_request, {"principal_id": "admin"})
			with data.authz.principals.admin as {"workspaces": {"system": ["HelixAdmin"]}}
		allowed.allowed
		not delegated.allowed
		not foreign.allowed
		not admin.allowed
	}
}

test_openshell_driver_can_verify_workload_state if {
	paths := [
		"/apis/jobs/v2/workspaces/apps/jobs/job",
		"/apis/jobs/v2/workspaces/apps/jobs/job/steps/run",
		"/apis/entities/v2/entities/attempt-id",
	]
	every path in paths {
		request := {"principal_id": "service:openshell-credential-driver", "method": "GET", "path": path}
		decision := data.authz.allow with input as request
		decision.allowed
	}
}
