# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The interface every sandbox backend implements, so Harbor environments and Gym brokers can run on any of them without knowing which.

Callers describe what they want in a ``SandboxSpec`` and each backend translates it into its own API.
Callers hold opaque ``SandboxRef``s. Backends declare what they support in ``Capabilities`` and raise
``UnsupportedOperation`` instead of quietly doing less, so a task is never graded under conditions it
didn't ask for. Backends raise the errors in ``nhx_sandbox.core.errors``, never their SDK's own.

Some backends are managed services whose operator, not the caller, decides a sandbox's size, lifetime,
user and network. ``check`` lets a runner find out up front whether a task fits, and ``PlatformEgress``
lets a task accept network rules it can't set.

``nhx_sandbox.conformance`` turns this contract into tests, and every backend must pass them.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from enum import StrEnum
from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from nhx_sandbox.core.errors import UnsupportedOperation
from nhx_sandbox.egress import EgressPolicy
from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "AppliedEgress",
    "Capabilities",
    "EgressControl",
    "ExecRequest",
    "ExecResult",
    "HelperService",
    "Isolation",
    "PlatformEgress",
    "PortConnection",
    "PortConnector",
    "Resources",
    "SandboxBackend",
    "SandboxInfo",
    "SandboxPhase",
    "SandboxRef",
    "SandboxServices",
    "SandboxSpec",
    "ServiceAccess",
    "ServiceRole",
    "ServiceVolumeMount",
    "WorkloadNeeds",
    "WorkloadUser",
    "capability_refusals",
    "merged_env",
    "require_absolute_path",
    "require_egress_policy",
    "require_own_ref",
]


class SandboxPhase(StrEnum):
    """Where a sandbox is in its life, in terms every backend can report."""

    STARTING = "starting"
    """Being created; commands can't run yet."""
    READY = "ready"
    """Running and accepting commands. ``create`` returns once a sandbox gets here. Backends report
    this, not their own "running", because a container can be running before it accepts commands."""
    STOPPED = "stopped"
    """Deleted or exited; nothing more runs in it."""
    ERROR = "error"
    """Failed; ``SandboxInfo.detail`` says why."""
    UNKNOWN = "unknown"
    """The backend reported a state that doesn't map to any of these."""


class Isolation(StrEnum):
    """How strongly a backend separates the workload from the machine it runs on, weakest first.

    Runners use this to refuse untrusted code on a backend that is too weak for it. Compare levels
    with ``at_least``.
    """

    NONE = "none"
    """Ordinary processes on the caller's machine. For tests only."""
    CONTAINER = "container"
    """Namespaces and cgroups on a kernel shared with other workloads, with or without extra
    confinement such as seccomp or Landlock (runc, OpenShell)."""
    USERSPACE_KERNEL = "userspace_kernel"
    """A user-space kernel handles the workload's system calls, so it never talks to the host kernel
    directly (gVisor)."""
    VM = "vm"
    """A lightweight virtual machine with its own guest kernel (Kata Containers, Firecracker)."""

    def at_least(self, other: Isolation) -> bool:
        """Whether this level is as strong as ``other`` or stronger."""
        order = list(Isolation)
        return order.index(self) >= order.index(other)


class WorkloadUser(StrEnum):
    """Who a sandbox's workload runs as, which decides what a task's image must allow.

    An image built for one of these can fail under another. For example, a file owned by the
    image's ``USER`` isn't writable by a uid the platform picks.
    """

    IMAGE = "image"
    """The image's ``USER`` decides, as in Docker."""
    FIXED = "fixed"
    """One known uid, whatever the image says (OpenShell's Kubernetes driver uses 10001)."""
    ASSIGNED = "assigned"
    """A non-root uid the platform picks for each sandbox, which the caller can't predict (OpenShift)."""


