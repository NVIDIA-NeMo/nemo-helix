# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Frozen sandbox policy a taskset run carries in its plan.

Contract module (M1 story 5). The operator config that produces the policy lives in
``nemo_evals.config``; ``resolve_sandbox_policy`` is M2 story 0's slice of M2 story 3's
resolver: it picks a profile by name (the operator's default when the request names none) and
applies the request's resource overrides within the profile's ceilings.
"""

import ipaddress
import re
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ResourceClass = Literal["cpu", "gpu"]

PINNED_IMAGE_REF_PATTERN = r"@sha256:[0-9a-f]{64}$"
"""An image reference pinned by digest: ``registry/repo@sha256:<64 lowercase hex>``."""


class OpenSandboxClientSettings(BaseModel):
    """Client tuning per sandbox profile (operator config, M2 story 3). No server address, no key."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_timeout_s: float = Field(
        default=960.0, gt=0, description="Must exceed the server's sandbox_create_timeout_seconds."
    )
    use_server_proxy: bool = Field(
        default=True, description="Reach execd through the server; Jobs pods can't reach sandbox pod IPs."
    )


class OpenSandboxConnection(OpenSandboxClientSettings):
    """Where dispatchers reach the OpenSandbox server.

    Domain and protocol are copied from the platform's ``sandbox_*`` config at submit; Jobs injects
    the API key into every Job pod, so the plan never names it.
    """

    domain: str = Field(
        min_length=1,
        description=(
            "Platform `sandbox_server_domain` at submit: in-cluster Service DNS, no scheme. The dispatcher "
            "fails if the live injected OPEN_SANDBOX_DOMAIN differs."
        ),
    )
    protocol: Literal["http", "https"] = "http"


