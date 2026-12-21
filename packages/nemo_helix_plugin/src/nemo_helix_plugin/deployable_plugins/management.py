# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire types for reviewing and registering manifests. No authored env values in responses."""

from typing import Annotated, Literal

from nemo_helix_plugin.deployable_plugins.deployable import AssetURL, DeploymentManifest, Digest, EnvName
from pydantic import BaseModel, ConfigDict, Field, JsonValue, RootModel


class ManifestSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: AssetURL


class InstallRequest(ManifestSource):
    manifest_sha256: Digest
    consent: Annotated[bool, Field(strict=True)]
    deploy: bool = Field(
        default=False,
        strict=True,
        description="Explicitly launch the approved image API on the configured local Docker executor.",
    )


class ManifestReview(BaseModel):
    manifest: DeploymentManifest[EnvName]
    manifest_sha256: Digest


class InstallationView(ManifestReview):
    """Display only. Enabled describes operator intent, not workload readiness."""

    enabled: bool
    revision: str = Field(description="Opaque precondition for mutating this exact installation revision.")
    workload_status: Literal["registered", "pending", "stopping", "disabled", "ready", "failed"] = "registered"


class PluginJSONBody(RootModel[dict[str, JsonValue]]):
    """The JSON object passed to a declared write endpoint (no platform envelope)."""


class EnableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(strict=True)
    if_revision: str = Field(min_length=1, max_length=128)


class InstallationPrecondition(BaseModel):
    if_revision: str = Field(min_length=1, max_length=128)