class PlatformEgress(BaseModel):
    """A task's acceptance of the platform's own network rules, in place of an ``EgressPolicy``.

    Some backends can't set egress per sandbox; the platform applies the same rules to all of them,
    and callers can't read those rules back. Those backends refuse a regular ``EgressPolicy``, and
    backends that do set egress per sandbox refuse this marker. It lives on the task rather than in
    backend config, so a task's unknown network access is visible where the task is defined.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: str = Field(description="Why the task accepts the platform's rules, for logs and results.")


class Resources(BaseModel):
    """Limits on what one sandbox may use: caps, not reservations.

    ``disk_mib`` caps the sandbox's writable storage, so a task that fills its disk fails on its own
    instead of filling the node.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    cpu: float | None = Field(default=None, gt=0, description="CPU cores; `None` uses the backend's default.")
    memory_mib: int | None = Field(default=None, gt=0, description="Memory in MiB; `None` uses the backend's default.")
    disk_mib: int | None = Field(
        default=None, gt=0, description="Writable storage in MiB; `None` uses the backend's default."
    )
    gpus: int = Field(default=0, ge=0, description="Number of GPUs.")


ServiceRole = Literal["sidecar", "run_once", "after_main"]
"""When a helper container starts relative to the main container. Helpers start in the order they're listed.

* ``sidecar``: before the main container, and keeps running. With ``readiness``, the next container waits until
  it passes (Compose's ``service_healthy``); without, only until it starts.
* ``run_once``: runs to completion, and must exit 0, before the next container starts (Compose's
  ``service_completed_successfully``), such as a database migration or a seeder.
* ``after_main``: beside the main container, for a helper that depends on it. Nothing waits for it.
"""


class ServiceVolumeMount(BaseModel):
    """One of ``SandboxServices.volumes`` mounted into a container, which is how containers share files."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    volume: str = Field(min_length=1, description="The name of a volume in `SandboxServices.volumes`.")
    path: str = Field(pattern=r"^/", description="Where the volume appears in the container.")
    read_only: bool = Field(default=False, description="The container can read the volume but not write it.")


class HelperService(BaseModel):
    """One helper container next to the main one, such as a Compose service other than ``main``.

    It shares the main container's network, so each reaches the other by name. It runs its image's own start
    command unless ``command`` or ``args`` replace it; a caller reaches into it only through ``ServiceAccess``.
    A folder it writes outside its volumes belongs in ``writable_paths``, since its own filesystem may be read-only.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # A DNS label, since the name is also the helper's hostname.
    name: str = Field(
        pattern=r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$",
        description="The hostname the other containers reach it by; Compose's service name.",
    )
    image: str = Field(min_length=1, description="The helper's image, ideally pinned by digest.")
    role: ServiceRole = Field(default="sidecar", description="When it starts relative to the main container.")
    command: list[str] | None = Field(default=None, description="Replaces the image's `ENTRYPOINT`.")
    args: list[str] | None = Field(default=None, description="Replaces the image's `CMD`.")
    env: dict[str, str] = Field(
        default_factory=dict,
        description="The helper's environment. Backends may keep it where others can read it, so no secrets.",
    )
    ports: list[int] = Field(default_factory=list, description="Ports it listens on; unique across the sandbox.")
    readiness: list[str] | None = Field(
        default=None,
        description="A command, run in the helper, that exits 0 once it's ready (Compose's healthcheck).",
    )
    volume_mounts: list[ServiceVolumeMount] = Field(default_factory=list, description="The volumes it mounts.")
    shm_size_mib: int | None = Field(
        default=None,
        gt=0,
        description="Shared memory (`/dev/shm`) it needs, in MiB. A backend that can't give this much refuses it.",
    )
    # A need, not a mechanism: only the backend knows whether its helpers can already write there.
    writable_paths: tuple[Annotated[str, Field(pattern=r"^/")], ...] = Field(
        default=(),
        description=(
            "Folders the helper must be able to write beyond its volumes, such as one a caller collects artifacts "
            "from. A backend whose helpers have a writable filesystem needs to do nothing, so files the image "
            "ships there stay. A backend whose helpers have a read-only filesystem makes each folder writable its "
            "own way, such as by mounting an empty volume there, which hides files the image ships in it."
        ),
    )


