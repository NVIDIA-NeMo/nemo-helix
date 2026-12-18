# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operator configuration for the builder: the ``builder:`` section, or ``NEMO_BUILDER_*``.

How a build runs is set here, never in the request.
"""

from __future__ import annotations

import logging
from typing import Any, ClassVar, Literal, Self

from nemo_builder_plugin.identity import (
    PLATFORM_PATTERN,
    ImageIdentityError,
    Platform,
    normalize_registry,
    platform_name,
    validate_registry_host,
    validate_repository,
)
from nemo_helix_plugin.config import NemoConfig
from nemo_helix_plugin.refs import parse_entity_ref
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    field_validator,
    model_validator,
)

logger = logging.getLogger(__name__)


def _registry_host(value: str) -> str:
    if "/" in value:
        raise ValueError(f"registry must be a host without a path, got {value!r}; the path goes in the repository")
    try:
        return validate_registry_host(value)
    except ImageIdentityError as exc:
        raise ValueError(f"registry must be a host, optionally with a port, got {value!r}") from exc


def _secret_ref(value: str | None) -> str | None:
    """Refuse a platform secret name Jobs can't resolve: ``name`` (the submitting workspace's) or ``workspace/name``."""
    if value is not None:
        # The placeholder workspace only lets a bare name parse; the submitting workspace is known at submit.
        parse_entity_ref(value, default_workspace="submitting-workspace")
    return value


class SandboxCacheConfig(BaseModel):
    """Each workspace's build cache, on the work volume: the layers its builds made and the base images they pulled.

    A build reads it, and its cached layers stand in for the ``RUN``, ``COPY`` and ``ADD`` steps whose inputs match.
    Only the sandbox's own trusted containers write it: a build stages the layers it made, and a later sandbox,
    before any Dockerfile runs, verifies them and adds the ones the cache doesn't hold yet.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="Read and fill the cache. False builds every step in full.")
    ttl_hours: int = Field(
        default=336,
        gt=0,
        description="How long a cached layer is used for after it was built, and kept for: two weeks by default.",
    )
    max_bytes: int | None = Field(
        default=None,
        gt=0,
        description=(
            "The most cached layers one workspace keeps, in bytes; past it, the oldest go first. Null keeps them for "
            "`ttl_hours` whatever their size. Base images aren't counted."
        ),
    )


class SandboxConfig(BaseModel):
    """The pods a build's Dockerfiles run in.

    Where they run isn't set here: they run in the build step's namespace, on the work volume and nodes of
    the fetch step's Jobs execution profile. From the environment, the section is one JSON value,
    ``NEMO_BUILDER_SANDBOX``: only its one-word fields can be set on their own.
    """

    model_config = ConfigDict(extra="forbid")

    image: str | None = Field(
        default=None,
        description=(
            "The kaniko image the sandbox runs. Unset, the release's own `nhx-kaniko`, from `platform.image_registry` "
            "at `platform.image_tag`. Another needs `/kaniko/executor` and a shell at `/busybox/sh`, and must take "
            "the osscontainertools fork's `--credential-helpers` flag, which Chainguard's fork doesn't have."
        ),
    )
    cpu: str = Field(default="2", description="CPU for each sandbox: its request and its limit.")
    memory: str = Field(default="8Gi", description="Memory for each sandbox: its request and its limit.")
    ephemeral_storage: str = Field(
        default="20Gi",
        description="Ephemeral storage for each sandbox, its request and its limit: kaniko unpacks each base image into it.",
    )
    dns_nameservers: list[str] = Field(
        default_factory=lambda: ["8.8.8.8", "1.1.1.1"],
        description=(
            "Resolvers the sandbox uses instead of cluster DNS, so a network policy can block every cluster address."
        ),
    )
    cache: SandboxCacheConfig = Field(default_factory=SandboxCacheConfig)


