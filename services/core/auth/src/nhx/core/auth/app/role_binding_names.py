# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Entity names for IAM role bindings."""

import hashlib


def generate_role_binding_name(principal: str, workspace: str, role: str) -> str:
    """Return the deterministic IAM entity name for a role binding."""
    composite_key = f"{principal}:{workspace}:{role}"
    hash_digest = hashlib.sha256(composite_key.encode()).hexdigest()[:24]
    return f"rb-{hash_digest}"
