# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Controlled JUnit outcomes for the Datadog dashboard validation branch."""

import os
from time import sleep

import pytest


@pytest.fixture
def scenario_setup() -> bool:
    """Supply a fixture setup error for the controlled failure run."""
    if os.environ.get("DASHBOARD_SCENARIO") == "dashboard-fail":
        raise RuntimeError("Intentional fixture setup error for dashboard validation")
    return True


class TestDashboardScenario:
    def test_dashboard_scenario_passes(self) -> None:
        sleep(0.025)

    def test_dashboard_scenario_assertion(self) -> None:
        assert os.environ.get("DASHBOARD_SCENARIO") != "dashboard-fail", (
            "Intentional assertion failure for dashboard validation"
        )

    def test_dashboard_scenario_setup(self, scenario_setup: bool) -> None:
        assert scenario_setup

    @pytest.mark.skip(reason="Intentional skipped case for dashboard validation")
    def test_dashboard_scenario_skips(self) -> None:
        pass
