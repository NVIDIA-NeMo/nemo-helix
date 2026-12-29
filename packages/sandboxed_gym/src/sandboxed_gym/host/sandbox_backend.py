# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A job-host provider that runs the Gym host on any registered ``nhx_sandbox`` sandbox backend.

What a host provider does: the orchestrator asks it for one sandbox running the Gym host, gets back two URLs
(``/health`` and ``/rollouts/run``), and sends rollouts to them over HTTP. The Docker and OpenSandbox
providers each create that sandbox in their own way. This one creates it through a ``SandboxBackend``, the
generic interface in ``nhx_sandbox``, so any sandbox service with a backend can host Gym.

How a sandbox service plugs in
------------------------------
1. The service's backend lives in its own package. It implements ``SandboxBackend`` and registers itself in
   the ``nhx_sandbox.backends`` entry-point group, for example ``my-service = "my_pkg.backend:create"``.
2. The operator installs that package in the eval job's image. The backend reads its endpoint and
   credentials from operator config, such as a mounted token file, never from options a job author writes.
3. The job's config selects this provider with ``backend: my-service``. ``backend_options`` may only shape
   sandboxes, such as a size profile.

What the provider needs from a backend: creating and deleting sandboxes, running commands, writing and
reading files, uploading a directory, and finding sandboxes by label. It doesn't need anything else, which
is why it works on a managed service that offers no more than that:

- **No route into the sandbox.** The orchestrator always calls a server on the job's own loopback, which
  carries each request to the host in one of two ways (see below).
- **No volumes.** The job's staged environment and dataset are copied in at create, from the job's storage
  under ``root_dir``. Nothing is read back: results come back in the rollout responses.
- **Works with one command at a time.** A managed service may run only one command per sandbox at once, so
  the provider never runs two.
- **No per-sandbox egress needed.** With ``platform_egress``, the host uses the platform's network rules.
- **Trusts the platform's CA when given one.** With ``trusted_ca_file``, the CA the job trusts for the platform is
  uploaded and added to the host's CA bundles, so an agent in the sandbox can call the platform's inference gateway
  over HTTPS even when its certificate chains to a private CA. The sandbox's image never knows that CA.

How requests reach the host
---------------------------
Either way, a small helper program (``mailbox_guest.py``) is uploaded into the sandbox and run with the
backend's ordinary commands to start the host, stop it, and read its status and output.

- **Port connections**, when the backend sets ``capabilities.port_connections`` and implements
  ``PortConnector``, such as a managed sandbox runtime whose profile allows ports. The loopback server is a
  :class:`~sandboxed_gym.host.port_forwarder.PortForwarder`: each connection to it opens one port connection
  to the host's port and copies bytes both ways. Requests and responses stream as they would on a direct
  connection, heartbeats included, so they add no transit time, and no command runs per request. Readiness
  checks go through it too: a refused port means the host is still setting up.
- **The mailbox**, on any other backend: requests and responses travel as files (``mailbox.py``), carried
  in rounds of commands, which the loopback server (``LoopbackShim``) waits on. Each request can wait up to a
  round to go in and another to come back, which callers add to their timeouts (``transit_s``).

A port connection that drops mid-request leaves the request's outcome unknown, and the stream drops whenever
the backend's connection does, such as when a managed runtime restarts. So port connections require
``sandbox.rollout_protocol: async``: the orchestrator then submits each batch under its own id and polls for
the results, and a dropped connection costs a retry rather than the batch. A host on ``sync``, which holds
one connection open per batch for as long as the rollouts take, is refused before its sandbox is created.

Not supported yet:

- **Episode sandboxes.** The broker that creates them runs in the job, and nothing in the sandbox can reach
  it. The host gets a broker address that never resolves and says why, so an environment that asks for an
  episode fails at once with that reason.
- **Agent bundles**, which deliver an agent CLI such as Codex into the sandbox. They need support in the
  backend interface first.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import shlex
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from nhx_sandbox.backends.registry import create_backend
from nhx_sandbox.core.archive import upload_dir
from nhx_sandbox.core.backend import (
    ExecRequest,
    PlatformEgress,
    PortConnector,
    Resources,
    SandboxBackend,
    SandboxRef,
    SandboxSpec,
    WorkloadNeeds,
)
from nhx_sandbox.core.errors import UnsupportedOperation
from nhx_sandbox.egress import EgressAllowlist, EgressPolicy, build_egress_policy
from nhx_sandbox.trusted_ca import TRUST_CA_SCRIPT, TrustedCaPaths, certificates_only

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
    _RefuseRedirects,
    render_host_error,
)
from sandboxed_gym.host.port_forwarder import PortForwarder
from sandboxed_gym.quantity import quantity_bytes
from sandboxed_gym.runtime.gym_host_runtime import JOB_ENV_ENV_KEY, decode_job_env, secret_values
from sandboxed_gym.wire import BROKER_TOKEN_ENV, BROKER_URL_ENV

