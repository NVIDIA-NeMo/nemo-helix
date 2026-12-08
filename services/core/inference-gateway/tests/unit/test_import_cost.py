# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys

import pytest

SERVICE_STARTUP = """
from nhx.core.inference_gateway.main import service
service.get_routers()
import nhx.core.inference_gateway.api.middleware_registry
"""


@pytest.mark.parametrize("heavy_module", ["openai", "anthropic"])
def test_inference_gateway_startup_does_not_load_provider_sdks(heavy_module: str) -> None:
    probe = f"import sys\n{SERVICE_STARTUP}\nprint({heavy_module!r} in sys.modules)"
    result = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "False"
