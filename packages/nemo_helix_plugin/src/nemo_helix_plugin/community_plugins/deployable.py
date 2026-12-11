# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Version 2 authoring and review types. These are not installed registry records."""

from __future__ import annotations

import hashlib
import re
from typing import Annotated, Literal, Self

from nemo_helix_plugin.auth.workload_delegations import SYSTEM_WORKSPACE
from nemo_helix_plugin.community_plugins.registry import (
    BundleSpec,
    EndpointDeclaration,
    EndpointMapping,
    NavigationItem,
    PluginIdentity,
    StudioSidecar,
    WorkspaceSecretCredential,
    canonical_json,
    path_segments,
    validate_remote_url,
    validate_routes,
)
from nemo_helix_plugin.entity_naming import NAME_PATTERN
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


def static_path(value: str) -> str:
    if value != "/" and any("{" in segment for segment in path_segments(value)):
        raise ValueError("Expected a literal absolute path")
    return value


def context_path(value: str) -> str:
    if value.startswith("/") or "{" in value:
        raise ValueError("Dockerfile must be a literal path relative to the build context")
    path_segments("/" + value)
    return value


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$", max_length=63)]
AssetURL = Annotated[str, Field(max_length=2048), AfterValidator(validate_remote_url)]
StaticPath = Annotated[str, AfterValidator(static_path)]


class PinnedAsset(Spec):
    url: AssetURL
    sha256: Digest


class ImageSource(Spec):
    image: str = Field(
        pattern=r"^(?:[a-z0-9.-]+(?::[0-9]+)?/)?(?:[a-z0-9]+(?:[._-]+[a-z0-9]+)*/)*[a-z0-9]+(?:[._-]+[a-z0-9]+)*(?::[\w.-]+)?@sha256:[a-f0-9]{64}$",
        max_length=512,
    )


class FilesetContext(Spec):
    fileset: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*$", max_length=256)
    dockerfile: Annotated[str, AfterValidator(context_path)] = "Dockerfile"


class ArchiveContext(PinnedAsset):
    dockerfile: Annotated[str, AfterValidator(context_path)] = "Dockerfile"


class BuildSource(Spec):
    build: FilesetContext | ArchiveContext


class WheelInstall(Spec):
    wheel: PinnedAsset


class BootSource(Spec):
    boot: WheelInstall


class EnvName(Spec):
    name: str = Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$", max_length=128)


class EnvSetting(EnvName):
    value: str = Field(max_length=8192, repr=False)


class SecretBinding(EnvName):
    secret_name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")


class RuntimeComponent[E: EnvName](Spec):
    source: ImageSource | BuildSource | BootSource
    env: tuple[E, ...] = Field(default=(), max_length=128)
    secrets: tuple[SecretBinding, ...] = Field(default=(), max_length=128)

    @model_validator(mode="after")
    def distinct_names(self) -> Self:
        names = [item.name for item in (*self.env, *self.secrets)]
        if len(names) != len(set(names)):
            raise ValueError("Environment and secret bindings must have distinct names")
        return self


class ApiComponent[E: EnvName](RuntimeComponent[E]):
    port: int = Field(strict=True, ge=1, le=65535)
    health: StaticPath
    replicas: int = Field(default=1, strict=True, ge=1)


class ControllerComponent[E: EnvName](RuntimeComponent[E]):
    replicas: int = Field(default=1, strict=True, ge=1, le=1)


class PluginTask(Spec):
    name: Name
    source: ImageSource
    command: tuple[Annotated[str, Field(min_length=1, max_length=4096)], ...] = Field(min_length=1, max_length=128)


class Components[E: EnvName](Spec):
    api: ApiComponent[E] | None = None
    controller: ControllerComponent[E] | None = None
    tasks: tuple[PluginTask, ...] = Field(default=(), max_length=128)

    @model_validator(mode="after")
    def validate_components(self) -> Self:
        if not (self.api or self.controller or self.tasks):
            raise ValueError("At least one deployable component is required")
        if len({task.name for task in self.tasks}) != len(self.tasks):
            raise ValueError("Task names must be unique")
        return self


class ApiTarget(Spec):
    component: Literal["api"]
    path: str


class ComponentMapping(EndpointDeclaration):
    upstream: ApiTarget

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        self.validate_target_path(self.upstream.path)
        return self


class ComponentBundle(Spec):
    component: Literal["api"]
    path: StaticPath
    sha256: Digest
    sidecar: StudioSidecar

    @property
    def revision(self) -> str:
        return hashlib.sha256(self.sha256.encode() + canonical_json(self.sidecar)).hexdigest()


class DeployablePlugin[E: EnvName](PluginIdentity):
    components: Components[E]
    permissions: tuple[
        Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*(?:\.[a-z][a-z0-9-]*)+$", max_length=160)], ...
    ] = Field(default=(), max_length=128)
    callback_workspaces: tuple[Annotated[str, Field(pattern=re.compile(NAME_PATTERN))], ...] = Field(
        default=(),
        max_length=128,
        # Existing v2 snapshots without this field must retain their consent digest.
        exclude_if=lambda workspaces: not workspaces,
        description="Temporary upper bound on this service identity's callback grants. Empty grants none. Does not grant users access or restrict where the plugin is installed.",
    )
    endpoints: tuple[EndpointMapping | ComponentMapping, ...] = Field(default=(), max_length=256)
    bundle: BundleSpec | ComponentBundle | None = None
    navigation: tuple[NavigationItem, ...] = Field(default=(), max_length=32)
    credential: WorkspaceSecretCredential | None = None

    @model_validator(mode="after")
    def check_targets(self) -> Self:
        validate_routes(self.endpoints, self.credential)
        if not self.components.api and (
            isinstance(self.bundle, ComponentBundle) or any(isinstance(e, ComponentMapping) for e in self.endpoints)
        ):
            raise ValueError("A component target requires an API component")
        if len(set(self.permissions)) != len(self.permissions):
            raise ValueError("Requested permissions must be unique")
        if self.callback_workspaces and not self.permissions:
            raise ValueError("callback_workspaces requires callback permissions")
        if SYSTEM_WORKSPACE in self.callback_workspaces or len(set(self.callback_workspaces)) != len(
            self.callback_workspaces
        ):
            raise ValueError("Callback workspaces must be distinct, non-system workspaces")
        return self


class DeploymentManifest[E: EnvName](Spec):
    schema_version: int = Field(strict=True, ge=2, le=2)
    plugin: DeployablePlugin[E]


def review_manifest(manifest: DeploymentManifest[EnvSetting]) -> tuple[DeploymentManifest[EnvName], str]:
    digest = hashlib.sha256(canonical_json(manifest)).hexdigest()
    bindings = {"env": {"__all__": {"value"}}}
    public = manifest.model_dump(
        by_alias=True, exclude={"plugin": {"components": {"api": bindings, "controller": bindings}}}
    )
    return DeploymentManifest[EnvName].model_validate(public), digest