class ResourceOverrides(BaseModel):
    """Request-level resource overrides; beat task.toml ``[environment]`` in the agent sandbox only.

    A separate verifier keeps task.toml's resources. Field names match task.toml (M2 story 3).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    cpus: int | None = Field(default=None, gt=0)
    memory_mb: int | None = Field(default=None, gt=0)
    storage_mb: int | None = Field(default=None, gt=0)


_HOST_LABEL = re.compile(r"^[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?$")


def check_egress_target(target: str) -> str:
    """A host, ``*.`` wildcard, IP or CIDR as an ``egress_allow`` entry, in its canonical spelling.

    Hostnames are lowercased and lose a trailing dot; an IP or CIDR is written the way ``ipaddress`` prints it. A
    wildcard is ``*.`` followed by a hostname, and an entry that would allow every destination (a bare ``*``, a
    ``/0`` range) is refused.

    Raises:
        ValueError: The entry isn't one of those: it is empty, carries a scheme, path, port or whitespace, or
            would allow every destination.
    """
    entry = target.strip().rstrip(".").lower()
    try:
        network = ipaddress.ip_network(entry, strict=False)
    except ValueError:
        pass
    else:
        if network.prefixlen == 0:
            raise ValueError(f"egress host {target!r} would allow every destination")
        return entry if "/" not in entry else str(network)
    name = entry[2:] if entry.startswith("*.") else entry
    if not name or not all(_HOST_LABEL.match(label) for label in name.split(".")):
        raise ValueError(f"egress host {target!r} must be a hostname, *.wildcard, IP or CIDR: no scheme, path or port")
    return entry


class SandboxSelection(ResourceOverrides):
    """``execution.sandbox``: an operator sandbox profile by name, and overrides within its ceilings.

    Resource, lifetime and timeout overrides stay within the profile's maximums. ``egress_allow`` adds hosts to
    the profile's, so it widens what the run's sandboxes may reach: submit asks for the restricted-profile
    permission whenever it's set, whatever the profile.
    """

    profile: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Name of an operator sandbox profile: the sandbox's isolation and egress rules and its resource "
            "ceilings. Omit for the operator's default profile."
        ),
        examples=["harbor-standard"],
    )
    egress_allow: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,  # an unset field stays out of the request, so its digest is unchanged
        description=(
            "Hosts added to the profile's egress_allow for this run: hostname, *.wildcard, IP or CIDR, no port. "
            "Never replaces the profile's hosts. Needs the restricted-profile permission, since it widens egress."
        ),
    )
    max_sandbox_lifetime_s: int | None = Field(
        default=None,
        gt=0,
        exclude_if=lambda value: value is None,  # unset stays out of the request, so its digest is unchanged
        description="Shorter sandbox TTL than the profile's; above it, or below its scoring reserve, is refused.",
    )
    unschedulable_after_s: int | None = Field(
        default=None,
        gt=0,
        exclude_if=lambda value: value is None,
        description="Shorter unschedulable timeout than the profile's; above it is refused.",
    )

    @field_validator("egress_allow")
    @classmethod
    def _egress_entries(cls, hosts: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(check_egress_target(host) for host in hosts))


class ResolvedHarborSandboxPolicy(BaseModel):
    """The sandbox profile submit chose, copied into the plan so config edits never reach a running run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: str = Field(min_length=1, description="Profile name, for display and provenance.")
    restricted: bool = Field(
        default=False,
        description=(
            "The operator marked the profile restricted when the run was submitted, so submit checked the "
            "caller's permission to use it. Recorded for audit; nothing reads it after submit."
        ),
    )
    # The backend settings stay out of a plan while they hold their defaults, so an OpenSandbox run's plan reads
    # exactly as before backends existed, and a task Job on an older dispatcher image still loads it.
    backend: str | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="The registered sandbox backend the run's sandboxes use; None means the OpenSandbox server.",
    )
    backend_options: dict[str, Any] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description="The backend's settings, from the profile. Never a credential's value.",
    )
    platform_egress: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="The backend's sandboxes use their platform's network rules, from the profile.",
    )
    connection: OpenSandboxConnection | None = Field(
        default=None, description="Where dispatchers reach the OpenSandbox server; None on a backend."
    )
    egress_allow: tuple[str, ...] = Field(description="Operator (Helm) hosts: always applied.")
    request_egress_allow: tuple[str, ...] = Field(
        default=(), description="execution.sandbox.egress_allow, kept apart for provenance."
    )
    agent_channel: tuple[str, ...] = Field(
        default=(), description="Hosts a no-network or allowlist task's sandbox may also reach (operator config)."
    )
    agent_setup_egress: tuple[str, ...] = Field(
        default=(), description="Hosts the sandbox may also reach during the agent's setup() only (operator config)."
    )
    override_task_egress: bool = False
    allow_task_egress_extension: bool = False
    resource_overrides: ResourceOverrides = ResourceOverrides()
    max_cpus: int | None = None
    max_memory_mb: int | None = None
    max_storage_mb: int | None = None
    enforce_disk_limit: bool = Field(description="Cap each sandbox's ephemeral storage at its storage_mb.")
    max_disk_mb: int | None = Field(description="Clamp on that disk limit; None applies storage_mb as given.")
    max_gpus: int = Field(default=0, ge=0, description="Most GPUs a sandbox may request; 0 refuses GPU tasks.")
    gpu_types: tuple[str, ...] = Field(default=(), description="GPU types the profile's sandboxes get.")
    egress_verification: Literal["off", "default_action", "strict"] | None = Field(
        default=None,
        description=(
            "How each OpenSandbox sandbox's egress is read back after it's created. None on a backend, which applies "
            "the rules itself, so a backend run's plan never claims a check that doesn't happen."
        ),
    )
    max_sandbox_lifetime_s: int = Field(ge=1)
    scoring_reserve_s: int = Field(ge=0)
    unschedulable_after_s: int = Field(ge=1)
    stale_attempt_cleanup_timeout_s: int = Field(ge=1)
    image_reference_mode: Literal["digest", "tag"] = "digest"

    @model_validator(mode="after")
    def _one_place_to_run(self) -> Self:
        """Check the policy says exactly one place the run's sandboxes go, with only that place's settings.

        Plans frozen before backends existed name only an OpenSandbox connection, so they still load.

        Raises:
            ValueError: The policy names both an OpenSandbox connection and a backend, or neither, or carries
                settings for the other one.
        """
        if (self.backend is None) == (self.connection is None):
            raise ValueError(
                "a sandbox policy names either an OpenSandbox connection or a backend, not both or neither"
            )

        if self.backend is None and (self.backend_options or self.platform_egress):
            raise ValueError("backend_options and platform_egress need a backend")

        # Only OpenSandbox reads a sandbox's egress back, so only an OpenSandbox plan says how it does.
        if (self.backend is None) != (self.egress_verification is not None):
            raise ValueError("egress_verification is set for an OpenSandbox connection, and only for one")
        return self


DEFAULT_SANDBOX_CPUS = 1
DEFAULT_SANDBOX_MEMORY_MB = 2048
"""What a sandbox gets when neither task.toml nor the request sets cpus or memory_mb: the OpenSandbox SDK's
own fallback for a create with no resources. Filled in explicitly, because the SDK applies it only when
no resource at all is set, and a disk limit alone would leave the sandbox without CPU or memory limits."""


def resource_defaults(policy: ResolvedHarborSandboxPolicy) -> dict[str, int]:
    """The ``cpus`` and ``memory_mb`` a sandbox gets when nothing sets them, capped by the profile's ceilings."""
    cpus, memory_mb = DEFAULT_SANDBOX_CPUS, DEFAULT_SANDBOX_MEMORY_MB
    if policy.max_cpus is not None:
        cpus = min(cpus, policy.max_cpus)
    if policy.max_memory_mb is not None:
        memory_mb = min(memory_mb, policy.max_memory_mb)
    return {"cpus": cpus, "memory_mb": memory_mb}
