# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Built-in service import targets shared by the platform runner and Auth."""

BUILT_IN_SERVICES: dict[str, str] = {
    "hello-world": "nhx.hello_world.main:service",
    "studio": "nhx.studio.main:service",
    "auth": "nhx.core.auth.main:service",
    "jobs": "nhx.core.jobs.main:service",
    "files": "nhx.core.files.main:service",
    "guardrails": "nhx.guardrails.main:service",
    "intake": "nhx.intake.main:service",
    "entities": "nhx.core.entities.main:service",
    "secrets": "nhx.core.secrets.main:service",
    "models": "nhx.core.models.main:service",
    "inference-gateway": "nhx.core.inference_gateway.main:service",
}
