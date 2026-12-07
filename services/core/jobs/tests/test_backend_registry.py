# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nhx.core.jobs.controllers.backends.base import JobBackend
from nhx.core.jobs.controllers.backends.registry import BackendKey, backend_registry


@pytest.mark.parametrize("key", list(backend_registry), ids=lambda key: f"{key.provider}-{key.backend}")
def test_backend_registry_path_resolves_to_job_backend(key: BackendKey) -> None:
    assert issubclass(backend_registry[key], JobBackend)


def test_backend_registry_membership_matches_registered_keys() -> None:
    assert BackendKey("cpu", "missing") not in backend_registry
    assert BackendKey("cpu", "docker") in backend_registry
