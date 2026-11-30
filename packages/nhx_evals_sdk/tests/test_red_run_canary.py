# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


def test_red_run_canary() -> None:
    """Deliberate failure: proves this unit-test leg still fails the run. Reverted in this PR."""
    raise AssertionError("red-run canary (packages/nhx_evals_sdk/tests)")
