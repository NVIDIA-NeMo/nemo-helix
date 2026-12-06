# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the delegated-permission tests: the shipped WASM policy and its data."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from nhx.core.auth.app.embedded_pdp import OPAPolicy
from nhx.core.auth.app.embedded_pdp.policy_wasm import ensure_embedded_policy_wasm
from nhx.core.auth.app.scope_families import with_scope_families

ASSETS = Path(__file__).parents[2] / "src/nhx/core/auth/assets"


@pytest.fixture
def policy_data() -> dict[str, Any]:
    # OPA policy documents are extensible JSON data at the evaluator boundary.
    data = yaml.safe_load((ASSETS / "static-authz.yaml").read_text())
    data["authz"]["principals"] = {
        "viewer": {"workspaces": {"private": ["Viewer"]}},
        "service:admin": {"workspaces": {"private": ["Admin"]}},
        "service:platform-admin": {"workspaces": {"system": ["HelixAdmin"]}},
    }
    data["authz"]["principals"].update(
        {
            "administrator": {"workspaces": {"private": ["Admin"]}},
            "platform-admin": {"workspaces": {"system": ["HelixAdmin"]}},
            "service:storage": {"workspaces": {"private": ["ServiceEntityStore"]}},
            "workload:powerful": {"workspaces": {"system": ["HelixAdmin"], "private": ["Admin"]}},
            "service:viewer": {"workspaces": {"private": ["Viewer"]}},
        }
    )
    return with_scope_families(data)


@pytest.fixture(scope="session")
def policy_wasm(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build current policy sources once, independent of checkout artifacts."""
    return ensure_embedded_policy_wasm(wasm_path=tmp_path_factory.mktemp("delegated-policy") / "policy.wasm")


@pytest.fixture
def policy(policy_data: dict[str, Any], policy_wasm: Path) -> OPAPolicy:
    policy = OPAPolicy(str(policy_wasm))
    policy.set_data(policy_data)
    return policy