class RemoteConfig(BaseModel):
    """A build service outside the cluster, with `backend: remote`. The builder names no service: the step
    image holds its client, and `settings` holds what that client needs."""

    model_config = ConfigDict(extra="forbid")

    registry: str = Field(description="Host of the registry the service publishes every image to.")
    repository: str = Field(description="The one repository, on `registry`, the service publishes every image to.")
    profile: str = Field(description="The Jobs execution profile, provider `cpu`, the build step runs on.")
    image: str = Field(description="The step image: it holds the service's client and calls `step_main`.")
    command: list[str] = Field(min_length=1, description="The step image's command.")
    credential_secret: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The platform secret holding the service's credential, which the step gets in its environment: "
            "`<workspace>/<name>`, or a bare name read from the submitting workspace. Null for a step that uses its "
            "own identity, such as Workload Identity."
        ),
    )
    per_workspace: bool = Field(
        default=True,
        description=(
            "Publish each image under `<repository>/<workspace>/<set>/<name>`, as the in-cluster backend does, so "
            "registry access can be granted per workspace. Set false for a service that publishes only to "
            "`repository` itself: every workspace's images then share it, told apart by tag."
        ),
    )
    platforms: list[str] = Field(
        default_factory=lambda: ["linux/amd64"], min_length=1, description="The platforms the service builds."
    )
    build_timeout_seconds: int = Field(
        default=1800, gt=0, description="How long one image may build before the step cancels it."
    )
    settings: dict[str, str] = Field(
        default_factory=dict,
        description="Passed unread to the service's client: an endpoint, project or bucket, say. Never a secret.",
    )

    _registry = field_validator("registry")(_registry_host)
    _credential_secret = field_validator("credential_secret")(_secret_ref)

    @field_validator("repository")
    @classmethod
    def _repository_is_a_path(cls, value: str) -> str:
        return validate_repository(value.strip("/"))

    @field_validator("platforms")
    @classmethod
    def _platform_names(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(str(Platform.parse(platform)) for platform in value))


