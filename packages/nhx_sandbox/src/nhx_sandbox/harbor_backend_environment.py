# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A Harbor environment that runs each trial in a sandbox from any registered ``SandboxBackend``.

Harbor loads this class by import path, and its environment kwargs say which backend to use::

    environment:
      import_path: nhx_sandbox.harbor_backend_environment:SandboxBackendEnvironment
      kwargs:
        backend: <registered backend name>
        backend_options: {...}
        inject_skills: true   # only when the job gives its agent skills

The backend is created through ``nhx_sandbox.backends.registry``, so it can come from any installed
package. This module never names a provider: it translates between Harbor's environment API and the
``SandboxBackend`` interface, and leaves everything provider-specific to the backend.

How a trial runs
    ``start`` describes the sandbox the task needs as a ``SandboxSpec``: its image, CPU, memory and
    disk caps, lifetime, network rules, and the paths Harbor will write to. It asks the backend's
    ``check`` first, so a task the backend can't run fails before any sandbox exists, with the
    backend's reason, rather than partway through, where it could look like a score of 0. ``exec``,
    the file transfers and ``stop`` then map directly onto the backend's calls.

Users
    Harbor runs some of its own steps as ``root``, such as making scripts executable. On a backend
    that never runs anything as root, those steps run as the sandbox's own user instead, with a
    single warning, because refusing them would fail every trial; a step that genuinely needs root
    then fails by itself. A task whose agent or verifier is set to run as root is refused instead,
    since running its tests as another user could fail them for the environment's sake. A request
    for any other user the backend can't switch to is refused.

Lifetime
    A run with a hard deadline (``sandbox_expires_at``) needs a backend that deletes sandboxes itself
    when their lifetime ends, because a runner that dies or keeps its sandboxes can't. ``start``
    refuses one that doesn't, and works the lifetime out again just before creating the sandbox, so
    a slow ``check`` can't carry it past the deadline.

Network
    On a backend that sets egress per sandbox, the rules come from a trusted allowlist the runner
    supplies, never from ``task.toml``, as in ``NemoOpenSandboxEnvironment``: a ``no-network`` task
    gets nothing, a ``public`` task gets the trusted allowlist, and an ``allowlist`` task may only
    narrow it. On a backend that applies the same rules to every sandbox, a ``public`` task runs
    under the platform's rules, and the other modes are refused because nothing could enforce them.
    A ``public`` task that won't get the runner's trusted allowlist gets a warning and a note in its
    record, so a trial that fails for want of network can be told apart from a model failure: on a
    backend that sets egress per sandbox, when the runner trusted nothing and the task gets no
    network at all; on one that applies its platform's rules, when the runner did trust hosts and the
    backend can't apply them. A runner that trusts nothing on such a backend asked for nothing, so its
    tasks run under the platform's rules without a note; the record's spec still says so.

    The nameservers an egress policy keeps reachable come from the runner's ``resolver_addresses``,
    then the backend's ``sandbox_resolvers``, and only then this machine's ``/etc/resolv.conf``,
    which a sandbox on another network doesn't use.

Failure records
    Each sandbox writes a record of how it was created into the trial directory. If the sandbox
    died before the trial was done with it, ``stop`` also writes why: the backend's own message
    when it reported the sandbox lost, which usually names the platform limit that caused it, or
    otherwise what the backend reports about the sandbox's state. The record's ``stopped_at`` says
    when the trial let the sandbox go, and ``deleted_at`` when the backend confirmed deleting it, so a
    sandbox kept on purpose or left behind by a failed delete has none.

Secrets
    The task's and the agent's environment variables are sent with each command and never put in
    the spec, because specs can end up in records that other people can read. A backend may still
    keep a command's env in records of its own, so variables named like credentials (the names
    Harbor itself masks) go only to a backend that declares ``confidential_exec_env``; on any other,
    the command is refused.

Files
    Relative sandbox paths, such as a task's artifact paths, are taken from the working directory,
    as ``docker exec`` does; backends themselves accept absolute paths only. A filtered download
    copies the whole directory and filters it here, rather than trusting a file listing that a
    backend may cut short.

What isn't supported
    Compose tasks (backends can't run helper containers yet), GPU types (backends take a GPU count
    only), streamed output, and changing egress after the sandbox starts. Each is refused rather
    than half-done.

Every trial in a process shares one backend instance per configuration, so a backend's setup, such
as reading a provider's catalog, runs once rather than once per trial. Works with Harbor 0.20 and
0.24.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
import shlex
import shutil
import stat
import tempfile
import time
from collections.abc import Awaitable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, override

from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.environments.capabilities import EnvironmentCapabilities, EnvironmentResourceCapabilities
from harbor.models.task.config import EnvironmentConfig, NetworkMode, NetworkPolicy
from harbor.models.trial.config import ResourceMode
from harbor.models.trial.paths import EnvironmentPaths, TrialPaths
from nhx_sandbox.backends.registry import backend_names, create_backend
from nhx_sandbox.core.archive import download_dir, upload_dir
from nhx_sandbox.core.backend import (
    ExecRequest,
    PlatformEgress,
    Resources,
    SandboxBackend,
    SandboxPhase,
    SandboxRef,
    SandboxSpec,
    WorkloadNeeds,
)
from nhx_sandbox.core.backend import (
    ExecResult as BackendExecResult,
)
from nhx_sandbox.core.errors import SandboxLost, UnsupportedOperation
from nhx_sandbox.core.termination import (
    SandboxTermination,
    TerminationCause,
    TerminationDiagnosis,
    check_termination,
    sandbox_record_filename,
    write_termination,
)
from nhx_sandbox.egress import EgressAllowlist, EgressPolicy, build_egress_policy
from nhx_sandbox.harbor_opensandbox_services import COMPOSE_FILENAMES
from nhx_sandbox.harbor_sessions import sandbox_role
from nhx_sandbox.opensandbox_policy import canonical_egress_target, egress_target_covers