class SandboxServices(BaseModel):
    """The helper containers of a multi-container sandbox, such as a Compose task's services, and what the main
    container gets from them.

    Only backends with ``capabilities.multi_container`` accept it. Each refuses in ``check`` what it can't honour
    rather than drop it, since a task that depends on a helper would otherwise score differently.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    volumes: list[str] = Field(
        default_factory=list,
        description="Volumes the containers can mount. Each starts empty and lives as long as the sandbox.",
    )
    services: list[HelperService] = Field(default_factory=list, description="The helpers, in start order.")
    main_env: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Environment for every command in the main container, such as a Compose file's `environment` for "
            "`main`. Backends keep it with the sandbox's definition, so no secrets."
        ),
    )
    main_volume_mounts: list[ServiceVolumeMount] = Field(
        default_factory=list, description="The volumes the main container mounts."
    )
    main_readiness: list[str] | None = Field(
        default=None,
        description=(
            "A command, run in the main container, that exits 0 once it's ready. Backends don't run it: the "
            "caller does, after `create`, which promises a main container that runs commands but not one that "
            "has run its image's own start command."
        ),
    )

    @model_validator(mode="after")
    def _consistent(self) -> SandboxServices:
        """Reject what only shows across containers: repeated names or ports, and mounts of undeclared volumes."""
        names = [service.name for service in self.services]
        if len(set(names)) != len(names):
            raise ValueError("helper service names must be unique")
        if "main" in names:
            raise ValueError("'main' is the main container's name, not a helper's")

        # The containers share one network, so two of them can't listen on one port.
        ports = [port for service in self.services for port in service.ports]
        if len(set(ports)) != len(ports):
            raise ValueError("two helpers listen on the same port; the containers share one network")

        mounts = [*self.main_volume_mounts, *(mount for service in self.services for mount in service.volume_mounts)]
        if undeclared := sorted({mount.volume for mount in mounts} - set(self.volumes)):
            raise ValueError(f"mounted volumes not declared in volumes: {undeclared}")
        return self


class SandboxSpec(BaseModel):
    """What a caller wants from one new sandbox, stated as intent.

    It's the only input to ``create`` and the main input to ``check``. It holds no provider details:
    each backend translates it into its own API, or refuses the parts it can't honour. It's frozen,
    so a runner can reuse one spec for every trial of a task.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    image: str = Field(description="The container image, ideally pinned by digest.")
    name_hint: str = Field(
        default="sandbox",
        description=(
            "A readable prefix for the sandbox's name. Backends shorten it and add a suffix to fit their "
            "naming rules, so two sandboxes never share a name."
        ),
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Environment for every command in the sandbox. Backends that don't apply the image's own `ENV` "
            "to commands (OpenShell) need the caller to include it here. Don't put secrets here: depending "
            "on the backend, env ends up in pod specs, cluster objects or command records that others can "
            "read. The interface has no way to pass secrets yet."
        ),
    )
    workdir: str | None = Field(
        default=None,
        description=(
            "Default working directory for commands. `None` uses the backend's default, which isn't always "
            "the image's `WORKDIR`."
        ),
    )
    resources: Resources = Field(default_factory=Resources, description="CPU, memory, disk and GPU limits.")
    egress: EgressPolicy | PlatformEgress = Field(
        default_factory=EgressPolicy,
        description=(
            "What the sandbox may reach on the network. An `EgressPolicy` is always applied, even an empty "
            "one, so no sandbox gets open network access by default; a backend that can't apply it refuses "
            "the spec. `PlatformEgress` accepts the platform's rules instead, on backends that can't set "
            "egress per sandbox."
        ),
    )
    labels: dict[str, str] = Field(
        default_factory=dict, description="Labels for finding the sandbox later, such as the job that owns it."
    )
    ttl_s: float | None = Field(
        default=None,
        gt=0,
        description=(
            "How long the sandbox may live, in seconds. `None` uses the backend's default lifetime, which "
            "can be short on a managed service, so set it whenever a task needs longer. On a backend "
            "without `capabilities.server_ttl`, something outside the backend has to delete the sandbox "
            "once this runs out."
        ),
    )
    ready_timeout_s: float = Field(
        default=600.0, gt=0, description="How long `create` waits for the sandbox to become ready, in seconds."
    )
    writable_paths: tuple[str, ...] = Field(
        default=(),
        description=(
            "Paths the workload must be able to write, on backends that restrict the filesystem "
            "(OpenShell's Landlock policy, or a read-only image filesystem). A backend that can't make one "
            "writable refuses the spec rather than hand back a sandbox that fails later. Granting a path "
            "doesn't change who owns it, so the workload's user still needs permission to write there."
        ),
    )
    services: SandboxServices | None = Field(
        default=None,
        description=(
            "Helper containers next to the main one, such as a Compose task's services. Only backends with "
            "`capabilities.multi_container` accept it; `check` says what a backend can't honour."
        ),
    )


