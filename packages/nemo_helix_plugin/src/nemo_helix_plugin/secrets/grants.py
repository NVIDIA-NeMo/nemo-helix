# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which Secret values a Job's workload access token may read.

The Jobs controller sets each step's grant under the ``secrets`` service attributes: every Secret the step declares,
keyed by ``workspace/name``, with the ID it had when the Job was authorized. Auth signs it into the step's workload
access token like any Job grant, and the Secrets service serves a workload token a Secret's value only when the grant
lists that Secret under its current ID.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Self

from nemo_helix_plugin.auth import ServiceAttributes
from pydantic import BaseModel, JsonValue, ValidationError

SECRETS_SERVICE = "secrets"


class ReadableSecretsGrant(BaseModel):
    """The Secrets whose values a Job step's workload token may read, as ``workspace/name`` mapped to the Secret's ID.

    The ID is ``None`` only for a Secret with no stored entity, the platform's environment-backed default NGC API key.
    """

    readable: dict[str, str | None] = {}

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

    def allows(self, workspace: str, name: str, secret_id: str | None) -> bool:
        key = f"{workspace}/{name}"
        return key in self.readable and self.readable[key] == secret_id
