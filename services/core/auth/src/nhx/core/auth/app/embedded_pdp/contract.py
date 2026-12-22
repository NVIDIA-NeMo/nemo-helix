# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Common embedded policy entrypoints (also the order used by the WASM build)."""

ENTRYPOINT_MAP = {"allow": 0, "has_permissions": 1, "has_role": 2}


class PolicyEngineError(Exception):
    """No trustworthy authorization decision could be obtained."""