class SandboxRef(BaseModel):
    """An opaque handle to one sandbox, returned by ``create`` and ``list_sandboxes``.

    Callers pass it back and never look inside. Only the backend named in ``backend`` can act on it,
    since sandbox ids are only unique within one backend; any other raises ``ValueError``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    backend: str = Field(description="The name of the backend that made the sandbox.")
    id: str = Field(description="The backend's own id for the sandbox.")
    name: str = Field(description="A readable name for logs.")


class SandboxInfo(BaseModel):
    """A snapshot of one sandbox's state, as its backend reports it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ref: SandboxRef = Field(description="Which sandbox.")
    phase: SandboxPhase = Field(description="Where it is in its life.")
    labels: dict[str, str] = Field(default_factory=dict, description="Its labels, as the backend stores them.")
    detail: str | None = Field(default=None, description="The backend's own message, such as why it failed.")


class ExecRequest(BaseModel):
    """One command to run in a sandbox, and how to run it.

    Some backends support the working directory, environment, timeout and standard input natively;
    others apply them in a wrapper around the command. Either way the result has to be the same.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    command: str = Field(description="A shell command line, run with `sh -c`.")
    cwd: str | None = Field(
        default=None,
        description="Working directory. `None` uses the spec's `workdir`, then the backend's default.",
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description="Extra environment, layered over the spec's `env`. The same caution about secrets applies.",
    )
    timeout_s: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Seconds before the command is killed, along with anything it started. Backends must kill it "
            "rather than just stop waiting, so it can't keep changing the sandbox after the caller moves on. "
            "The sandbox stays usable afterwards, so a runner can still collect logs and grade the trial. A "
            "backend whose platform deletes a sandbox when a command overruns must enforce this timeout "
            "itself, inside the sandbox, before the platform's own limit fires. `None` runs the command "
            "until the backend's ceiling, minus whatever margin the backend needs to stop it in time. A "
            "timeout past that raises `UnsupportedOperation` instead of being cut short, since a command "
            "stopped early, such as an agent's whole run, would be graded as if it had finished."
        ),
    )
    user: str | int | None = Field(
        default=None,
        description=(
            "The user to run as. `None` uses the sandbox's default user. Backends that can't switch users "
            "raise `UnsupportedOperation` for anything else."
        ),
    )
    stdin: bytes | None = Field(default=None, description="Bytes for the command's standard input.")


class ExecResult(BaseModel):
    """How a command ended.

    A backend that keeps only part of a command's output returns what it kept and flags it, rather
    than failing the command. The exit code is still accurate, and a caller that needs all of the
    output, such as a grader parsing a test log, can tell what's missing and read a file instead.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    exit_code: int = Field(
        description=(
            "The command's exit code. For a timed-out command it depends on the backend (137 when it was "
            "killed with `SIGKILL`, -1 on some), so check `timed_out` instead."
        )
    )
    stdout: str = Field(description="Standard output, as much as the backend kept.")
    stderr: str = Field(description="Standard error, as much as the backend kept.")
    timed_out: bool = Field(
        default=False,
        description=(
            "`timeout_s` ran out and the command was killed. The sandbox is still usable; if it went away, "
            "`exec` raises `SandboxLost` instead."
        ),
    )
    stdout_truncated: bool = Field(default=False, description="The backend dropped part of `stdout`.")
    stderr_truncated: bool = Field(default=False, description="The backend dropped part of `stderr`.")


