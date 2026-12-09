# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from nhx.core.jobs.controllers.backends.base import JobBackend
from nhx.core.jobs.controllers.backends.registry import BACKEND_LOADERS, BackendKey


@pytest.mark.parametrize("key", list(BACKEND_LOADERS), ids=lambda key: f"{key.provider}-{key.backend}")
def test_backend_loader_returns_job_backend(key: BackendKey) -> None:
    assert issubclass(BACKEND_LOADERS[key](), JobBackend)