__all__ = ["ENVIRONMENT_TYPE", "IMPORT_PATH", "SandboxBackendEnvironment"]

LOGGER = logging.getLogger(__name__)

# Harbor accepts any string as a custom environment's type.
ENVIRONMENT_TYPE = "sandbox-backend"
IMPORT_PATH = "nhx_sandbox.harbor_backend_environment:SandboxBackendEnvironment"
# How long a new sandbox may take to become ready. Remote providers have taken over two minutes when busy.
DEFAULT_READY_TIMEOUT_SEC = 900.0
# Where Harbor installs agents. Harbor writes here, so it has to be writable like the log directories.
INSTALLED_AGENT_DIR = "/installed-agent"
# Where Harbor uploads injected skills when the task doesn't name a skills directory.
DEFAULT_SKILLS_DIR = "/harbor/skills"
# How long the one-off check of the sandbox's own user may take.
USER_PROBE_TIMEOUT_SEC = 60
# How long creating Harbor's log directories may take. It's instant; the bound only has to fit backends' ceilings.
LOG_DIRS_TIMEOUT_SEC = 60
# The longest command this environment sends itself, which ``check`` weighs before anything is created.
SETUP_COMMAND_TIMEOUT_SEC = max(USER_PROBE_TIMEOUT_SEC, LOG_DIRS_TIMEOUT_SEC)
# Harbor's own test for a variable that holds a credential (``harbor.utils.env._SENSITIVE_KEY_RE``): it masks
# these in ``config.json``, and NeMo Evals puts every credential under such a name. Copied because it's private.
SENSITIVE_ENV_NAME = re.compile(r"(KEY|SECRET|TOKEN(?!S)|PASSWORD|CREDENTIAL|AUTH)", re.IGNORECASE)
# How long ``stop`` may spend asking the backend whether the sandbox died early.
TERMINATION_CHECK_BUDGET_SEC = 10
# The file name prefix of each sandbox's record in the trial directory.
RECORD_PREFIX = "nemo-sandbox-backend"

# The backend instances this process has created, keyed by backend name and options. They're shared by
# every trial and never closed: the process exits when the Harbor run ends, and the OS closes their
# connections then.
_SHARED_BACKENDS: dict[tuple[str, str], SandboxBackend] = {}
_SHARED_BACKENDS_LOCK = asyncio.Lock()


async def _shared_backend(name: str, options: Mapping[str, Any]) -> SandboxBackend:
    """Return this process's backend for ``name`` and ``options``, creating it for the first trial that asks.

    The lock makes trials that start at the same moment wait for one creation instead of each making
    their own. A creation that fails isn't stored, so the next trial tries again.
    """
    key = (name, json.dumps(dict(options), sort_keys=True))
    async with _SHARED_BACKENDS_LOCK:
        if key not in _SHARED_BACKENDS:
            _SHARED_BACKENDS[key] = await create_backend(name, options)
        return _SHARED_BACKENDS[key]


def _is_address(target: str) -> bool:
    """Whether ``target`` is an IP address or a CIDR range rather than a hostname."""
    try:
        ipaddress.ip_network(target, strict=False)
    except ValueError:
        return False
    return True


class _BackendTerminationDiagnostics:
    """Tells ``check_termination`` whether a sandbox has stopped, by asking the backend's ``get``.

    ``get`` reports a phase and a message but not a cause, so a stopped or failed sandbox is recorded
    with an unknown cause and the backend's message. A sandbox the backend no longer knows at all is
    left to the shared check, which can tell a lifetime that ran out from an early deletion.
    """

    def __init__(self, backend: SandboxBackend, ref: SandboxRef) -> None:
        """Ask ``backend`` about ``ref``."""
        self.backend = backend.name
        self._backend = backend
        self._ref = ref

    async def diagnose_termination(self, sandbox_id: str, *, deadline: float) -> TerminationDiagnosis | None:
        """A diagnosis if the sandbox has stopped or failed, or ``None`` if it's alive or its state is unknown.

        The read gives up at ``deadline``, because the sandbox is deleted only after this returns. A
        ``SandboxLost`` keeps the backend's message, which usually names the cause; a plain
        ``SandboxNotFound`` goes on to the shared check, which can tell an expired lifetime from an
        early deletion.
        """
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                info = await self._backend.get(self._ref)
        except SandboxLost as exc:
            return TerminationDiagnosis(TerminationCause.UNKNOWN, f"the backend lost the sandbox: {exc}")
        if info.phase in (SandboxPhase.STOPPED, SandboxPhase.ERROR):
            detail = f"the sandbox is {info.phase.value}" + (f": {info.detail}" if info.detail else "")
            return TerminationDiagnosis(TerminationCause.UNKNOWN, detail, {"phase": info.phase.value})
        return None