class WorkloadNeeds(BaseModel):
    """What a task will do in its sandbox that its ``SandboxSpec`` doesn't say, for ``check`` to weigh.

    These aren't settings a sandbox is created with, so they stay out of the spec. Keeping them in
    one type means a new need is a new field here, not a signature change in every backend.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    longest_command_s: float | None = Field(
        default=None,
        gt=0,
        description="The longest any single command will run, in seconds, such as an agent's whole budget.",
    )
    lifetime_s: float | None = Field(
        default=None,
        gt=0,
        description=(
            "How long the whole trial needs the sandbox, in seconds, from `create` to its last call. A task "
            "that only sends short commands can still outlive a backend's maximum lifetime."
        ),
    )
    runs_as_root: bool = Field(default=False, description="Some command has to run as uid 0.")
    multi_container: bool = Field(
        default=False, description="The task needs several containers in one sandbox, as Compose services do."
    )


class Capabilities(BaseModel):
    """What a backend supports, so a runner can refuse a task up front instead of failing it halfway.

    It describes the backend as configured, not any one sandbox. Runners read it to refuse tasks,
    the conformance suite reads it to skip cases that don't apply, and ``capability_refusals`` turns it
    into reasons for ``check``.

    The egress flags say what the backend accepts and reports, and ``isolation`` says what it enforces.
    A backend with ``Isolation.NONE`` can keep a policy and read it back without blocking anything.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    isolation: Isolation = Field(description="How strongly the workload is separated from the machine it runs on.")
    exec_as_root: bool = Field(description="Commands can run as uid 0.")
    exec_as_other_users: bool = Field(description="Commands can run as a user other than the sandbox's default.")
    workload_user: WorkloadUser = Field(
        description="Who workloads run as: the image's `USER`, one fixed uid, or a uid the platform assigns."
    )
    fixed_uid: int | None = Field(
        default=None, description="The uid every workload runs as when `workload_user` is `FIXED`, else `None`."
    )
    server_ttl: bool = Field(
        description=(
            "The backend deletes a sandbox itself once its `ttl_s` runs out. Without this, a sandbox whose "
            "caller crashed stays until something else cleans it up."
        )
    )
    egress_live_update: bool = Field(description="Egress can change while the sandbox runs (`EgressControl`).")
    egress_readback: bool = Field(description="The applied egress can be read back and confirmed.")
    egress_tld_wildcards: bool = Field(
        description="A wildcard on a whole top-level domain, such as `*.com`, can be allowed."
    )
    gpus: bool = Field(description="Sandboxes can have GPUs.")
    multi_container: bool = Field(description="Several containers can share one sandbox, as Compose services do.")
    egress_per_sandbox: bool = Field(
        description=(
            "Each sandbox gets the `EgressPolicy` its spec asks for. Without this, the platform's rules apply "
            "to every sandbox and only `PlatformEgress` specs run."
        )
    )
    concurrent_exec: bool = Field(
        description=(
            "Several calls can run in one sandbox at once. Without this, calls on the same sandbox run one at "
            "a time, so a call can wait behind a long command."
        )
    )
    port_connections: bool = Field(
        default=False,
        description=(
            "The backend can open a byte connection to a port inside a running sandbox (`PortConnector`), so a "
            "caller can talk to a server in the sandbox without a route into its network."
        ),
    )
    service_access: bool = Field(
        default=False,
        description=(
            "The backend can run a command in a helper container and read a file from one (`ServiceAccess`), so a "
            "caller can collect what a helper wrote."
        ),
    )
    confidential_exec_env: bool = Field(
        default=False,
        description=(
            "`ExecRequest.env` reaches the command and nothing else: no command record, log or object that "
            "other people can read keeps it. Runners send credentials only to backends that declare this, "
            "since the interface has no other way to pass secrets."
        ),
    )
    sandbox_resolvers: tuple[str, ...] | None = Field(
        default=None,
        description=(
            "The nameservers this backend's sandboxes use, which an egress policy must keep reachable for "
            "hostnames to resolve. A backend whose sandboxes run on a different network from its caller sets "
            "this from operator config, because the caller's own nameservers mean nothing there. `None` leaves "
            "it to the caller."
        ),
    )

    @model_validator(mode="after")
    def _fixed_uid_matches_workload_user(self) -> Capabilities:
        if (self.workload_user is WorkloadUser.FIXED) != (self.fixed_uid is not None):
            raise ValueError("fixed_uid must be set when workload_user is FIXED, and only then")
        return self


