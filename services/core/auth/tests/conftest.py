# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test configuration for auth service."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from nhx.core.auth.app.embedded_pdp import engine
from nhx.testing.blockbuster import blockbuster_fixture

# Enable BlockBuster to detect blocking calls in async code
blockbuster = blockbuster_fixture(autouse=True)


@pytest.fixture
def auth_config():
    """Fixture for auth service config."""
    from nhx.core.auth.config import AuthConfig

    return AuthConfig()


@pytest.fixture
def static_authz_data() -> dict[str, Any]:
    """Load the static authorization data."""
    path = Path(__file__).parent.parent / "src/nhx/core/auth/assets/static-authz.yaml"
    with open(path) as f:
        return yaml.safe_load(f)


@pytest.fixture
def reset_policy() -> Iterator[None]:
    """Reset the embedded PDP's process-wide policy state around a test.

    Modules that load policy through the module-level engine apply it with
    ``pytestmark = pytest.mark.usefixtures("reset_policy")``.
    """
    engine._reset_policy_state_for_testing()
    yield
    engine._reset_policy_state_for_testing()
