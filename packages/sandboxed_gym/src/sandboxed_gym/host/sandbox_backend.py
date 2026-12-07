# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A job-host provider that runs the Gym host on any registered ``nhx_sandbox`` sandbox backend.

The orchestrator asks a host provider for one sandbox running the Gym host, and talks to it over HTTP. This
provider creates that sandbox through a backend picked by name from the ``nhx_sandbox.backends`` entry
points, so the host can run on a sandbox service whose backend lives in another package. It needs only what
every backend offers (commands, files and labels), which shapes how it works:

- **No route into the sandbox.** Requests reach the host through a mailbox of files (``mailbox.py``), which
  the orchestrator sees as a server on the job's loopback.
- **No volumes.** The job's staged environment and dataset are copied in at create, from the job's storage
  under ``root_dir``. Nothing is read back: results come back in the rollout responses.
- **No secrets in commands.** The host's environment holds the job's secrets, so it goes in as a file that's
  deleted once read. A backend may log a command's arguments.
- **No episode sandboxes yet.** The broker that creates them runs in the job, and nothing in the sandbox can
  reach it. The host gets a broker address that never resolves and says why, so an environment that asks for
  an episode fails at once with that reason.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nhx_sandbox.backends.registry import create_backend
from nhx_sandbox.core.archive import upload_dir
from nhx_sandbox.core.backend import (
    ExecRequest,
    PlatformEgress,
    Resources,
    SandboxBackend,
    SandboxRef,
    SandboxSpec,
    WorkloadNeeds,
)
from nhx_sandbox.core.errors import UnsupportedOperation
from nhx_sandbox.egress import EgressPolicy, EgressRule

from sandboxed_gym.config import JOB_ID_METADATA_KEY
from sandboxed_gym.host.mailbox import (
    GUEST_SOURCE,
    HostExited,
    HostUnreachable,
    LoopbackShim,
    MailboxError,
    MailboxResponse,
    SandboxMailbox,
)
from sandboxed_gym.host.models import (
    GymHostBootstrapFailed,
    GymHostHandle,
    GymHostSpec,
    GymHostVolumeMount,
    render_host_error,
)
from sandboxed_gym.quantity import quantity_bytes
from sandboxed_gym.wire import BROKER_TOKEN_ENV, BROKER_URL_ENV

LOGGER = logging.getLogger(__name__)

PROVIDER_NAME = "sandbox-backend"
#: The Gym host's own command, as the OpenSandbox provider starts it.
_DEFAULT_RUNTIME_ENTRYPOINT = ("python", "-I", "-u", "-m", "sandboxed_gym.runtime.gym_host_runtime")
_HEALTH_POLL_S = 2.0
_START_TIMEOUT_S = 120.0
_STOP_TIMEOUT_S = 30.0
#: The broker address the host gets. ``.invalid`` never resolves, so an episode request fails at once.
NO_EPISODES_BROKER_URL = "http://episode-sandboxes-unavailable-on-sandbox-backend.invalid"
_NO_EPISODES_ENV = {
    "NHX_BROKER_URL": NO_EPISODES_BROKER_URL,
    BROKER_URL_ENV: NO_EPISODES_BROKER_URL,
    # In place of the job's broker token, which nothing in the sandbox could use.
    "NHX_BROKER_TOKEN": "unavailable",
    BROKER_TOKEN_ENV: "unavailable",
}


@dataclass
class _Host:
    """A running host: its sandbox, and the mailbox and shim that reach it."""

    ref: SandboxRef
    mailbox: SandboxMailbox
    shim: LoopbackShim