class AppliedEgress(BaseModel):
    """The egress a sandbox has right now, read back from its backend.

    ``EgressControl`` uses it to confirm a change, and to change egress only if nothing else has since.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    revision: str = Field(
        description=(
            "The backend's version of the policy. Pass it to `set_egress` as `expected_revision` to change "
            "the policy only if nothing else has changed it since."
        )
    )
    policy: dict[str, Any] = Field(description="The policy in the backend's own format, as read back from it.")


@runtime_checkable
class SandboxBackend(Protocol):
    """Creates, uses and deletes sandboxes on one backend.

    Every call is safe to make concurrently. Calls on different sandboxes run in parallel. Calls on
    the same sandbox do too when ``capabilities.concurrent_exec`` is set, and otherwise wait their
    turn. Cancelling a call stops the command it started; see ``exec``. ``delete`` is idempotent.
    Paths inside a sandbox must be absolute; a relative one raises ``ValueError``.

    A backend that moves files using commands inside the sandbox may need ``sh``, ``tar`` and
    ``gzip`` in the image, and says so in its own docs. ``check`` doesn't inspect images.
    """

    name: str
    capabilities: Capabilities

    async def check(self, spec: SandboxSpec, needs: WorkloadNeeds = WorkloadNeeds()) -> list[str]:
        """Return the reasons a task won't run on this backend, without creating anything.

        An empty list means it fits. This lets a runner refuse a task at submission and name the
        limit it breaks, instead of failing it at ``create`` or partway through, where the mismatch
        can look like a score of 0. ``create`` refuses anything this reports for ``spec`` alone.

        Beyond what ``Capabilities`` shows, it reports limits only the backend knows: a lifetime
        (``spec.ttl_s`` or ``needs.lifetime_s``) or a command (``needs.longest_command_s``) longer
        than it allows, with room to stop the command itself, or an image that hasn't been prepared
        for it.
        """
        ...

    async def create(self, spec: SandboxSpec) -> SandboxRef:
        """Create a sandbox and return once it's ready to run commands.

        Raises:
            UnsupportedOperation: The spec asks for something this backend can't do; ``check`` says what.
            SandboxBackendError: The sandbox failed to start. Nothing is left behind.
        """
        ...

    async def get(self, ref: SandboxRef) -> SandboxInfo:
        """Return the sandbox's current state. Raises ``SandboxNotFound`` once it's gone."""
        ...

    async def list_sandboxes(self, labels: Mapping[str, str]) -> list[SandboxInfo]:
        """Return the sandboxes that carry all of ``labels``, including ones another process created.

        Backends without labels may store them another way, such as in the sandbox's name, so
        matching can be looser there. ``create`` refuses labels a backend can't store.
        """
        ...

    async def delete(self, ref: SandboxRef) -> None:
        """Delete the sandbox. Deleting one that's already gone isn't an error.

        Once this returns, nothing more runs in the sandbox. ``get`` reports it ``STOPPED`` until the
        backend finishes cleaning up, which can take minutes, and raises ``SandboxNotFound`` after that.
        """
        ...

    async def exec(self, ref: SandboxRef, request: ExecRequest) -> ExecResult:
        """Run one command and return how it ended.

        If the caller cancels this call, the backend makes sure the command stops. A backend that
        can't stop it marks the sandbox unusable, and later calls on that sandbox raise
        ``SandboxLost`` instead of waiting behind the command.

        Raises:
            UnsupportedOperation: The request asks for a user or timeout this backend can't give.
            ExecInterrupted: The command's outcome is unknown.
            SandboxLost: The sandbox went away while the command ran.
        """
        ...

    async def write_file(self, ref: SandboxRef, path: str, data: bytes, *, mode: int = 0o644) -> None:
        """Write one file, creating its parent directories."""
        ...

    async def read_file(self, ref: SandboxRef, path: str) -> bytes:
        """Read one file."""
        ...

    async def upload_archive(self, ref: SandboxRef, path: str, archive: bytes | AsyncIterator[bytes]) -> None:
        """Unpack a tar into ``path``, creating it. Modes, symlinks and empty directories are kept.

        The tar may be plain or gzipped; the backend tells which from its first bytes. It may arrive
        as one buffer or as chunks, so a caller producing a large tree needn't hold it all at once.
        A backend whose API takes one body joins the chunks first.
        """
        ...

    async def download_archive(self, ref: SandboxRef, path: str) -> bytes:
        """Return the contents of ``path`` as a gzipped tar, with members relative to ``path``."""
        ...

    async def aclose(self) -> None:
        """Release the backend's clients. Sandboxes are left as they are."""
        ...