LOGGER = logging.getLogger(__name__)

PROVIDER_NAME = "sandbox-backend"
#: The Gym host's own command, as the OpenSandbox provider starts it.
_DEFAULT_RUNTIME_ENTRYPOINT = ("python", "-I", "-u", "-m", "sandboxed_gym.runtime.gym_host_runtime")
#: Pause between readiness checks. Through the mailbox, each check is itself a round of several seconds.
_HEALTH_POLL_S = 2.0
#: How long one readiness check through port connections may wait for the host's answer.
_HEALTH_REQUEST_S = 30.0
#: The most of a ``/health`` response that is read. The body comes from the sandbox, so it is bounded. The largest
#: real one is a failed setup's error with the end of the host's output, about 40 KB and a few times that once
#: escaped, so this leaves room.
_MAX_HEALTH_BODY_BYTES = 1024 * 1024
#: How long the command that launches the host may take. It only starts the host in the background.
_START_TIMEOUT_S = 120.0
#: How long the command that builds the CA bundles may take. It only concatenates a few files.
_TRUST_CA_TIMEOUT_S = 60.0
#: How long the command that stops the host may take before the sandbox is deleted anyway.
_STOP_TIMEOUT_S = 30.0
#: How long a readiness timeout may wait for the host's output to include in its message.
_LOG_TAIL_WAIT_S = 10.0
#: What a mailbox round may take beyond its wait in the sandbox, as ``SandboxMailbox`` allows it.
_ROUND_OVERHEAD_S = 60.0
#: The broker address the host gets. ``.invalid`` never resolves, so an episode request fails at once.
NO_EPISODES_BROKER_URL = "http://episode-sandboxes-unavailable-on-sandbox-backend.invalid"
#: Replaces the job's broker settings in the host's environment, under both names the host and Gym read.
_NO_EPISODES_ENV = {
    "NHX_BROKER_URL": NO_EPISODES_BROKER_URL,
    BROKER_URL_ENV: NO_EPISODES_BROKER_URL,
    # In place of the job's broker token, which nothing in the sandbox could use.
    "NHX_BROKER_TOKEN": "unavailable",
    BROKER_TOKEN_ENV: "unavailable",
}


@dataclass
class _Host:
    """A running host: its sandbox, its mailbox, and the loopback server in front of it.

    Exactly one of ``shim`` and ``forwarder`` is set, by how requests reach the host. The mailbox is there
    either way, because it also reads whether the host is still running and what it printed.
    """

    ref: SandboxRef
    mailbox: SandboxMailbox
    shim: LoopbackShim | None = None
    forwarder: PortForwarder | None = None

    @property
    def url(self) -> str:
        """The base URL of the loopback server the orchestrator calls."""
        if self.forwarder is not None:
            return self.forwarder.url
        if self.shim is not None:
            return self.shim.url
        raise RuntimeError("the host has no loopback server")