class BuilderConfig(NemoConfig):
    """Configuration for container image builds, in this cluster or by a remote build service."""

    plugin_name: ClassVar[str] = "builder"
    plugin_description: ClassVar[str] = (
        "Container image builds for NeMo Helix, in-cluster or by a remote build service."
    )

    backend: Literal["in-cluster", "remote"] = Field(
        default="in-cluster",
        description="Where images are built: `in-cluster`, in sandboxes in this cluster; or `remote`, by the build service that `builder.remote` names.",
    )
    remote: RemoteConfig | None = Field(
        default=None, description="The build service `backend: remote` uses. Unset refuses every remote submit."
    )
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)

    fetch_profile: str = Field(
        default="build-fetch",
        description=(
            "The Jobs execution profile, provider `cpu` on `kubernetes_job`, the fetch step runs on. The sandboxes use "
            "its work volume (`storage.pvc_name`) and nodes. All three profiles must name one namespace, and the push "
            "step's the same work volume."
        ),
    )
    control_profile: str = Field(
        default="build-control",
        description="The one the build step runs on, which starts the sandboxes.",
    )
    push_profile: str = Field(
        default="build-push",
        description="The one the push step runs on, the only step that holds the registry credential and signing key.",
    )

    max_concurrent_builds: int | None = Field(
        default=None,
        deprecated=True,
        description=(
            "Deprecated and ignored since 0.11: Jobs caps builds now. Set the build profiles' `max_active_jobs` "
            "instead, which the Helm chart's `builder.maxConcurrentBuilds` does."
        ),
    )

    registry: str | None = Field(
        default=None,
        description=(
            "Host of the registry every image is published to, with an optional port; prefix it with `http://` "
            "for plain HTTP. Unset refuses every submit."
        ),
    )
    repository_prefix: str = Field(
        default="",
        description=(
            "Path every image is published under, before `<workspace>/`. For GAR, `<project>/<repository>`; "
            "for Artifactory, the repository key."
        ),
    )
    _registry_plain_http: bool = PrivateAttr(default=False)

    @model_validator(mode="wrap")
    @classmethod
    def _registry_scheme(cls, data: Any, handler: ModelWrapValidatorHandler[Self]) -> Self:
        plain_http = False
        if isinstance(data, dict) and isinstance(data.get("registry"), str):
            scheme, separator, host = data["registry"].partition("://")
            if separator:
                if scheme not in ("http", "https"):
                    raise ValueError(
                        f"registry must be a host, optionally prefixed with http:// or https://, got {scheme}://"
                    )
                plain_http = scheme == "http"
                data = {**data, "registry": host}
        config = handler(data)
        config._registry_plain_http = plain_http
        return config

    @property
    def registry_plain_http(self) -> bool:
        return self._registry_plain_http

    @field_validator("registry")
    @classmethod
    def _registry_is_a_host(cls, value: str | None) -> str | None:
        return None if value is None else _registry_host(value)

    @field_validator("repository_prefix")
    @classmethod
    def _prefix_is_a_repository_path(cls, value: str) -> str:
        value = value.strip("/")
        return validate_repository(value) if value else value

    default_platform: str = Field(
        default="linux/amd64",
        pattern=PLATFORM_PATTERN,
        description=(
            "The platform a build or copy is for when its request names none, as `os/architecture`. Set it to your "
            "nodes' architecture: `linux/arm64` for a cluster on Apple silicon, such as Docker Desktop on a Mac. "
            "Changing it doesn't rebuild task images evals already has: request their builds with `rebuild` set."
        ),
    )

    import_registries: list[str] = Field(
        default_factory=lambda: ["docker.io", "ghcr.io", "nvcr.io", "quay.io"],
        description=(
            "Registries a build may copy a published image from, as hosts. A copy from any other registry is "
            "refused with `409`. Empty refuses every copy. Images are read anonymously, so only public ones copy."
        ),
    )

    _default_platform_name = field_validator("default_platform", mode="before")(platform_name)

    @field_validator("import_registries")
    @classmethod
    def _import_registries_are_hosts(cls, value: list[str]) -> list[str]:
        try:
            return sorted({normalize_registry(host) for host in value})
        except ImageIdentityError as exc:
            raise ValueError(f"import_registries must be registry hosts: {exc}") from exc

    # The push step's credentials: platform secrets in the submitting workspace, which Jobs reads as the
    # submitter and gives the push step as environment variables. A workspace without them can't build.
    # Null turns one off for the whole deployment.
    registry_username_secret: str | None = Field(
        default="builder-registry-username",
        min_length=1,
        description=(
            "The platform secret holding the username the push step logs in to `registry` with. Null, with "
            "`registry_password_secret`, pushes without logging in, which only a registry open to anonymous "
            "pushes allows."
        ),
    )
    registry_password_secret: str | None = Field(
        default="builder-registry-password",
        min_length=1,
        description="The platform secret holding that username's password or token.",
    )
    signing_key_secret: str | None = Field(
        default="builder-signing-key",
        min_length=1,
        description=(
            "The platform secret holding the PEM private key, EC or RSA and unencrypted, the push step signs "
            "every image with. Its public half is what the workspace's images verify against. Null publishes "
            "images unsigned."
        ),
    )

    @model_validator(mode="after")
    def _warn_max_concurrent_builds(self) -> Self:
        # Read from the field set, not the attribute: reading a deprecated field warns on every read.
        if "max_concurrent_builds" in self.model_fields_set:
            logger.warning(
                "builder.max_concurrent_builds is deprecated and ignored: set the build profiles' max_active_jobs "
                "instead (the Helm chart's builder.maxConcurrentBuilds does)"
            )
        return self

    _secrets = field_validator("registry_username_secret", "registry_password_secret", "signing_key_secret")(
        _secret_ref
    )

    @model_validator(mode="after")
    def _credential_is_whole(self) -> Self:
        if (self.registry_username_secret is None) != (self.registry_password_secret is None):
            raise ValueError("registry_username_secret and registry_password_secret are set together, or both null")
        return self
