# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which Secret values a Job's workload access token may read.

The Jobs controller sets each step's grant under the ``secrets`` service attributes: the ``workspace/name`` of every
Secret the step declares. Auth signs it into the step's workload access token like any Job grant, and the Secrets
service serves a workload token a Secret's value only when the grant lists that Secret.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Self

from nemo_helix_plugin.auth import ServiceAttributes
from pydantic import BaseModel, JsonValue, ValidationError

SECRETS_SERVICE = "secrets"


class ReadableSecretsGrant(BaseModel):
    """The Secrets, as ``workspace/name``, whose values a Job step's workload token may read."""

    readable: list[str] = []

    @classmethod
    def from_service_attributes(cls, attributes: Mapping[str, JsonValue] | None) -> Self:
        """The grant in a token's ``secrets`` service attributes; an empty one when they are missing or malformed."""
        try:
            return cls.model_validate(attributes or {})
        except ValidationError:
            return cls()

    def service_attributes(self) -> ServiceAttributes:
        """The ``secrets`` entry of a step's service attributes."""
        return {SECRETS_SERVICE: self.model_dump(mode="json")}

    def allows(self, workspace: str, name: str) -> bool:
        return f"{workspace}/{name}" in self.readable
