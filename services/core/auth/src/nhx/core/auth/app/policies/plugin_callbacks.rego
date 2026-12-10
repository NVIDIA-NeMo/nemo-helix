# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package common

import data.authz.extract_on_behalf_of_principal_id
import data.authz.extract_principal_id
import future.keywords.if
import future.keywords.in

# This service prefix belongs to installed community workloads, not platform services.
# In particular, an absent or revoked binding must never restore ServiceSystem.
plugin_principal(id) if startswith(id, "service:plugin-")

plugin_identity_request if plugin_principal(extract_principal_id)
plugin_identity_request if plugin_principal(extract_on_behalf_of_principal_id)

# Authority lives in the normal policy roles and workspace bindings, not in
# request-supplied permission lists. The identity proof must identify the exact
# installation. Merely setting a service header is not an installation proof.
plugin_callback_role(workspace) := role_name if {
	actor := extract_principal_id
	plugin_principal(actor)
	request_caller_kind == "service_principal"
	extract_on_behalf_of_principal_id == ""
	workspace != ""
	workspace != "-"
	generation := input.verified_plugin_installation_id
	is_string(generation)
	regex.match("^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$", generation)
	role_name := concat(":", ["PluginCallback", actor, generation, workspace])
	role_name in data.authz.principals[actor].workspaces[workspace]
	role := data.authz.roles[role_name]
	role.service_only == true
	count(object.get(role, "includes", [])) == 0
	is_array(role.permissions)
	not "*" in role.permissions
}

plugin_callback_permissions(workspace, required) if {
	role_name := plugin_callback_role(workspace)
	is_array(required)
	count(required) > 0
	every p in required {
		is_string(p)
		not contains(p, "/")
		p in data.authz.roles[role_name].permissions
	}
}
