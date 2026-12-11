# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import hashlib


def role_binding_name(principal: str, workspace: str, role: str) -> str:
    """Stable IAM resource name, including after a soft revoke and reactivation."""
    digest = hashlib.sha256(f"{principal}:{workspace}:{role}".encode()).hexdigest()
    return f"rb-{digest[:24]}"
