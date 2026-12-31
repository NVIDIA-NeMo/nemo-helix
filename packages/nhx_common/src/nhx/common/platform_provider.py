# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Registration for the built-in NVIDIA Build provider."""

from dataclasses import dataclass

from nemo_helix_plugin.models.types import CreateModelProviderRequest
from nhx.common.config import get_platform_config


@dataclass(frozen=True)
class PlatformProvider:
    workspace: str
    name: str
    host_url: str
    secret_name: str

    def registration(self) -> CreateModelProviderRequest:
        return CreateModelProviderRequest(name=self.name, host_url=self.host_url, api_key_secret_name=self.secret_name)

    def uses_platform_secret(self) -> bool:
        return get_platform_config().ngc_api_key_secret == f"{self.workspace}/{self.secret_name}"


NVIDIA_BUILD = PlatformProvider(
    workspace="system", name="nvidia-build", host_url="https://integrate.api.nvidia.com", secret_name="ngc-api-key"
)
PLATFORM_SEED = "service:platform-seed"