class SandboxBackendGymHostProvider:
    """Runs the job's Gym host on a sandbox backend picked by name.

    One provider serves one job. The orchestrator calls it from a single event loop for the job's whole life,
    which matters here: the backend's client belongs to the loop it was created on.

    Args:
        backend: The backend's registered name, such as an operator-installed managed-service backend.
        backend_options: Options for that backend. They shape sandboxes only: a backend reads its endpoint and
            credentials from operator config, never from options.
        root_dir: The local directory the job's storage is under. A mount's ``pvc_claim`` and ``sub_path``
            become ``<root_dir>/<pvc_claim>/<sub_path>``, as in the Docker provider. Unset when the job staged
            nothing, and then nothing is copied in.
        state_dir: Where the provider keeps its files in the sandbox: the mailbox's helper program, its
            request and response files, and the host's log. Must be writable.
        platform_egress: Use the platform's network rules for the host instead of its egress allowlist.
            Required on a backend that can't set egress per sandbox.
        python: The image's Python, which runs the mailbox's helper program.
        mailbox_wait_s: How long one mailbox round waits in the sandbox for a response.
        trusted_ca_file: A CA bundle in the job's own filesystem, the one the job trusts for the platform. The
            host trusts it too, alongside its image's roots, so it can reach the platform over HTTPS with a private
            CA. Set by Evals from the job's environment, never by a job author.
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
        trusted_ca_file: str | None = None,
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
        self._trusted_ca_file = Path(trusted_ca_file) if trusted_ca_file else None
        # Under the state directory, which every backend lets the sandbox's user write; /etc and /tmp may not be.
        self._trusted_ca = TrustedCaPaths(f"{self._state_dir}/tls")

        # Created on first use, on the orchestrator's loop (see _sandbox_backend).
        self._backend: SandboxBackend | None = None
        # Running hosts by sandbox id, which is also the handle's host_id.
        self._hosts: dict[str, _Host] = {}

    # --- Create ------------------------------------------------------------------------------------------------

    async def create_host(self, spec: GymHostSpec) -> GymHostHandle[SandboxBackendGymHostProvider]:
        """Create the Gym host's sandbox and start the host in it, then return the URLs the orchestrator uses.

        Steps: ask the backend whether it can run this host at all, create the sandbox, upload the mailbox's
        helper and the job's files, start the host in the background, and put a loopback server in front of
        it. The returned URLs point at that loopback server, not at the sandbox.

        The host is still setting up when this returns; the orchestrator calls ``wait_ready`` next. If any step
        after creating the sandbox fails, the sandbox is deleted before the error is raised.

        Raises:
            UnsupportedOperation: The backend can't run this host, such as one that needs open internet on a
                backend without ``platform_egress``. Nothing was created.
            GymHostBootstrapFailed: The command that starts the host failed.
        """
        backend = await self._sandbox_backend()
        try:
            host = await self._start(backend, spec)
        except BaseException:
            # The orchestrator gets no handle for a host that didn't start, so nothing else would close the
            # backend's client. It stays open while other hosts use it.
            if not self._hosts:
                with contextlib.suppress(Exception):
                    await self._close_backend()
            raise

        self._hosts[host.ref.id] = host
        route = "port connections" if host.forwarder is not None else "the mailbox"
        LOGGER.info(
            "Gym host %s started in sandbox %s; served on %s through %s", spec.job_id, host.ref.name, host.url, route
        )
        return GymHostHandle(
            host_id=host.ref.id,
            health_url=f"{host.url}/health",
            rollout_url=f"{host.url}/rollouts/run",
            provider=self,
            # Port connections stream like a direct connection, so only the mailbox adds transit time.
            transit_s=0.0 if host.forwarder is not None else self._transit_s,
        )

    async def _start(self, backend: SandboxBackend, spec: GymHostSpec) -> _Host:
        """Check, create and fill the host's sandbox, start the host, and connect to it.

        Raises:
            UnsupportedOperation: The backend can't run this host. Nothing was created.
        """
        sandbox_spec = self._sandbox_spec(spec)
        through_ports = _port_connector(backend) is not None

        # Ask first, so an unsupported host fails before anything is created or billed.
        needs = WorkloadNeeds(
            lifetime_s=float(spec.ttl_s) if spec.ttl_s else None,
            longest_command_s=self._longest_command_s(through_ports=through_ports),
        )
        reasons = await backend.check(sandbox_spec, needs)
        if through_ports and spec.rollout_protocol != "async":
            reasons = [*reasons, _SYNC_OVER_PORTS]
        if reasons:
            raise UnsupportedOperation(
                f"the Gym host can't run on the {self._backend_name} backend: {'; '.join(reasons)}"
            )

        ref = await backend.create(sandbox_spec)
        try:
            await self._upload_inputs(backend, ref, spec)
            trusted_env = await self._trust_ca(backend, ref)
            await self._launch_host(backend, ref, spec, trusted_env)
            return await self._connect(backend, ref, spec.runtime_http_port)
        except BaseException:
            # Includes cancellation: don't leave a sandbox behind for a host the orchestrator will never get a
            # handle to.
            with contextlib.suppress(Exception):
                await backend.delete(ref)
            raise

    def _sandbox_spec(self, spec: GymHostSpec) -> SandboxSpec:
        """Translate the orchestrator's host spec into the sandbox spec every backend understands.

        ``GymHostSpec`` is written for providers that mount volumes and expose ports. ``SandboxSpec`` describes
        only what any backend can do: image, labels, size, egress, lifetime and which paths must be writable.
        """
        mounts = [spec.environment_mount, spec.workspace_mount, spec.dataset_mount]
        # The mount paths are copied into rather than mounted, so they have to be writable, as does state_dir.
        writable = (self._state_dir, *(mount.mount_path for mount in mounts if mount is not None))

        return SandboxSpec(
            image=spec.runtime_image,
            name_hint="gym-host",
            # The job id label is how the reaper finds this sandbox again, even from another process. Set last, so a
            # label of the same name in spec.labels can't hide the sandbox from it.
            labels={**{str(k): str(v) for k, v in spec.labels.items()}, JOB_ID_METADATA_KEY: spec.job_id},
            resources=_resources(spec.resources),
            egress=self._egress(spec),
            ttl_s=float(spec.ttl_s) if spec.ttl_s else None,
            ready_timeout_s=spec.ready_timeout_s or 600.0,
            # dict.fromkeys drops duplicates and keeps the order.
            writable_paths=tuple(dict.fromkeys(writable)),
        )

    def _egress(self, spec: GymHostSpec) -> EgressPolicy | PlatformEgress:
        """What the host may reach on the network.

        By default, the host's allowlist (such as the model API's host) becomes a per-sandbox egress policy.
        A backend that can't apply one per sandbox needs ``platform_egress``: the host then gets whatever the
        platform's network rules allow, and the backend's ``check`` refuses the other combination.

        Raises:
            UnsupportedOperation: The host asks for open internet, which a per-sandbox policy can't express.
        """
        if self._platform_egress:
            return PlatformEgress(reason="the Gym host reaches its model through the platform's network rules")

        if spec.allow_internet:
            raise UnsupportedOperation(
                "the Gym host's allow_internet can't be expressed as a per-sandbox egress policy; set the "
                "provider's platform_egress to use the platform's network rules instead"
            )

        # The same policy the OpenSandbox provider sends: the allowed hosts, plus explicit denies for private
        # ranges, so an allowed name can't resolve to an internal address. Only hosts are kept: the backend
        # interface matches on address or name, not port.
        return build_egress_policy(
            EgressAllowlist(
                targets=tuple(rule.host for rule in spec.egress_allow),
                resolver_addresses=spec.resolver_addresses,
            )
        )

    async def _upload_inputs(self, backend: SandboxBackend, ref: SandboxRef, spec: GymHostSpec) -> None:
        """Upload what the host needs before it starts: the mailbox's helper program and the job's files.

        The helper is uploaded from this job's own copy of the package, so both halves of the mailbox always
        come from the same release, whatever version the host image has.
        """
        await backend.write_file(ref, self._guest_path, GUEST_SOURCE.read_bytes())

        # Without root_dir the job staged no environment, so there's nothing to copy. The host then runs the
        # environment its image bundles, and a job that needed a staged package fails at startup naming the missing
        # manifest. A dataset has no such fallback, so _copy_in refuses one without root_dir.
        if self._root is not None:
            await self._copy_in(backend, ref, spec.environment_mount)
        if spec.dataset_mount is not None:
            await self._copy_in(backend, ref, spec.dataset_mount)

    async def _copy_in(self, backend: SandboxBackend, ref: SandboxRef, mount: GymHostVolumeMount) -> None:
        """Copy one of the job's directories into the sandbox, where the host expects its mount.

        Other providers mount the job's storage volume. A backend can't, so the directory is read from the
        job's own copy of that storage (``<root_dir>/<pvc_claim>/<sub_path>``) and uploaded as an archive.

        Raises:
            ValueError: ``root_dir`` isn't set, so there's nowhere to copy from.
        """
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

    async def _trust_ca(self, backend: SandboxBackend, ref: SandboxRef) -> dict[str, str]:
        """Add the job's trusted CA to the sandbox's CA bundles, and return the environment that selects them.

        Nothing happens without ``trusted_ca_file``. The CA is uploaded as a file, since a bundle can be larger than
        one environment value may be, and the bundles are built from it before the host starts, so the host never
        runs without them.

        Only the file's certificates are uploaded, so a private key kept beside them stays out of the sandbox.

        Raises:
            GymHostBootstrapFailed: The CA file couldn't be read or holds no certificate, or the sandbox couldn't
                build the bundles.
        """
        if self._trusted_ca_file is None:
            return {}
        try:
            ca = certificates_only(self._trusted_ca_file.read_bytes())
        except (OSError, ValueError) as exc:
            raise GymHostBootstrapFailed(
                f"the CA this job trusts for the platform, {self._trusted_ca_file}, couldn't be read: {exc}"
            ) from exc

        paths = self._trusted_ca
        await backend.write_file(ref, paths.ca, ca)
        result = await backend.exec(
            ref, ExecRequest(command=TRUST_CA_SCRIPT, env=paths.script_env(), timeout_s=_TRUST_CA_TIMEOUT_S)
        )
        if result.exit_code != 0:
            detail = (result.stderr or result.stdout).strip()[-2000:]
            raise GymHostBootstrapFailed(f"the platform's CA couldn't be added in sandbox {ref.name}: {detail}")
        # The script prints the system bundle it built on, or nothing when the image has none.
        if not result.stdout.strip():
            LOGGER.warning(
                "Sandbox %s's image has no CA bundle, so the Gym host trusts only the platform's CA. Install "
                "ca-certificates in the image so it can reach other HTTPS hosts, such as a model API.",
                ref.name,
            )
        return paths.trusted_env()

    async def _launch_host(
        self, backend: SandboxBackend, ref: SandboxRef, spec: GymHostSpec, trusted_env: Mapping[str, str]
    ) -> None:
        """Start the Gym host in the background, with its environment passed as a file.

        The environment holds the job's secrets, such as the model API key, and a backend may log a command's
        arguments. So it's uploaded as a file only the sandbox's user can read, and the helper's ``start``
        reads it, deletes it, and starts the host with it. ``start`` returns as soon as the host is running;
        the host keeps running after the command ends. The file also names the secret values, which the helper
        masks out of the host's output before returning any of it (see ``_masked_values``).

        Raises:
            GymHostBootstrapFailed: ``start`` failed, such as when the image has no usable Python.
        """
        env_file = f"{self._state_dir}/host-env.json"
        env = {**_host_env(spec, self._state_dir), **trusted_env}
        payload = {"env": env, "mask": _masked_values(env)}
        await backend.write_file(ref, env_file, json.dumps(payload).encode(), mode=0o600)

        # mailbox_guest.py start STATE ENV_FILE WORKDIR PORT -- <the host's command>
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

    async def _connect(self, backend: SandboxBackend, ref: SandboxRef, port: int) -> _Host:
        """Open the mailbox to a started host, and the loopback server the orchestrator will call instead of it.

        The loopback server forwards through port connections when the backend has them, and through the
        mailbox otherwise. Either way the backend's client is used only on this event loop, which owns it: the
        forwarder runs on it, and the mailbox's server runs on its own thread but hands each request to it.
        """
        mailbox = SandboxMailbox(
            backend,
            ref,
            guest_path=self._guest_path,
            state_dir=self._state_dir,
            port=port,
            python=self._python,
            wait_s=self._mailbox_wait_s,
        )
        if (connector := _port_connector(backend)) is not None:
            forwarder = PortForwarder(connector, ref, port)
            await forwarder.start()
            return _Host(ref=ref, mailbox=mailbox, forwarder=forwarder)
        return _Host(ref=ref, mailbox=mailbox, shim=LoopbackShim(mailbox, asyncio.get_running_loop()))

    # --- Readiness ---------------------------------------------------------------------------------------------

    async def wait_ready(self, handle: GymHostHandle[SandboxBackendGymHostProvider], timeout_s: float) -> None:
        """Wait until the host reports ready on ``/health``.

        The host installs Gym's servers before it opens its port, which can take minutes. Until then each check
        finds nothing listening, and it's tried again. The wait ends early, with the host's output, if the
        host's process exits or the host reports that its setup failed.

        Raises:
            GymHostBootstrapFailed: The host exited or reported a failed setup.
            TimeoutError: The host wasn't ready within ``timeout_s``. The message ends with the host's output.
            UnsupportedOperation: The backend advertises port connections, but this sandbox can't take them,
                such as one whose profile doesn't allow ports.
        """
        host = self._require(handle)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        # Kept for the timeout message, so it says what the last check saw.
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
        raise TimeoutError(_with_tail(message, await self._log_tail_briefly(host)))

    async def _log_tail_briefly(self, host: _Host) -> list[str]:
        """The end of the host's output, or none if it can't be read within ``_LOG_TAIL_WAIT_S``.

        Reading it waits for the mailbox round in flight, then runs a command of its own, so it could otherwise
        hold up the timeout it explains by over a minute.
        """
        try:
            return await asyncio.wait_for(host.mailbox.host_log_tail(), timeout=_LOG_TAIL_WAIT_S)
        except TimeoutError:
            return []

    async def _not_ready_reason(self, host: _Host, timeout_s: float) -> str | None:
        """Ask the host for ``/health`` once. Returns None if it's ready, or a short reason if it isn't yet.

        Raises:
            GymHostBootstrapFailed: The host will never be ready: it exited, or it reported a failed setup.
            TimeoutError: ``timeout_s`` passed without an answer.
            UnsupportedOperation: The backend can't open port connections to this sandbox after all.
        """
        if host.forwarder is not None:
            return await self._not_ready_through_port(host, host.forwarder, timeout_s)
        try:
            response = await asyncio.wait_for(host.mailbox.request("GET", "/health"), timeout=timeout_s)
        except HostExited as exc:
            message = f"the Gym host in sandbox {host.ref.name} exited"
            raise GymHostBootstrapFailed(_with_tail(message, exc.log_tail)) from None
        except (HostUnreachable, MailboxError) as exc:
            # The host sets up Gym before it opens its port, so this is the usual answer for the first minutes.
            # A mailbox failure is retried too: the readiness timeout bounds how long that can go on.
            return str(exc)
        return _health_reason(host.ref, response)

    async def _not_ready_through_port(self, host: _Host, forwarder: PortForwarder, timeout_s: float) -> str | None:
        """``_not_ready_reason`` for a host reached through port connections.

        The request goes through the forwarder, exactly as the orchestrator's will. When it gets no answer,
        usually because nothing listens on the port yet, the mailbox asks whether the host is still running,
        since a host that died never opens its port either.
        """
        url = f"{forwarder.url}/health"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        try:
            # A blocking client on a thread, as the orchestrator's is; the forwarder serves it on this loop.
            # Its socket timeout limits each wait, not the whole response, so a sandbox sending a byte at a time
            # would hold the wait past its deadline. The deadline ends the wait here instead. The thread keeps
            # reading until the forwarder is closed, which readiness's caller does when it gives up on the host.
            # Running out lands in the handler below, where the status read has no time left and ends the wait.
            response = await asyncio.wait_for(
                asyncio.to_thread(_get, url, min(timeout_s, _HEALTH_REQUEST_S)), timeout=timeout_s
            )
        except (OSError, http.client.HTTPException) as exc:
            # The forwarder only drops the connection, so the reason it couldn't open one is kept there.
            # Readiness is the only caller while the host boots, so the most recent failure is this one's.
            cause = forwarder.last_error
            if isinstance(cause, UnsupportedOperation):
                # Retrying won't help: this sandbox can't take port connections at all.
                raise cause from None

            # One status command, to tell a host that's still setting up from one that died. Bounded by the time
            # left, as the mailbox route bounds its request: a slow command would otherwise run past the deadline.
            # Running out raises TimeoutError, which ends the wait with the usual message.
            try:
                exited = await asyncio.wait_for(host.mailbox.host_exit(), timeout=max(0.0, deadline - loop.time()))
            except MailboxError as status_error:
                return f"{cause or exc}; {status_error}"

            if exited is not None:
                message = f"the Gym host in sandbox {host.ref.name} exited"
                raise GymHostBootstrapFailed(_with_tail(message, exited.log_tail)) from None
            return str(cause or exc)

        return _health_reason(host.ref, response)

    # --- Teardown ----------------------------------------------------------------------------------------------

    async def destroy_host(self, handle: GymHostHandle[SandboxBackendGymHostProvider]) -> None:
        """Shut the host down and delete its sandbox. Safe to call for a host that's already gone.

        The order matters: first stop accepting requests (mailbox, then loopback server), so nothing new
        reaches a host that's going away; then stop the host and delete its sandbox. A failed delete is
        logged, not raised: the reaper deletes the sandbox later by its job label.
        """
        host = self._hosts.pop(handle.host_id, None)
        if host is None:
            LOGGER.warning("destroy_host called for unknown Gym host %s", handle.host_id)
            return

        try:
            try:
                # Fails any request still waiting.
                await host.mailbox.aclose()
            finally:
                # Then stops the loopback server, even if the mailbox's shutdown failed: nothing else would close
                # its socket once the host is untracked.
                if host.forwarder is not None:
                    await host.forwarder.aclose()
                if host.shim is not None:
                    await asyncio.to_thread(host.shim.close)
        finally:
            # Even if closing those failed: this host is no longer tracked, so nothing else would delete it soon.
            backend = await self._sandbox_backend()
            await self._stop_host(backend, host.ref)
            try:
                await backend.delete(host.ref)
            except Exception:
                LOGGER.exception("failed to delete the Gym host's sandbox %s", host.ref.name)

            # The last host is gone, so release the backend's client; a later create makes a new one.
            if not self._hosts:
                await self._close_backend()

    async def _stop_host(self, backend: SandboxBackend, ref: SandboxRef) -> None:
        """Stop the host and everything it started, with the helper's ``stop``.

        Best effort: deleting the sandbox ends the host too on most backends, so a failure here is ignored.
        """
        command = shlex.join([self._python, "-I", self._guest_path, "stop", self._state_dir])
        with contextlib.suppress(Exception):
            await backend.exec(ref, ExecRequest(command=command, timeout_s=_STOP_TIMEOUT_S))

    async def destroy_job_sandboxes(self, job_id: str) -> tuple[str, ...]:
        """Delete every sandbox labelled with ``job_id``, and return the names of those deleted.

        The reaper calls this on a fresh provider, which knows nothing but the job id, to clean up after a job
        that crashed or was cancelled. It works on sandboxes another process created, because it finds them
        by label. A sandbox that can't be deleted is logged and left out of the result.

        Raises:
            ValueError: ``job_id`` is empty, which would otherwise match every sandbox.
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
        """The backend, created by name on first use.

        Created here rather than in ``__init__`` because a backend's client belongs to the event loop it was
        created on, and only the orchestrator's calls run on the right loop.
        """
        if self._backend is None:
            self._backend = await create_backend(self._backend_name, self._backend_options)
        return self._backend

    async def _close_backend(self) -> None:
        """Close the backend's client. A later call creates a new one."""
        backend, self._backend = self._backend, None
        if backend is not None:
            await backend.aclose()

    def _longest_command_s(self, *, through_ports: bool) -> float:
        """The longest timeout any command this provider runs asks for: the launch, a mailbox round, or the stop.

        A backend refuses a command whose timeout is past its ceiling, even one that would finish quickly, so
        the preflight checks this before anything is created. With port connections, the mailbox runs only
        status rounds, which don't wait in the sandbox, so its configured wait doesn't count.
        """
        round_wait_s = 0.0 if through_ports else self._mailbox_wait_s
        return max(_START_TIMEOUT_S, round_wait_s + _ROUND_OVERHEAD_S, _STOP_TIMEOUT_S)

    @property
    def _transit_s(self) -> float:
        """The most the mailbox adds to a request and its response, which callers add to their timeouts.

        The host streams heartbeats while a batch runs, which keep a caller's socket timeout from firing, but none
        get through the mailbox. And a request can wait up to one round to reach the host, and its response up
        to one more to come back. Without this, a batch the host gives up on at its deadline would reach the
        caller as a socket timeout rather than the host's ``deadline_exceeded``.
        """
        return 2 * (self._mailbox_wait_s + _ROUND_OVERHEAD_S)

    def _require(self, handle: GymHostHandle[SandboxBackendGymHostProvider]) -> _Host:
        """The running host behind ``handle``.

        Raises:
            KeyError: This provider didn't create the host, or it was already destroyed.
        """
        host = self._hosts.get(handle.host_id)
        if host is None:
            raise KeyError(f"no Gym host {handle.host_id} on this provider")
        return host