class SandboxBackendGymHostProvider:
    """Runs the job's Gym host on a sandbox backend picked by name.

    Args:
        backend: The backend's registered name, such as an operator-installed managed-service backend.
        backend_options: Options for that backend. They shape sandboxes only: a backend reads its endpoint and
            credentials from operator config, never from options.
        root_dir: The local directory the job's storage is under. A mount's ``pvc_claim`` and ``sub_path``
            become ``<root_dir>/<pvc_claim>/<sub_path>``, as in the Docker provider. Required when the host has
            an environment or dataset to copy in.
        state_dir: Where the provider keeps its files in the sandbox: the guest program, the mailbox and the
            host's log. Must be writable.
        platform_egress: Use the platform's network rules for the host instead of its egress allowlist.
            Required on a backend that can't set egress per sandbox.
        python: The image's Python, which runs the guest program.
        mailbox_wait_s: How long one mailbox round waits in the sandbox for a response.
    """

    name = PROVIDER_NAME

    def __init__(
        self,
        backend: str,
        backend_options: Mapping[str, Any] | None = None,
        root_dir: str | None = None,
        state_dir: str = "/workspace/nhx-gym-host",
        platform_egress: bool = False,
        python: str = "python3",
        mailbox_wait_s: float = 20.0,
    ) -> None:
        if not state_dir.startswith("/"):
            raise ValueError(f"state_dir must be absolute, got {state_dir!r}")

        self._backend_name = backend
        self._backend_options = dict(backend_options or {})
        self._root = Path(root_dir).expanduser() if root_dir else None
        self._state_dir = state_dir.rstrip("/")
        self._guest_path = f"{self._state_dir}/mailbox_guest.py"
        self._platform_egress = platform_egress
        self._python = python
        self._mailbox_wait_s = mailbox_wait_s

        self._backend: SandboxBackend | None = None
        self._hosts: dict[str, _Host] = {}

    # --- Create ------------------------------------------------------------------------------------------------

    async def create_host(self, spec: GymHostSpec) -> GymHostHandle[SandboxBackendGymHostProvider]:
        """Create the sandbox, copy the job's files in, start the host, and serve its URLs on loopback."""
        backend = await self._sandbox_backend()
        sandbox_spec = self._sandbox_spec(spec)
        needs = WorkloadNeeds(lifetime_s=float(spec.ttl_s)) if spec.ttl_s else WorkloadNeeds()
        if reasons := await backend.check(sandbox_spec, needs):
            raise UnsupportedOperation(
                f"the Gym host can't run on the {self._backend_name} backend: {'; '.join(reasons)}"
            )

        ref = await backend.create(sandbox_spec)
        try:
            await self._upload_inputs(backend, ref, spec)
            await self._launch_host(backend, ref, spec)
        except BaseException:
            # Don't leave a sandbox behind for a host that never started.
            with contextlib.suppress(Exception):
                await backend.delete(ref)
            raise

        host = self._connect(backend, ref, spec.runtime_http_port)
        self._hosts[ref.id] = host
        LOGGER.info("Gym host %s started in sandbox %s; served on %s", spec.job_id, ref.name, host.shim.url)
        return GymHostHandle(
            host_id=ref.id,
            health_url=f"{host.shim.url}/health",
            rollout_url=f"{host.shim.url}/rollouts/run",
            provider=self,
        )

    def _sandbox_spec(self, spec: GymHostSpec) -> SandboxSpec:
        """Translate the orchestrator's host spec into the backend interface's sandbox spec."""
        mounts = [spec.environment_mount, spec.workspace_mount, spec.dataset_mount]
        # The mount paths are copied into rather than mounted, so they have to be writable.
        writable = (self._state_dir, *(mount.mount_path for mount in mounts if mount is not None))
        return SandboxSpec(
            image=spec.runtime_image,
            name_hint="gym-host",
            # The job id label is how the reaper finds this sandbox again.
            labels={JOB_ID_METADATA_KEY: spec.job_id, **{str(k): str(v) for k, v in spec.labels.items()}},
            resources=_resources(spec.resources),
            egress=self._egress(spec),
            ttl_s=float(spec.ttl_s) if spec.ttl_s else None,
            ready_timeout_s=spec.ready_timeout_s or 600.0,
            writable_paths=tuple(dict.fromkeys(writable)),
        )

    def _egress(self, spec: GymHostSpec) -> EgressPolicy | PlatformEgress:
        """The host's egress: its allowlist as a policy, or the platform's rules when ``platform_egress`` is set."""
        if self._platform_egress:
            return PlatformEgress(reason="the Gym host reaches its model through the platform's network rules")
        if spec.allow_internet:
            raise UnsupportedOperation(
                "the Gym host's allow_internet can't be expressed as a per-sandbox egress policy; set the "
                "provider's platform_egress to use the platform's network rules instead"
            )
        return EgressPolicy(rules=tuple(EgressRule(target=rule.host) for rule in spec.egress_allow))

    async def _upload_inputs(self, backend: SandboxBackend, ref: SandboxRef, spec: GymHostSpec) -> None:
        """Upload the guest program and the job's staged environment and dataset."""
        await backend.write_file(ref, self._guest_path, GUEST_SOURCE.read_bytes())
        await self._copy_in(backend, ref, spec.environment_mount)
        if spec.dataset_mount is not None:
            await self._copy_in(backend, ref, spec.dataset_mount)

    async def _copy_in(self, backend: SandboxBackend, ref: SandboxRef, mount: GymHostVolumeMount) -> None:
        """Copy a mount's directory from the job's storage into the sandbox at its mount path."""
        if self._root is None:
            raise ValueError(f"the {PROVIDER_NAME} host provider needs root_dir to copy {mount.mount_path} in")

        source = self._root / mount.pvc_claim
        if mount.sub_path:
            source = source / mount.sub_path
        if not source.is_dir():
            # Treated like an empty volume: the host reports the missing package itself, naming what it expected.
            LOGGER.warning("nothing to copy to %s: %s is not a directory", mount.mount_path, source)
            return

        await upload_dir(backend, ref, source, mount.mount_path)

    async def _launch_host(self, backend: SandboxBackend, ref: SandboxRef, spec: GymHostSpec) -> None:
        """Write the host's environment file and start the host in the background."""
        env_file = f"{self._state_dir}/host-env.json"
        await backend.write_file(ref, env_file, json.dumps(_host_env(spec, self._state_dir)).encode(), mode=0o600)

        command = shlex.join(
            [
                self._python,
                "-I",
                self._guest_path,
                "start",
                self._state_dir,
                env_file,
                spec.workspace_mount.mount_path,
                str(spec.runtime_http_port),
                "--",
                *(spec.entrypoint or _DEFAULT_RUNTIME_ENTRYPOINT),
            ]
        )
        result = await backend.exec(ref, ExecRequest(command=command, timeout_s=_START_TIMEOUT_S))
        if result.exit_code != 0:
            detail = (result.stderr or result.stdout).strip()[-2000:]
            raise GymHostBootstrapFailed(f"the Gym host in sandbox {ref.name} didn't start: {detail}")

    def _connect(self, backend: SandboxBackend, ref: SandboxRef, port: int) -> _Host:
        """Open the mailbox to a started host, and the loopback server in front of it."""
        mailbox = SandboxMailbox(
            backend,
            ref,
            guest_path=self._guest_path,
            state_dir=self._state_dir,
            port=port,
            python=self._python,
            wait_s=self._mailbox_wait_s,
        )
        return _Host(ref=ref, mailbox=mailbox, shim=LoopbackShim(mailbox, asyncio.get_running_loop()))

    # --- Readiness ---------------------------------------------------------------------------------------------

    async def wait_ready(self, handle: GymHostHandle[SandboxBackendGymHostProvider], timeout_s: float) -> None:
        """Wait until the host reports ready. Fails early if its process exits or it reports a failed start."""
        host = self._require(handle)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        last_reason: str | None = None

        while (remaining := deadline - loop.time()) > 0:
            try:
                reason = await self._not_ready_reason(host, remaining)
            except TimeoutError:
                break
            if reason is None:
                return
            last_reason = reason
            await asyncio.sleep(_HEALTH_POLL_S)

        message = f"the Gym host in sandbox {host.ref.name} was not ready within {timeout_s:g}s"
        if last_reason:
            message += f": {last_reason}"
        raise TimeoutError(_with_tail(message, await host.mailbox.host_log_tail()))

    async def _not_ready_reason(self, host: _Host, timeout_s: float) -> str | None:
        """Ask the host for ``/health`` once. Returns None if it's ready, or why it isn't yet.

        Raises:
            GymHostBootstrapFailed: The host will never be ready: it exited, or it reported a failed start.
            TimeoutError: ``timeout_s`` passed without an answer.
        """
        try:
            response = await asyncio.wait_for(host.mailbox.request("GET", "/health"), timeout=timeout_s)
        except HostExited as exc:
            message = f"the Gym host in sandbox {host.ref.name} exited"
            raise GymHostBootstrapFailed(_with_tail(message, exc.log_tail)) from None
        except (HostUnreachable, MailboxError) as exc:
            # The host sets up Gym before it opens its port, so this is the usual answer for the first minutes.
            return str(exc)

        status, body = _health(response)
        if status == "ready":
            return None
        if status == "failed":
            error = render_host_error(body.get("error"))
            raise GymHostBootstrapFailed(f"the Gym host in sandbox {host.ref.name} failed to start: {error}")
        return f"HTTP {response.status} {body!r}"

    # --- Teardown ----------------------------------------------------------------------------------------------

    async def destroy_host(self, handle: GymHostHandle[SandboxBackendGymHostProvider]) -> None:
        """Stop serving the host's URLs, stop the host, and delete its sandbox."""
        host = self._hosts.pop(handle.host_id, None)
        if host is None:
            LOGGER.warning("destroy_host called for unknown Gym host %s", handle.host_id)
            return

        await host.mailbox.aclose()
        await asyncio.to_thread(host.shim.close)

        backend = await self._sandbox_backend()
        await self._stop_host(backend, host.ref)
        try:
            await backend.delete(host.ref)
        except Exception:
            LOGGER.exception("failed to delete the Gym host's sandbox %s", host.ref.name)

        if not self._hosts:
            await self._close_backend()

    async def _stop_host(self, backend: SandboxBackend, ref: SandboxRef) -> None:
        """Stop the host process. Best effort: deleting the sandbox ends it too on most backends."""
        command = shlex.join([self._python, "-I", self._guest_path, "stop", self._state_dir])
        with contextlib.suppress(Exception):
            await backend.exec(ref, ExecRequest(command=command, timeout_s=_STOP_TIMEOUT_S))

    async def destroy_job_sandboxes(self, job_id: str) -> tuple[str, ...]:
        """Delete every sandbox labelled with ``job_id``, including ones another process created.

        The reaper calls this on a fresh provider, to clean up after a job that crashed or was cancelled.
        """
        if not job_id:
            raise ValueError("sandbox cleanup requires a job id")

        backend = await self._sandbox_backend()
        try:
            found = await backend.list_sandboxes({JOB_ID_METADATA_KEY: job_id})
            # All at once: a managed service can take minutes to confirm each delete.
            outcomes = await asyncio.gather(*(backend.delete(info.ref) for info in found), return_exceptions=True)
        finally:
            if not self._hosts:
                await self._close_backend()

        removed: list[str] = []
        for info, outcome in zip(found, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                LOGGER.warning("could not delete sandbox %s of job %s: %s", info.ref.name, job_id, outcome)
            else:
                removed.append(info.ref.name)
        return tuple(removed)

    # --- Helpers -----------------------------------------------------------------------------------------------

    async def _sandbox_backend(self) -> SandboxBackend:
        """The backend, created on first use: on the event loop that will use it, since its client belongs there."""
        if self._backend is None:
            self._backend = await create_backend(self._backend_name, self._backend_options)
        return self._backend

    async def _close_backend(self) -> None:
        """Close the backend's client. A later call creates a new one."""
        backend, self._backend = self._backend, None
        if backend is not None:
            await backend.aclose()

    def _require(self, handle: GymHostHandle[SandboxBackendGymHostProvider]) -> _Host:
        """The running host behind ``handle``."""
        host = self._hosts.get(handle.host_id)
        if host is None:
            raise KeyError(f"no Gym host {handle.host_id} on this provider")
        return host


def _host_env(spec: GymHostSpec, state_dir: str) -> dict[str, str]:
    """The Gym host's environment: the job's, with the broker replaced and writable home and temp directories."""
    return {
        **spec.bootstrap_env,
        **_NO_EPISODES_ENV,
        # An image's own HOME may be read-only, and Gym's CLI agents keep per-run state there.
        "HOME": f"{state_dir}/home",
        "TMPDIR": f"{state_dir}/tmp",
    }


def _health(response: MailboxResponse) -> tuple[str | None, dict[str, Any]]:
    """The status a ``/health`` response reports (``ready``, ``failed`` or other), and its JSON body."""
    try:
        body = json.loads(response.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, {}
    if not isinstance(body, dict):
        return None, {}

    status = body.get("status")
    # Ready only counts with a 200; a failure is reported whatever the status code.
    if status == "ready" and response.status != 200:
        return None, body
    return status, body


def _resources(resources: Mapping[str, str] | None) -> Resources:
    """The host's size, from Kubernetes-style quantities such as ``1500m`` and ``8Gi``."""
    if not resources:
        return Resources()

    memory = resources.get("memory")
    memory_mib = quantity_bytes(str(memory)) // 2**20 if memory else _optional_int(resources.get("memory_mib"))
    disk = resources.get("ephemeral-storage")
    return Resources(
        cpu=_cpu_cores(resources.get("cpu")),
        memory_mib=memory_mib,
        disk_mib=quantity_bytes(str(disk)) // 2**20 if disk else None,
    )


def _cpu_cores(cpu: str | None) -> float | None:
    """CPU cores from a quantity such as ``2`` or ``1500m``."""
    if not cpu:
        return None
    text = str(cpu)
    return float(text[:-1]) / 1000 if text.endswith("m") else float(text)


def _optional_int(value: str | None) -> int | None:
    """``value`` as an int, or None when it's missing or empty."""
    return int(value) if value not in (None, "") else None


def _with_tail(message: str, tail: list[str]) -> str:
    """``message`` followed by the end of the host's output, if there is any."""
    if not tail:
        return message
    lines = "\n".join(tail)
    return f"{message}\n--- gym host output ({len(tail)} lines) ---\n{lines}"
