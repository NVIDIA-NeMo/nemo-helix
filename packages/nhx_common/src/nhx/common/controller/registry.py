# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Built-in controller registrations shared by the runner and Auth."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ControllerRegistration:
    """Set service_identity when the controller authenticates as its registry name."""

    run_target: str
    service_identity: bool = False


MODEL_METADATA_CONTROLLER_NAME = "model-metadata"

BUILT_IN_CONTROLLERS = {
    "jobs": ControllerRegistration("nhx.core.jobs.controllers.main:run", service_identity=True),
    "models": ControllerRegistration("nhx.core.models.controllers.main:run", service_identity=True),
    MODEL_METADATA_CONTROLLER_NAME: ControllerRegistration(
        "nhx.core.models.controllers.metadata_main:run", service_identity=True
    ),
    "entities": ControllerRegistration("nhx.core.entities.controllers.main:run", service_identity=True),
}