def _host_env(spec: GymHostSpec, state_dir: str) -> dict[str, str]:
    """The Gym host's environment: the job's own, with these changes.

    - The episode broker's address and token are replaced, because the host can't reach the job's broker.
    - ``HOME`` points at a writable directory: an image's own home may be read-only, and Gym's CLI agents,
      such as Codex, keep per-run state there.
    - ``TMPDIR`` points at a writable directory too: the host builds packages there when the image's cache is
      read-only, and ``/tmp`` may be small.

    The host keeps the job's deadline for a batch, as on other providers. The time the mailbox adds goes on the
    caller's side instead, through the handle's ``transit_s``.
    """
    return {
        **spec.bootstrap_env,
        **_NO_EPISODES_ENV,
        "HOME": f"{state_dir}/home",
        "TMPDIR": f"{state_dir}/tmp",
    }


def _masked_values(env: Mapping[str, str]) -> list[str]:
    """The values the helper masks out of the host's output before it leaves the sandbox.

    The host's raw output may print a secret, such as in a traceback or a config dump, and its tail goes into
    command output and error messages. The runtime masks only its own copy of the output, so the helper masks
    this one with the same rule. That includes the job's own variables, which travel encoded in one variable,
    and that variable's encoded value too when it carries any secret.
    """
    job_env = decode_job_env(env[JOB_ENV_ENV_KEY]) if JOB_ENV_ENV_KEY in env else {}
    masked = [*secret_values(env), *secret_values(job_env)]
    if secret_values(job_env):
        masked.append(env[JOB_ENV_ENV_KEY])
    return masked


