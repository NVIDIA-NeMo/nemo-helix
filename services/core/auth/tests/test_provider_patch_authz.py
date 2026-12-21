# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Provider PATCH must carry the same admission rules as replacement PUT."""

from pathlib import Path

import pytest
import yaml
from nhx.core.auth.app.embedded_pdp import evaluate, set_policy_data
from nhx.core.auth.app.scope_families import with_scope_families


@pytest.mark.parametrize("role,allowed", [("Viewer", False), ("Editor", True)])
@pytest.mark.parametrize("method", ["PATCH", "PUT"])
def test_provider_patch_uses_existing_provider_update_permission(role, allowed, method):
    data = yaml.safe_load((Path(__file__).parents[1] / "src/nhx/core/auth/assets/static-authz.yaml").read_text())
    methods = data["authz"]["endpoints"]["/apis/models/v2/workspaces/{workspace}/providers/{name}"]
    assert methods["patch"] == methods["put"]
    data["authz"]["principals"] = {"user": {"workspaces": {"team": [role]}}}
    set_policy_data(with_scope_families(data))
    result = evaluate(
        "allow",
        {
            "principal_id": "user",
            "method": method,
            "path": "/apis/models/v2/workspaces/team/providers/provider",
        },
    )
    assert result["allowed"] is allowed
