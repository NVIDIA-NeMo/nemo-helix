# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys

SERVICE_STARTUP = """
from nhx.guardrails.main import service
service.get_routers()
"""


def test_guardrails_startup_does_not_load_openai() -> None:
    probe = f"import sys\n{SERVICE_STARTUP}\nprint('openai' in sys.modules)"
    result = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "False"