@runtime_checkable
class EgressControl(Protocol):
    """Changes a running sandbox's egress, on backends that set ``capabilities.egress_live_update``.

    When ``set_egress`` returns, the new policy is in force. A destination it no longer allows is
    unreachable, even over connections opened before the call. Other open connections may drop too,
    so only change egress while nothing in the sandbox is in the middle of a request.
    """

    async def get_egress(self, ref: SandboxRef) -> AppliedEgress:
        """Return the egress in force now."""
        ...

    async def set_egress(
        self, ref: SandboxRef, policy: EgressPolicy, *, expected_revision: str | None = None
    ) -> AppliedEgress:
        """Replace the sandbox's egress with ``policy`` and return it once it's in force.

        Raises:
            RevisionConflict: ``expected_revision`` is set and the sandbox's egress has changed since.
            UnsupportedOperation: The backend can't express ``policy``.
            SandboxBackendError: The backend refused or failed to apply the policy.
        """
        ...


class PortConnection(Protocol):
    """One TCP connection to a port inside a sandbox, as raw bytes.

    The backend carries bytes and nothing else: it never parses what flows through, so any protocol works,
    and the caller speaks it. There is no half-close; either side closing ends the connection.

    Once the connection is open, a failure raises ``SandboxBackendError``. Bytes may or may not have reached
    the server by then, so a request in flight has an unknown outcome and must not be replayed blindly.
    """

    async def read(self, max_bytes: int = 65536) -> bytes:
        """Return up to ``max_bytes`` the server sent, waiting for at least one. ``b""`` once it has closed."""
        ...

    async def write(self, data: bytes) -> None:
        """Send ``data`` to the server, all of it, in order."""
        ...

    async def aclose(self) -> None:
        """Close the connection. Safe to call more than once.

        Returns without waiting for the server to read what was written: a caller closes while tearing down, and
        a server that stopped reading would otherwise hold that teardown up for good. Bytes not yet sent are dropped.
        """
        ...


@runtime_checkable
class PortConnector(Protocol):
    """Opens connections to ports inside running sandboxes, on backends that set ``capabilities.port_connections``.

    It gives a caller a route to a server in the sandbox, such as an HTTP service, on backends whose sandboxes
    can't be reached over the network. The connection is made from inside the sandbox to its own loopback, so
    the server can listen on ``127.0.0.1``.
    """

    async def connect_port(self, ref: SandboxRef, port: int) -> PortConnection:
        """Open one connection to ``port`` on the sandbox's loopback, once something there has accepted it.

        Raises:
            PortRefused: Nothing is listening on ``port`` yet. Nothing was sent, so retry later.
            UnsupportedOperation: This sandbox can't take port connections, such as one whose profile
                doesn't allow them.
            SandboxNotFound: The sandbox is gone.
            SandboxBackendError: The connection couldn't be opened.
        """
        ...


