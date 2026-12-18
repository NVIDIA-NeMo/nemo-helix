# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The config each build step receives, and where things live on the work volume.

No config carries a credential: ``push`` gets the workspace's, from the platform's Secrets service, in its environment.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import PurePosixPath

from pydantic import BaseModel, Field, field_validator, model_validator


class ContextSource(BaseModel):
    """One build context: a whole fileset or a directory within one, or a whole archive in a fileset or a directory
    within that.

    ``fileset`` is always ``<workspace>/<name>``, so no fileset's directory can nest inside another's.
    """

    fileset: str
    #: A tar archive in the fileset, which ``fetch`` unpacks. ``context_path`` is then a directory inside it.
    archive: str | None = None
    context_path: str | None = None

    @field_validator("fileset")
    @classmethod
    def _fileset_is_qualified(cls, value: str) -> str:
        workspace, _, name = value.partition("/")
        if not workspace or not name or "/" in name:
            raise ValueError(f"fileset must be qualified as <workspace>/<name>, got {value!r}")
        return value


def _relative(part: str) -> PurePosixPath:
    path = PurePosixPath(part)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{part!r} is not a relative path inside the work volume")
    return path


def _qualified(fileset: str) -> PurePosixPath:
    path = _relative(fileset)
    if len(path.parts) != 2:
        raise ValueError(f"{fileset!r} is not a qualified fileset reference, <workspace>/<name>")
    return path


@dataclass(frozen=True, slots=True)
class WorkLayout:
    """Where everything lives in one job's directory on the work volume."""

    root: PurePosixPath

    def fileset(self, name: str) -> PurePosixPath:
        return self.root / "context" / _qualified(name)

    @property
    def unpacked(self) -> PurePosixPath:
        return self.root / "unpacked"

    def archive(self, fileset: str, archive: str) -> PurePosixPath:
        """Where ``fetch`` unpacks an archive: apart from the fileset's own files, which may include the archive."""
        return self.unpacked / _qualified(fileset) / _relative(archive)

    @property
    def downloads(self) -> PurePosixPath:
        """Where ``fetch`` keeps an archive until it has unpacked it."""
        return self.root / "downloads"

    def context(self, source: ContextSource) -> PurePosixPath:
        if source.archive is not None:
            path = self.archive(source.fileset, source.archive)
        else:
            path = self.fileset(source.fileset)
        return path / _relative(source.context_path) if source.context_path else path

    @property
    def outputs(self) -> PurePosixPath:
        return self.root / "out"

    def output(self, image: str) -> PurePosixPath:
        """One image's OCI layout, by ``ContainerImage`` row name."""
        return self.outputs / _relative(image)


class FetchImport(BaseModel):
    """A published image to pull, unchanged, into its image's OCI layout slot."""

    image: str = Field(description="The `ContainerImage` row name.")
    ref: str = Field(description="`<registry>/<repository>@<manifest digest>`: the one manifest to pull.")
    platform: str


class FetchStepConfig(BaseModel):
    sources: list[ContextSource] = Field(
        default_factory=list, description="Each distinct source, once. An archive is listed once, to unpack whole."
    )
    imports: list[FetchImport] = Field(default_factory=list, description="Each image a copy pulls.")

    @model_validator(mode="after")
    def _fetches_something(self) -> FetchStepConfig:
        if not self.sources and not self.imports:
            raise ValueError("fetch needs a source or an import")
        return self


#: kaniko names each cache entry ``<prefix>:<cache key>``, a directory beside the path ``--cache-to`` gives.
CACHE_ENTRY_PREFIX = "k"


def workspace_cache_root(workspace: str) -> PurePosixPath:
    """The workspace's cache directory, relative to the work volume's root, apart from every job's directory.

    Hashed, since a workspace name may hold characters, such as ``..``, that a path must not.
    """
    return PurePosixPath("builder-cache") / f"ws-{hashlib.sha256(workspace.encode()).hexdigest()[:20]}"


@dataclass(frozen=True, slots=True)
class CacheLayout:
    """Where everything lives in one workspace's cache directory."""

    root: PurePosixPath

    @property
    def layers(self) -> PurePosixPath:
        """The verified layer cache: one OCI layout per entry, at ``layers/k:<cache key>``."""
        return self.root / "layers"

    @property
    def bases(self) -> PurePosixPath:
        """Base images, as kaniko's warmer writes them."""
        return self.root / "bases"

    @property
    def incoming(self) -> PurePosixPath:
        """Layers builds made, each sandbox's apart, until a promotion verifies them into ``layers``."""
        return self.root / "incoming"

    def staging(self, sandbox: str) -> PurePosixPath:
        return self.incoming / _relative(sandbox)


