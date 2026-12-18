# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in, model-free SDK acceptance or read-only verification of a driver Job."""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/nemo-evals/examples"))
from deepswe_gym.execution import WORKSPACE, manual_timing, run_golden  # noqa: E402

pytestmark = [
    pytest.mark.feature("deepswe-gym"),
    pytest.mark.platform("kubernetes"),
    pytest.mark.external_network,
    pytest.mark.timeout(manual_timing(0, 0, 600).pytest_timeout_s),
]


def test_smoke_golden(client, request, tmp_path, record_property):
    """Keep writes explicit. Never publish inputs or acquire a Kubernetes claim."""
    if request.config.getoption("--workspace") != WORKSPACE:
        pytest.fail("Use --workspace deepswe-e2e")
    report = os.environ.get("DEEPSWE_REPORT")
    submit = os.environ.get("DEEPSWE_DIAGNOSTIC") == "1"
    if submit == bool(report):
        pytest.fail("Choose exactly one of DEEPSWE_DIAGNOSTIC=1 or DEEPSWE_REPORT")
    try:
        result = run_golden(
            client.with_workspace(WORKSPACE),
            Path(os.environ["DEEPSWE_APPROVAL"]),
            os.environ["DEEPSWE_APPROVAL_SHA256"],
            os.environ["DEEPSWE_RUN_ID"],
            os.environ["DEEPSWE_PROFILE"],
            tmp_path,
            report=Path(report) if report else None,
        )
    except Exception as error:
        # HTTP exceptions and assertion locals may include private workspace data.
        pytest.fail(f"Golden verification failed ({type(error).__name__})", pytrace=False)
    for key in ("job_id", "attempt_id", "checkpoint_count", "conclusive", "solved"):
        record_property(key, result[key])
    assert result["checkpoint_count"] == result["conclusive"] == result["solved"] == 3
