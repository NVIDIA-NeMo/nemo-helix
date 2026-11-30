# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


def test_canary_fails_on_purpose() -> None:
    raise AssertionError("DO NOT MERGE: canary proving this integration group goes red")