class SandboxCache(BaseModel):
    """The workspace's build cache, which ``supervise`` mounts into each sandbox."""

    root: str = Field(description="The workspace's cache directory, relative to the work volume's root.")
    promoter_image: str = Field(description="The image whose `nhx-build cache-promote` fills the layer cache.")
    ttl_hours: int = Field(gt=0)
    max_bytes: int | None = Field(default=None, gt=0)

    @field_validator("root")
    @classmethod
    def _root_is_relative(cls, value: str) -> str:
        return str(_relative(value))


class SandboxSpec(BaseModel):
    """How ``supervise`` builds the sandbox pod. All of it comes from operator config."""

    image: str = Field(description="The kaniko image.")
    work_pvc: str
    node_selector: dict[str, str]
    dns_nameservers: list[str]
    cpu: str
    memory: str
    #: Secrets the kubelet pulls the kaniko image with. Unset in a spec from before it existed: none.
    image_pull_secrets: list[str] = Field(default_factory=list)
    #: Unset in a spec from before it existed: neither requested nor limited.
    ephemeral_storage: str | None = None
    #: Unset in a spec from before it existed, or with the cache turned off: every step builds in full.
    cache: SandboxCache | None = None


class SandboxMount(BaseModel):
    """Files mounted read-only into a sandbox at ``target``, which the build's ``RUN`` instructions read there."""

    source: ContextSource
    target: str


class SandboxImage(BaseModel):
    image: str = Field(description="The `ContainerImage` row name.")
    platform: str
    dockerfile: str = Field(
        description="Dockerfile path, relative to the group's context, or absolute inside one of its mounts."
    )


class SandboxGroup(BaseModel):
    source: ContextSource
    #: Unset in a config from before mounts existed: none.
    mounts: list[SandboxMount] = Field(default_factory=list)
    images: list[SandboxImage] = Field(min_length=1)


class SuperviseStepConfig(BaseModel):
    sandbox: SandboxSpec
    groups: list[SandboxGroup] = Field(min_length=1)


#: Where ``push`` finds the workspace's registry credential and signing key, which Jobs fetches as the submitter.
REGISTRY_USERNAME_ENV = "NHX_BUILD_REGISTRY_USERNAME"
REGISTRY_PASSWORD_ENV = "NHX_BUILD_REGISTRY_PASSWORD"
SIGNING_KEY_ENV = "NHX_BUILD_SIGNING_KEY"


class PushImage(BaseModel):
    image: str = Field(description="The `ContainerImage` row name, which the builder's routes take.")
    system_ref: str = Field(description="`<registry>/<repository>:<system tag>`, which every build pushes.")
    caller_ref: str | None = Field(
        default=None, description="`<registry>/<repository>:<output.tag>`, when the spec names an output."
    )
    expected_digest: str | None = Field(
        default=None, description="For a copy, the digest its layout must have: the manifest it pulled."
    )

    @property
    def refs(self) -> list[str]:
        """Where the image is pushed: the caller's tag, when the spec names an output, then the system tag."""
        return [*([self.caller_ref] if self.caller_ref else []), self.system_ref]


class PushStepConfig(BaseModel):
    images: list[PushImage] = Field(min_length=1)
    registry: str = Field(description="The registry host. Every reference in `images` is on it.")
    plain_http: bool = Field(default=False, description="Reach the registry over plain HTTP.")
    log_in: bool = Field(
        default=True,
        description=f"Log in with `{REGISTRY_USERNAME_ENV}` and `{REGISTRY_PASSWORD_ENV}`; otherwise push anonymously.",
    )
    sign: bool = Field(default=True, description=f"Sign each image with `{SIGNING_KEY_ENV}`.")

    @model_validator(mode="after")
    def _every_ref_is_on_the_registry(self) -> PushStepConfig:
        """The credential is for ``registry`` only, so a reference elsewhere would push anonymously."""
        for image in self.images:
            for ref in image.refs:
                if not ref.startswith(f"{self.registry}/"):
                    raise ValueError(f"{ref} is not on {self.registry}")
        return self


#: Where the remote build step finds the build service's credential, when the deployment names one.
REMOTE_CREDENTIAL_ENV = "NHX_BUILD_REMOTE_CREDENTIAL"


class RemoteBuildImage(BaseModel):
    name: str = Field(description="The `ContainerImage` row name.")
    source: ContextSource
    platform: str
    registry: str
    repository: str
    tag: str = Field(description="The system tag the service publishes the image under.")
    labels: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda value: not value, description="The spec's `labels`."
    )


class RemoteBuildStepConfig(BaseModel):
    images: list[RemoteBuildImage] = Field(min_length=1)
    build_timeout_seconds: int = Field(gt=0)
    settings: dict[str, str] = Field(default_factory=dict, description="`builder.remote.settings`, for the client.")
    #: Whether a credential secret is configured: the step then refuses to run without it.
    uses_credential: bool = False