class SandboxBackendEnvironment(BaseEnvironment):
    """One sandbox per Harbor environment, from the backend named in the environment's kwargs.

    Args:
        backend: The backend's name in the ``nhx_sandbox.backends`` entry-point group.
        backend_options: Options for the backend. Harbor copies its environment kwargs into each
            trial's config, so these must not contain secrets; backends read credentials from files.
        trusted_allowed_hosts: The hosts, ``*.`` wildcards, IP addresses or CIDR ranges trials may
            reach. They come from the runner, not the task, and are used only by backends that set
            egress per sandbox.
        resolver_addresses: Nameservers to keep reachable. ``None`` uses the backend's
            ``sandbox_resolvers``, or failing that this process's own ``/etc/resolv.conf``.
        ready_timeout_sec: How long a new sandbox may take to become ready.
        sandbox_timeout_sec: How long a sandbox may live. ``None`` leaves it to the backend's default,
            which can be short on a managed service.
        sandbox_expires_at: An ISO-8601 time no sandbox may outlive. A sandbox created late in the run,
            such as a separate verifier's, gets only the time that's left.
        metadata: Labels for every sandbox, such as the run that owns it.
        enforce_disk_limit: Cap each sandbox's writable storage at the task's ``storage_mb``.
        max_disk_mb: An upper bound on that cap.
        image_env: Each image's ``ENV``, keyed by image reference, for backends that don't apply it.
        image_workdirs: Each image's ``WORKDIR``, keyed by image reference, for backends that don't
            start commands there.
        extra_writable_paths: Paths the task writes to beyond Harbor's own.
        inject_skills: Set this whenever the job gives its agent skills. Harbor uploads them to the task's
            skills directory, so that directory has to be writable, but the environment can't see the job's
            skills. Left unset, a backend that restricts writes fails the upload after the sandbox starts. When
            the job gives no skills, Harbor never writes there, and asking would make such a backend refuse the
            task. Harbor passes this to a separate verifier's sandbox too, but uploads skills only to the
            agent's, so only the agent's sandbox asks.

    Any other keyword arguments belong to Harbor and are passed on to ``BaseEnvironment``.
    """

    def __init__(
        self,
        environment_dir: Path,
        environment_name: str,
        session_id: str,
        trial_paths: TrialPaths,
        task_env_config: EnvironmentConfig,
        *args: Any,
        backend: str,
        backend_options: dict[str, Any] | None = None,
        trusted_allowed_hosts: list[str] | None = None,
        allow_task_egress_extension: bool = False,
        resolver_addresses: list[str] | None = None,
        ready_timeout_sec: float = DEFAULT_READY_TIMEOUT_SEC,
        sandbox_timeout_sec: float | None = None,
        sandbox_expires_at: str | None = None,
        metadata: dict[str, str] | None = None,
        enforce_disk_limit: bool = True,
        max_disk_mb: int | None = None,
        image_env: dict[str, dict[str, str]] | None = None,
        image_workdirs: dict[str, str] | None = None,
        extra_writable_paths: list[str] | None = None,
        inject_skills: bool = False,
        **kwargs: Any,
    ) -> None:
        """Store the settings, then let ``BaseEnvironment`` check the task against them."""
        # Checked here so a misspelt name fails before any trial is queued, not when the first one starts.
        if backend not in backend_names():
            installed = ", ".join(backend_names()) or "none"
            raise ValueError(f"no sandbox backend named {backend!r} is installed (installed: {installed})")

        # BaseEnvironment's constructor runs validators that read these, so they're set before it.
        self._backend_name = backend
        self._backend_options = dict(backend_options or {})
        self._trusted_allowed_hosts = tuple(trusted_allowed_hosts or ())
        self._allow_task_egress_extension = allow_task_egress_extension
        self._resolver_addresses = tuple(resolver_addresses) if resolver_addresses is not None else None
        self._ready_timeout_sec = ready_timeout_sec
        self._sandbox_timeout_sec = sandbox_timeout_sec
        self._sandbox_expires_at = (
            _with_timezone(datetime.fromisoformat(sandbox_expires_at)) if sandbox_expires_at else None
        )
        self._metadata = dict(metadata or {})
        self._enforce_disk_limit = enforce_disk_limit
        self._max_disk_mb = max_disk_mb
        self._image_env = {image: dict(env) for image, env in (image_env or {}).items()}
        self._image_workdirs = dict(image_workdirs or {})
        self._extra_writable_paths = tuple(extra_writable_paths or ())
        self._inject_skills = inject_skills

        self._backend: SandboxBackend | None = None
        self._ref: SandboxRef | None = None
        # When the sandbox's lifetime ends, so ``stop`` can tell a lifetime that ran out from an early deletion.
        self._expires_at: datetime | None = None
        # The backend's error if it lost the sandbox, which ``stop`` records as the reason it died.
        self._lost: SandboxLost | None = None
        self._record: dict[str, Any] | None = None
        # Why the task may not get the network it expects, for the record; ``None`` when it does.
        self._egress_note: str | None = None
        # Set by the first ``stop``, so a retried one deletes without checking the sandbox again.
        self._stopping = False
        self._sandbox_user: tuple[str, ...] | None = None
        self._sandbox_user_lock = asyncio.Lock()
        self._warned_root = False
        super().__init__(environment_dir, environment_name, session_id, trial_paths, task_env_config, *args, **kwargs)

    @staticmethod
    @override
    def type() -> str:
        """Harbor accepts any string as a custom environment's type."""
        return ENVIRONMENT_TYPE

    @property
    @override
    def capabilities(self) -> EnvironmentCapabilities:
        """What Harbor may ask of this environment, decided before any backend exists.

        Harbor checks a task against these while it constructs the environment, which is before the
        backend is created, so they can't come from the backend. GPUs and every network mode are
        allowed here and left to the backend's ``check``; Compose, streaming and changing egress after
        start are never supported. Fields the installed Harbor doesn't have are left out.
        """
        wanted = {
            "gpus": True,
            "disable_internet": True,
            "mounted": False,
            "docker_compose": False,
            "stream": False,
            "dynamic_network_policy": False,
            "network_allowlist": True,
            "network_allowlist_hostnames": True,
            "network_allowlist_wildcard_hostnames": True,
            "network_allowlist_ipv4_addresses": True,
            "network_allowlist_ipv6_addresses": True,
            "network_allowlist_ipv4_cidrs": True,
            "network_allowlist_ipv6_cidrs": True,
        }
        fields = EnvironmentCapabilities.model_fields
        return EnvironmentCapabilities(**{name: value for name, value in wanted.items() if name in fields})

    @classmethod
    @override
    def resource_capabilities(cls) -> EnvironmentResourceCapabilities:
        """CPU and memory are sent as limits, because ``Resources`` holds caps rather than reservations."""
        return EnvironmentResourceCapabilities(cpu_limit=True, memory_limit=True)

    @override
    def _validate_definition(self) -> None:
        """Require a prebuilt image, and refuse what backends can't express yet: Compose tasks and GPU types."""
        if any((self.environment_dir / name).exists() for name in COMPOSE_FILENAMES):
            raise ValueError(
                "SandboxBackendEnvironment runs single-container tasks only; this task has a Compose file, and "
                "sandbox backends can't run helper containers yet."
            )
        if getattr(self.task_env_config, "gpu_types", None):
            raise ValueError(
                "SandboxBackendEnvironment can't honour a task's GPU types: sandbox backends take a GPU count only."
            )
        if not self.task_env_config.docker_image:
            raise ValueError("SandboxBackendEnvironment requires a prebuilt image via task.environment.docker_image.")

    @override
    def validate_network_policy_support(self, network_policy: NetworkPolicy | None = None) -> None:
        """Harbor's own checks, plus one: an ``allowlist`` task may only ask for hosts in the trusted allowlist."""
        super().validate_network_policy_support(network_policy)
        network_policy = network_policy or self._network_policy
        if network_policy.network_mode != NetworkMode.ALLOWLIST:
            return

        outside = (
            []
            if self._allow_task_egress_extension
            else sorted(
                host
                for host in network_policy.allowed_hosts
                if not any(egress_target_covers(trusted, host) for trusted in self._trusted_allowed_hosts)
            )
        )
        if outside:
            raise ValueError(
                f"Task requests egress to {outside}, which the trusted allowlist for this run does not "
                "include. Tasks may narrow the trusted allowlist but not extend it."
            )

    def egress_policy(self, backend_resolvers: tuple[str, ...] | None = None) -> EgressPolicy:
        """The egress policy for the task's network mode, on a backend that sets egress per sandbox.

        ``backend_resolvers`` are the nameservers the backend says its sandboxes use. It resolves
        hostnames and may read ``/etc/resolv.conf``, so call it off the event loop.
        """
        mode = self._network_policy.network_mode
        if mode == NetworkMode.NO_NETWORK:
            return EgressPolicy()
        targets = (
            tuple(self._network_policy.allowed_hosts) if mode == NetworkMode.ALLOWLIST else self._trusted_allowed_hosts
        )
        return build_egress_policy(self._egress_allowlist(targets, backend_resolvers))

    def _egress_allowlist(
        self, targets: tuple[str, ...], backend_resolvers: tuple[str, ...] | None = None
    ) -> EgressAllowlist:
        """An allowlist for ``targets``, where only the operator's own hostnames get their addresses opened.

        A hostname from the task that's covered by an operator ``*.`` wildcard is allowed by name only,
        the same way the wildcard is. Opening its resolved addresses could let it reach private space
        the operator's own policy denies, such as ``internal.example.com`` resolving to ``10.0.0.51``
        under ``*.com``.
        """
        operator_names = {canonical_egress_target(host) for host in self._trusted_allowed_hosts}
        name_only = tuple(
            target
            for target in targets
            if not target.startswith("*")
            and not _is_address(target)
            and canonical_egress_target(target) not in operator_names
        )
        return EgressAllowlist(
            targets=tuple(target for target in targets if target not in name_only),
            name_only_targets=name_only,
            resolver_addresses=self._resolver_addresses if self._resolver_addresses is not None else backend_resolvers,
        )

    async def _egress_for(self, backend: SandboxBackend) -> EgressPolicy | PlatformEgress:
        """The network rules for the task's sandbox, in the form this backend accepts.

        A backend that sets egress per sandbox gets the policy built from the trusted allowlist. A
        backend that applies one set of rules to every sandbox can only run ``public`` tasks, under
        those rules, since it can't promise no network or a narrower allowlist.

        Raises:
            UnsupportedOperation: The task needs per-sandbox egress and the backend doesn't have it.
        """
        mode = self._network_policy.network_mode
        if not backend.capabilities.egress_per_sandbox:
            if mode != NetworkMode.PUBLIC:
                raise UnsupportedOperation(
                    f"This task can't run on the {self._backend_name} sandbox backend: its network mode is "
                    f"{mode.value}, and the backend applies its platform's network rules to every sandbox, so it "
                    "can't enforce that"
                )
            if self._trusted_allowed_hosts:
                self._note_egress(
                    "the backend applies its platform's network rules to every sandbox, so the runner's trusted "
                    "hosts were not applied"
                )
            return PlatformEgress(
                reason="the task's network mode is public, and the backend applies its platform's rules"
            )

        if mode == NetworkMode.NO_NETWORK:
            # Built here rather than in a thread, so it never waits behind other trials' DNS lookups.
            return EgressPolicy()
        if mode == NetworkMode.PUBLIC and not self._trusted_allowed_hosts:
            self._note_egress(
                "the task's network mode is public, but the runner trusted no hosts, so all egress is denied"
            )
            # Not built from the empty allowlist, which would still open the nameservers, so the note holds.
            return EgressPolicy()
        # In a thread, because every trial shares one event loop and a slow DNS lookup would stall them all.
        return await asyncio.to_thread(self.egress_policy, backend.capabilities.sandbox_resolvers)

    def _note_egress(self, note: str) -> None:
        """Warn that the task won't get the network it may expect, and keep the reason for its record."""
        self.logger.warning("Sandbox egress for this trial: %s", note)
        self._egress_note = note

    @property
    def _image(self) -> str:
        """The task's prebuilt image, which ``_validate_definition`` makes sure exists."""
        return str(self.task_env_config.docker_image)

    @property
    def _workdir(self) -> str | None:
        """Where commands start: the task's workdir if it sets one, otherwise the image's, if the runner gave it."""
        return self.task_env_config.workdir or self._image_workdirs.get(self._image) or None

    def _sandbox_path(self, path: str) -> str:
        """``path`` made absolute against the working directory, as ``docker exec`` would resolve it.

        Harbor accepts relative paths, such as a task's artifact paths, but backends take absolute ones only.

        Raises:
            ValueError: ``path`` is relative and neither the task nor the image sets a working directory.
        """
        if path.startswith("/"):
            return path
        if not self._workdir:
            raise ValueError(
                f"Can't resolve the relative sandbox path {path!r}: neither the task nor the image sets a working "
                "directory"
            )
        return str(PurePosixPath(self._workdir) / path)

    def _log_dirs(self) -> list[str]:
        """Harbor's log directories, which need to exist before the agent runs.

        Beyond the three every trial has, Harbor 0.24 names the rest in its mounts, such as
        ``/logs/user-agent`` for a simulated user. Only mounts under ``/logs`` count: the others are the
        task's own host mounts, which a remote sandbox can't have anyway. Harbor 0.20 passes no mounts.
        """
        logs_root = EnvironmentPaths.agent_dir.parent
        mounted = [
            str(mount["target"])
            for mount in getattr(self, "_mounts", None) or []
            if mount.get("target") and PurePosixPath(str(mount["target"])).is_relative_to(logs_root)
        ]
        defaults = [
            str(EnvironmentPaths.agent_dir),
            str(EnvironmentPaths.verifier_dir),
            str(EnvironmentPaths.artifacts_dir),
        ]
        return list(dict.fromkeys([*defaults, *mounted]))

    def _skills_dir(self) -> str:
        """Where Harbor uploads injected skills: the task's absolute ``skills_dir``, or Harbor's default.

        Harbor only injects skills into an absolute directory, so a relative one isn't written to.
        """
        configured = getattr(self.task_env_config, "skills_dir", None)
        return configured if configured and configured.startswith("/") else DEFAULT_SKILLS_DIR

    def _writable_paths(self) -> tuple[str, ...]:
        """Every path Harbor writes to, plus any the runner added.

        That's the log directories, the tests and solution Harbor uploads, where it installs agents,
        where it uploads skills when the run gives the agent any, and the working directory. Backends that
        restrict the filesystem make these writable or refuse the task.
        """
        paths = [
            *self._log_dirs(),
            str(EnvironmentPaths.tests_dir),
            str(EnvironmentPaths.solution_dir),
            INSTALLED_AGENT_DIR,
        ]
        # Harbor uploads skills only to the agent's sandbox. A separate verifier gets the same kwargs, and its
        # config usually names no skills directory, so it would ask for Harbor's default, which it never uses.
        if self._inject_skills and sandbox_role(self.session_id, self.trial_paths.trial_dir.name) == "agent":
            paths.append(self._skills_dir())
        if self._workdir and self._workdir != "/":
            paths.append(self._workdir)
        return tuple(dict.fromkeys([*paths, *self._extra_writable_paths]))

    def _resources(self) -> Resources:
        """The task's CPU, memory, GPU and disk limits.

        When the task marks CPU or memory as a request rather than a limit, it's left out instead of
        being turned into a hard cap.
        """
        cpu = self._resource_limit_value("cpu", auto_mode=ResourceMode.LIMIT)
        memory = self._resource_limit_value("memory", auto_mode=ResourceMode.LIMIT)

        disk: int | None = None
        if self._enforce_disk_limit and self._effective_storage_mb is not None:
            disk = self._effective_storage_mb
            if self._max_disk_mb is not None:
                disk = min(disk, self._max_disk_mb)

        return Resources(
            cpu=float(cpu) if cpu is not None else None,
            memory_mib=int(memory) if memory is not None else None,
            disk_mib=disk,
            gpus=self._effective_gpus,
        )

    def _ttl_s(self) -> float | None:
        """How long the sandbox may live: ``sandbox_timeout_sec``, shortened if the run's expiry comes sooner."""
        if self._sandbox_expires_at is None:
            return self._sandbox_timeout_sec

        left = (self._sandbox_expires_at - datetime.now(UTC)).total_seconds()
        if left <= 0:
            raise RuntimeError(f"no sandbox is created after the run's expiry, {self._sandbox_expires_at.isoformat()}")
        return min(self._sandbox_timeout_sec, left) if self._sandbox_timeout_sec is not None else left

    async def _spec(self, backend: SandboxBackend, ttl_s: float | None) -> SandboxSpec:
        """The sandbox this trial needs, for the backend to create or refuse."""
        role = sandbox_role(self.session_id, self.trial_paths.trial_dir.name)
        return SandboxSpec(
            image=self._image,
            name_hint=f"harbor-{role}",
            # Only the image's own ENV. The task's and agent's variables can hold keys, so they go with each command.
            env=self._image_env.get(self._image, {}),
            workdir=self._workdir,
            resources=self._resources(),
            egress=await self._egress_for(backend),
            labels=self._metadata,
            ttl_s=ttl_s,
            ready_timeout_s=self._ready_timeout_sec,
            writable_paths=self._writable_paths(),
        )

    @override
    async def start(self, force_build: bool) -> None:
        """Check the task fits the backend, create its sandbox, then prepare Harbor's directories and files."""
        if force_build:
            self.logger.warning("SandboxBackendEnvironment ignores force_build; it runs prebuilt images only.")

        backend = await _shared_backend(self._backend_name, self._backend_options)
        self._egress_note = None
        if self._sandbox_expires_at is not None and not backend.capabilities.server_ttl:
            # Otherwise a runner that dies, or a trial that keeps its sandbox, leaves it running past the deadline.
            raise UnsupportedOperation(
                f"This task can't run on the {self._backend_name} sandbox backend: the run must end by "
                f"{self._sandbox_expires_at.isoformat()}, and the backend doesn't delete sandboxes when their "
                "lifetime ends"
            )
        spec = await self._spec(backend, self._ttl_s())

        # Asked before create, so a task the backend can't run leaves nothing behind to clean up.
        needs = WorkloadNeeds(lifetime_s=spec.ttl_s, longest_command_s=SETUP_COMMAND_TIMEOUT_SEC)
        if reasons := await backend.check(spec, needs):
            raise UnsupportedOperation(
                f"This task can't run on the {self._backend_name} sandbox backend: {'; '.join(reasons)}"
            )

        # Worked out again because ``check`` takes time, and a sandbox created late must still end by the run's expiry.
        spec = spec.model_copy(update={"ttl_s": self._ttl_s()})
        started_at = datetime.now(UTC)
        self._backend = backend
        self._ref = await backend.create(spec)
        self._expires_at = started_at + timedelta(seconds=spec.ttl_s) if spec.ttl_s is not None else None
        self._record_started(self._ref, spec, started_at)

        await self._create_log_dirs()
        await self._upload_environment_dir_after_start()

    async def _create_log_dirs(self) -> None:
        """Create Harbor's log directories, writable by everyone because the agent and verifier may run as
        different users.

        If they can't be created, the start fails here, so the problem isn't later mistaken for the agent's.
        """
        quoted = " ".join(shlex.quote(path) for path in self._log_dirs())
        created = await self.exec(f"mkdir -p {quoted}", cwd="/", timeout_sec=LOG_DIRS_TIMEOUT_SEC, user="root")
        if created.return_code != 0:
            raise RuntimeError(
                f"Could not create Harbor's log directories (exit {created.return_code}): "
                f"{(created.stderr or created.stdout or '').strip()[-2000:]}"
            )

        opened = await self.exec(f"chmod 777 {quoted}", cwd="/", timeout_sec=LOG_DIRS_TIMEOUT_SEC, user="root")
        if opened.return_code != 0:
            self.logger.warning(
                "Could not make Harbor's log directories writable by everyone (exit %s): %s",
                opened.return_code,
                opened.stderr or opened.stdout,
            )

    def _record_started(self, ref: SandboxRef, spec: SandboxSpec, started_at: datetime) -> None:
        """Write how the sandbox was created into the trial directory, for whoever audits the run.

        Each sandbox gets its own file, because the agent and a separate verifier share the directory.
        """
        self._record = {
            "backend": self._backend_name,
            "sandbox_id": ref.id,
            "sandbox_name": ref.name,
            "session_id": self.session_id,
            "role": sandbox_role(self.session_id, self.trial_paths.trial_dir.name),
            "network_mode": self._network_policy.network_mode.value,
            "egress_note": self._egress_note,
            "spec": spec.model_dump(mode="json"),
            "started_at": started_at.isoformat(),
            "stopped_at": None,
            "deleted_at": None,
        }
        self._write_record()

    def _write_record(self) -> None:
        """Write the record by renaming a finished file into place, so a failed write keeps the old one. Never raises."""
        if self._record is None:
            return
        path = self.trial_paths.trial_dir / sandbox_record_filename(RECORD_PREFIX, self._record["sandbox_id"])
        temporary = path.with_name(f"{path.name}.tmp")
        try:
            self.trial_paths.trial_dir.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(self._record, indent=2))
            temporary.replace(path)
        except OSError:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
            self.logger.warning("Could not record the sandbox this trial ran in", exc_info=True)

    @override
    async def stop(self, delete: bool) -> None:
        """Record why the sandbox died if it did, then delete it if ``delete`` is set.

        Harbor calls ``stop`` for every environment it started, before it writes the trial's result,
        so this is where every sandbox that died partway through a trial gets noticed. Without
        ``delete`` the sandbox is left for whoever asked to keep it.

        The delete runs in a ``finally``, so a cancel during the status check or a failed record write
        can't leave the sandbox running. The sandbox is released only once ``delete`` succeeds, so a
        failed delete can be retried with another ``stop``. A retry doesn't check the sandbox again: if
        the first delete took effect but its answer was lost, the sandbox is gone because of it, not
        because it died. The backend itself stays open, because other trials in this process share it.
        """
        backend, ref = self._backend, self._ref
        if backend is None or ref is None:
            return

        first_stop, self._stopping = not self._stopping, True
        if first_stop and self._record is not None:
            # Set before the status check, so a cancel during it still records when the trial let the sandbox go.
            self._record["stopped_at"] = datetime.now(UTC).isoformat()
            self._write_record()
        try:
            if first_stop:
                await self._record_termination(backend, ref)
        finally:
            if delete:
                await backend.delete(ref)
                if self._record is not None:
                    self._record["deleted_at"] = datetime.now(UTC).isoformat()
                    self._write_record()
            self._backend, self._ref = None, None

    async def _record_termination(self, backend: SandboxBackend, ref: SandboxRef) -> None:
        """If the sandbox died, write why into the trial directory. Never raises, so the trial's own result stands.

        When the backend reported the sandbox lost, its message is recorded, because it usually names
        the cause, such as a platform limit. Otherwise the backend is asked about the sandbox's state.
        """
        role = sandbox_role(self.session_id, self.trial_paths.trial_dir.name)
        if self._lost is not None:
            termination: SandboxTermination | None = SandboxTermination(
                backend=backend.name,
                sandbox_id=ref.id,
                role=role,
                cause=TerminationCause.UNKNOWN,
                detail=f"the backend lost the sandbox: {self._lost}",
                observed_at=datetime.now(UTC),
            )
        else:
            termination = await check_termination(
                _BackendTerminationDiagnostics(backend, ref),
                ref.id,
                expires_at=self._expires_at,
                role=role,
                budget_sec=TERMINATION_CHECK_BUDGET_SEC,
                logger=self.logger,
            )
        if termination is None:
            return

        self.logger.warning("Sandbox %s stopped before the trial finished with it: %s", ref.name, termination.detail)
        try:
            write_termination(self.trial_paths.trial_dir, termination)
        except OSError:
            self.logger.warning("Could not record why sandbox %s stopped", ref.name, exc_info=True)

    async def _call[T](self, operation: Awaitable[T]) -> T:
        """Run one backend call, remembering a lost sandbox so ``stop`` can record the backend's reason."""
        try:
            return await operation
        except SandboxLost as exc:
            self._lost = self._lost or exc
            raise

    def _require(self) -> tuple[SandboxBackend, SandboxRef]:
        """The backend and sandbox, or an error if ``start`` hasn't created one or ``stop`` has released it."""
        if self._backend is None or self._ref is None:
            raise RuntimeError("Sandbox not found. Please start the environment first.")
        return self._backend, self._ref

    async def _own_user_names(self, backend: SandboxBackend, ref: SandboxRef) -> tuple[str, ...]:
        """The uid and name of the sandbox's own user, read once.

        A command that asks for that user needs no switch, so it can run on backends that can't switch users.
        """
        async with self._sandbox_user_lock:
            if self._sandbox_user is None:
                probe = await self._call(
                    backend.exec(ref, ExecRequest(command="id -u; id -un", cwd="/", timeout_s=USER_PROBE_TIMEOUT_SEC))
                )
                self._sandbox_user = tuple(line.strip() for line in probe.stdout.splitlines() if line.strip())
            return self._sandbox_user

    async def _user_for(self, backend: SandboxBackend, ref: SandboxRef, user: str | int | None) -> str | int | None:
        """The user to ask the backend for: the requested one, if the backend can switch to it.

        Harbor asks for root on the call itself for its own steps, such as ``chmod``. On a backend that
        never runs as root those become the sandbox's own user, with a single warning. Root that comes
        from ``default_user`` is the task's agent or verifier identity, which Harbor sets for a whole
        phase, so it's refused: running the tests as another user could fail them for the
        environment's sake. Any other user the backend can't switch to is refused too.
        """
        resolved = self._resolve_user(user)
        if resolved is None:
            return None

        is_root = str(resolved) in ("root", "0")
        capabilities = backend.capabilities
        if (is_root and capabilities.exec_as_root) or (not is_root and capabilities.exec_as_other_users):
            return resolved
        if str(resolved) in await self._own_user_names(backend, ref):
            return None

        if is_root and user is None:
            raise UnsupportedOperation(
                f"the task runs its agent or verifier as {resolved!r}, and the {self._backend_name} sandbox backend "
                "never runs anything as root"
            )
        if is_root:
            if not self._warned_root:
                self._warned_root = True
                self.logger.warning(
                    "The %s sandbox backend never runs commands as root, so they run as the sandbox's own user. "
                    "Commands that really need root, such as package installs, will fail.",
                    self._backend_name,
                )
            return None
        raise UnsupportedOperation(
            f"the {self._backend_name} sandbox backend runs every command as the sandbox's own user, so it can't "
            f"run one as {resolved!r}"
        )

    @override
    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        """Run a command in ``cwd``, or the working directory, with the task's and agent's environment variables."""
        result = await self._exec(command, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user)
        return ExecResult(stdout=result.stdout, stderr=result.stderr, return_code=result.exit_code)

    async def _exec(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        user: str | int | None = None,
    ) -> BackendExecResult:
        """``exec``, returning the backend's own result, which says whether the output was cut short."""
        backend, ref = self._require()
        merged = self._merge_env(env) or {}
        self._refuse_credentials(backend, merged)
        request = ExecRequest(
            command=command,
            cwd=cwd or self._workdir,
            env=merged,
            timeout_s=float(timeout_sec) if timeout_sec else None,
            user=await self._user_for(backend, ref, user),
        )
        result = await self._call(backend.exec(ref, request))
        if result.stdout_truncated or result.stderr_truncated:
            dropped = " and ".join(
                name for name, cut in (("stdout", result.stdout_truncated), ("stderr", result.stderr_truncated)) if cut
            )
            self.logger.warning("The %s sandbox backend kept only part of a command's %s", self._backend_name, dropped)
        return result

    def _refuse_credentials(self, backend: SandboxBackend, env: Mapping[str, str]) -> None:
        """Refuse to send credentials to a backend that may keep a command's env where others can read it.

        Raises:
            UnsupportedOperation: ``env`` has a variable named like a credential, and the backend doesn't
                declare ``confidential_exec_env``.
        """
        if backend.capabilities.confidential_exec_env:
            return
        if names := sorted(name for name in env if SENSITIVE_ENV_NAME.search(name)):
            raise UnsupportedOperation(
                f"The {self._backend_name} sandbox backend may keep a command's environment where others can read it, "
                f"so it can't be sent credentials ({', '.join(names)})"
            )

    @override
    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        """Upload one file, keeping its permission bits so scripts stay executable."""
        backend, ref = self._require()
        source = Path(source_path)
        await self._call(
            backend.write_file(
                ref, self._sandbox_path(target_path), source.read_bytes(), mode=stat.S_IMODE(source.stat().st_mode)
            )
        )

    @override
    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        """Upload a directory tree as one archive, keeping modes, symlinks and empty directories."""
        backend, ref = self._require()
        await self._call(upload_dir(backend, ref, Path(source_dir), self._sandbox_path(target_dir)))

    @override
    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        """Download one file, creating its local parent directory."""
        backend, ref = self._require()
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(await self._call(backend.read_file(ref, self._sandbox_path(source_path))))

    @override
    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        """Download a directory tree. Archive entries that would land outside ``target_dir`` are refused."""
        backend, ref = self._require()
        await self._call(download_dir(backend, ref, self._sandbox_path(source_dir), Path(target_dir)))

    @override
    async def download_dir_filtered(
        self,
        *,
        source_dir: str,
        target_dir: Path | str,
        include: Sequence[str] | None = None,
        exclude: Sequence[str] | None = None,
        protect: Sequence[str] | None = None,
    ) -> None:
        """Download the whole directory, then keep the files the patterns select, plus ``protect``.

        Harbor's own version picks the files from a ``find`` listing and takes it as complete when
        ``find`` exits 0. A backend may keep only part of a command's output, and a listing cut at a
        whole line looks complete, so files such as ``reward.txt`` would be left out without any
        error. Filtering a full copy can't miss a file. Excluded files are transferred and then
        dropped, which costs bandwidth only when a run sets log filters at all.
        """
        from harbor.utils.path_filter import filter_paths_by_patterns  # Harbor 0.24 only, like this method

        source = self._sandbox_path(source_dir)

        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as scratch:
            whole = Path(scratch)
            await self.download_dir(source, whole)
            paths = [path.relative_to(whole).as_posix() for path in whole.rglob("*") if not path.is_dir()]
            selected = filter_paths_by_patterns(paths, include=include, exclude=exclude)
            selected += [path for path in paths if path in set(protect or ()) and path not in selected]
            for relative in selected:
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(whole / relative, destination, follow_symlinks=False)


def _with_timezone(moment: datetime) -> datetime:
    """``moment`` with a time zone, reading a time given without one as UTC."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