#: Why a port-connection host refuses the sync protocol. A port connection drops whenever the backend's own
#: connection does, and a sync batch holds one request open for its whole run, so one drop would lose it.
_SYNC_OVER_PORTS = (
    "this backend reaches the host through port connections, which need sandbox.rollout_protocol set to async "
    "(a dropped connection then costs a retry instead of the whole batch)"
)


def _port_connector(backend: SandboxBackend) -> PortConnector | None:
    """The backend as a ``PortConnector`` if the host should be reached through port connections, else None.

    Both the capability flag and the method are required: the flag is the backend's promise, and the method
    is what the forwarder calls. The preflight and the connect step ask the same question, so they agree.
    """
    if backend.capabilities.port_connections and isinstance(backend, PortConnector):
        return backend
    return None


def _get(url: str, timeout_s: float) -> MailboxResponse:
    """GET ``url`` on the job's loopback, returning any HTTP status as a response rather than raising it.

    Proxies from the environment are ignored: the URL is this process's own forwarder. A redirect is refused,
    as ``open_host`` refuses it, and comes back as its 3xx response: the host runs untrusted code, and following
    it would send this trusted process's request wherever the sandbox chose, and take that answer as ready.

    Raises:
        OSError: No answer, such as a connection the forwarder dropped because nothing listens yet.
        http.client.HTTPException: The connection closed before a whole response arrived, or the body is larger
            than ``_MAX_HEALTH_BODY_BYTES``.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects)
    try:
        with opener.open(url, timeout=timeout_s) as response:
            return MailboxResponse(
                status=response.status, headers=list(response.headers.items()), body=_read_health_body(response)
            )
    except urllib.error.HTTPError as exc:
        with exc:
            return MailboxResponse(status=exc.code, headers=list(exc.headers.items()), body=_read_health_body(exc))


def _read_health_body(response: IO[bytes]) -> bytes:
    """The response's body, refusing one larger than ``_MAX_HEALTH_BODY_BYTES`` or shorter than its Content-Length.

    One byte past the limit is read, so a body of exactly the limit is told apart from a larger one. A sized read
    returns a short body without raising when the connection closes early, so what is left is checked here.
    """
    body = response.read(_MAX_HEALTH_BODY_BYTES + 1)
    if len(body) > _MAX_HEALTH_BODY_BYTES:
        raise http.client.HTTPException(f"the /health response is larger than {_MAX_HEALTH_BODY_BYTES} bytes")
    # What's left of Content-Length; None without one, as for a chunked body.
    missing = getattr(response, "length", None)
    if missing:
        raise http.client.IncompleteRead(body, missing)
    return body


def _health_reason(ref: SandboxRef, response: MailboxResponse) -> str | None:
    """What a ``/health`` response says: None if the host is ready, or a short reason if it isn't yet.

    Raises:
        GymHostBootstrapFailed: The host reported that its setup failed.
    """
    status, body = _health(response)
    if status == "ready":
        return None
    if status == "failed":
        error = render_host_error(body.get("error"))
        raise GymHostBootstrapFailed(f"the Gym host in sandbox {ref.name} failed to start: {error}")
    return f"HTTP {response.status} {body!r}"


def _health(response: MailboxResponse) -> tuple[str | None, dict[str, Any]]:
    """What a ``/health`` response says: its status (``ready``, ``failed``, or None), and its JSON body.

    A body that isn't a JSON object gives ``(None, {})``, which the caller treats as not ready yet.
    """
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
    """The host's size in the backend interface's units, from Kubernetes-style quantities.

    For example ``{"cpu": "1500m", "memory": "8Gi", "ephemeral-storage": "20Gi"}`` becomes 1.5 CPUs, 8192 MiB
    of memory and 20480 MiB of disk. Anything left out uses the backend's default.
    """
    if not resources:
        return Resources()

    memory = resources.get("memory")
    # The other host providers accept memory_mib as well, so this one does too; memory wins when both are set.
    memory_mib = quantity_bytes(str(memory)) // 2**20 if memory else _optional_int(resources.get("memory_mib"))
    disk = resources.get("ephemeral-storage")
    return Resources(
        cpu=_cpu_cores(resources.get("cpu")),
        memory_mib=memory_mib,
        disk_mib=quantity_bytes(str(disk)) // 2**20 if disk else None,
    )


def _cpu_cores(cpu: str | None) -> float | None:
    """CPU cores from a quantity such as ``2`` or ``1500m`` (thousandths of a core). None when not set."""
    if not cpu:
        return None
    text = str(cpu)
    return float(text[:-1]) / 1000 if text.endswith("m") else float(text)


def _optional_int(value: str | None) -> int | None:
    """``value`` as an int, or None when it's missing or empty."""
    return int(value) if value not in (None, "") else None


def _with_tail(message: str, tail: list[str]) -> str:
    """``message`` followed by the last lines of the host's output, when there are any.

    Used for every startup failure, because the host's own output is usually where the real cause is.
    """
    if not tail:
        return message
    lines = "\n".join(tail)
    return f"{message}\n--- gym host output ({len(tail)} lines) ---\n{lines}"
