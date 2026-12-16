# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration tests start Intake exactly as production does, ATIF pool warm-up included."""

import pytest


@pytest.fixture(autouse=True)
def no_atif_ingest_prewarm() -> None:
    """Override the unit-test cold pool: keep the production warm-up here."""
    return None