@runtime_checkable
class ServiceAccess(Protocol):
    """Reaches the helper containers of a running sandbox, on backends that set ``capabilities.service_access``.

    It's how a caller collects what a helper wrote, such as a Harbor artifact. Helpers run images nobody built
    for the sandbox, which may hold little more than a shell, so the calls are kept to what such an image can
    answer: one command, or one file.
    """

    async def service_exec(self, ref: SandboxRef, service: str, request: ExecRequest) -> ExecResult:
        """Run one command in the running helper ``service`` and return how it ended.

        A backend may allow helper commands less time than main's. It refuses a longer ``timeout_s`` rather
        than cut the command short.

        Raises:
            UnsupportedOperation: The request asks for stdin, a user or a timeout the backend can't give a helper.
            SandboxNotFound: The sandbox, or a running helper of that name, is gone.
        """
        ...

    async def service_read_file(self, ref: SandboxRef, service: str, path: str) -> bytes:
        """Read one file from the helper ``service``.

        Raises:
            SandboxNotFound: The sandbox, or a helper of that name, is gone.
            SandboxBackendError: The file couldn't be read, such as one over the backend's size limit.
        """
        ...


def require_own_ref(ref: SandboxRef, backend: str) -> None:
    """Raise ``ValueError`` if ``ref`` came from another backend, whose ids could collide with this one's."""
    if ref.backend != backend:
        raise ValueError(f"sandbox {ref.name} belongs to the {ref.backend} backend, not {backend}")


def require_absolute_path(path: str) -> None:
    """Raise ``ValueError`` for a relative path, which each backend would resolve against a different directory."""
    if not path.startswith("/"):
        raise ValueError(f"sandbox paths must be absolute: {path!r}")


def require_egress_policy(spec: SandboxSpec, backend: str) -> EgressPolicy:
    """Return the spec's ``EgressPolicy``, for backends that set egress per sandbox; refuse ``PlatformEgress``."""
    if isinstance(spec.egress, PlatformEgress):
        raise UnsupportedOperation(
            f"{backend} applies each sandbox's own egress policy, so it can't accept the platform's rules "
            "instead; give the task an egress policy"
        )
    return spec.egress


def capability_refusals(capabilities: Capabilities, spec: SandboxSpec, needs: WorkloadNeeds) -> list[str]:
    """Return the reasons a task won't fit that ``Capabilities`` alone can tell. Backends add their own."""
    reasons: list[str] = []
    if spec.resources.gpus and not capabilities.gpus:
        reasons.append("the task needs GPUs, and this backend has none")
    if needs.runs_as_root and not capabilities.exec_as_root:
        reasons.append("the task runs commands as root, and this backend never runs anything as root")
    # A spec with helpers needs them whatever ``needs`` says, so ``create`` never drops them silently.
    if (needs.multi_container or spec.services is not None) and not capabilities.multi_container:
        reasons.append("the task needs several containers, and this backend runs one per sandbox")
    if isinstance(spec.egress, PlatformEgress):
        if capabilities.egress_per_sandbox:
            reasons.append(
                "the task accepts the platform's network rules, but this backend applies an egress policy "
                "per sandbox; give the task one instead"
            )
    elif not capabilities.egress_per_sandbox:
        reasons.append(
            "this backend can't set egress per sandbox, so the task must accept the platform's rules "
            "(PlatformEgress) to run here"
        )
    elif not capabilities.egress_tld_wildcards and (
        wildcards := [
            rule.target for rule in spec.egress.rules if rule.action == "allow" and _is_tld_wildcard(rule.target)
        ]
    ):
        reasons.append(
            f"the task allows whole top-level domains ({', '.join(wildcards)}), and this backend can't allow "
            "a wildcard that broad"
        )
    return reasons


def _is_tld_wildcard(target: str) -> bool:
    """Whether ``target`` is a wildcard on a whole top-level domain, such as ``*.com``."""
    return target.startswith("*.") and "." not in target[2:]


def merged_env(*layers: Mapping[str, str] | None) -> dict[str, str]:
    """Merge environment layers, such as the spec's env and a request's; later layers win."""
    merged: dict[str, str] = {}
    for layer in layers:
        if layer:
            merged.update(layer)
    return merged
