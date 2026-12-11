# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package common

import data.authz.extract_on_behalf_of_principal_id
import data.authz.extract_principal_id
import future.keywords.if

# Retired API sidecar identities must not fall back to ServiceSystem after migration.
plugin_principal(id) if startswith(id, "service:plugin-")
plugin_identity_request if plugin_principal(extract_principal_id)
plugin_identity_request if plugin_principal(extract_on_behalf_of_principal_id)
