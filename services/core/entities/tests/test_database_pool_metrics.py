# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.integration
def test_entities_imported_before_instrumentation_exports_pool_usage() -> None:
    # SQLAlchemy instrumentation installs process-wide listeners.
    script = Path(__file__).parent / "resources" / "check_database_pool_metrics.py"
    subprocess.run([sys.executable, script], check=True, timeout=30)
