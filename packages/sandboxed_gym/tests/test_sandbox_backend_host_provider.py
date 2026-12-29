# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The sandbox-backend Gym host provider, end to end on the local test backend.

The mailbox and the port forwarder have their own tests (``test_gym_host_mailbox.py``,
``test_port_forwarder.py``). These cover what the provider adds: creating the sandbox, copying the job's files
in, launching the host, choosing how requests reach it, readiness, and cleanup. Tests marked with
``BOTH_ROUTES`` run once through the mailbox and once through port connections.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import json
import os
import signal
import socket
import sys
import threading
import time
from collections.abc import AsyncGenerator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from nhx_sandbox.backends.local import LocalProcessBackend
from nhx_sandbox.core.backend import (
    ExecRequest,
    ExecResult,
    PortConnection,
    SandboxRef,
    SandboxSpec,
    WorkloadNeeds,
)
from nhx_sandbox.core.errors import UnsupportedOperation
from nhx_sandbox.egress import EgressPolicy
from sandboxed_gym.config import JOB_ID_METADATA_KEY
from sandboxed_gym.host import sandbox_backend
from sandboxed_gym.host.models import (
    GymHostBootstrapFailed,
    GymHostEgressRule,
    GymHostHandle,
    GymHostSpec,
    GymHostVolumeMount,
    open_host,
)
from sandboxed_gym.host.provider import get_host_provider
from sandboxed_gym.host.sandbox_backend import NO_EPISODES_BROKER_URL, SandboxBackendGymHostProvider
from sandboxed_gym.runtime.gym_host_runtime import JOB_ENV_ENV_KEY, ROLLOUT_DEADLINE_ENV_KEY, encode_job_env

FAKE_HOST = Path(__file__).parent / "fixtures" / "fake_gym_host.py"
SECRET = "not-a-real-key-7f3a"


class RecordingBackend(LocalProcessBackend):
    """The local backend, recording every command, so tests can check what a backend gets to see.

    ``ports`` decides whether it offers port connections, and with them whether the provider uses them.
    """

    def __init__(self, base_dir: Path, *, ports: bool = False) -> None:
        super().__init__(base_dir=base_dir)
        self.capabilities = LocalProcessBackend.capabilities.model_copy(update={"port_connections": ports})
        self.port_connections = 0
        self.requests: list[ExecRequest] = []
        self.closed = 0
        self.needs: list[WorkloadNeeds] = []

    async def check(self, spec: SandboxSpec, needs: WorkloadNeeds = WorkloadNeeds()) -> list[str]:
        """Record what the provider said it needs, then check."""
        self.needs.append(needs)
        return await super().check(spec, needs)

    async def exec(self, ref: SandboxRef, request: ExecRequest) -> ExecResult:
        """Record the command, then run it."""
        self.requests.append(request)
        return await super().exec(ref, request)

    async def connect_port(self, ref: SandboxRef, port: int) -> PortConnection:
        """Count the connection, then connect."""
        self.port_connections += 1
        return await super().connect_port(ref, port)

    async def aclose(self) -> None:
        """Count the close, then close."""
        self.closed += 1
        await super().aclose()


#: Runs a test once on a backend without port connections (the mailbox) and once on one with them.
BOTH_ROUTES = pytest.mark.parametrize("backend", [False, True], ids=["mailbox", "ports"], indirect=True)


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> RecordingBackend:
    """One recording backend, which the provider gets whatever backend name it asks for.

    Without port connections unless the test is parametrized with ``BOTH_ROUTES`` or its own ``backend`` values.
    """
    (tmp_path / "sandboxes").mkdir()
    shared = RecordingBackend(tmp_path / "sandboxes", ports=getattr(request, "param", False))

    async def create_backend(name: str, options: Any) -> RecordingBackend:
        assert name == "local-test"
        return shared

    monkeypatch.setattr(sandbox_backend, "create_backend", create_backend)
    return shared


@pytest.fixture
def state_dir(tmp_path: Path) -> Iterator[Path]:
    """The provider's state directory. The host is killed afterwards, because the local backend never stops one."""
    state = tmp_path / "in-sandbox" / "state"
    yield state
    with contextlib.suppress(OSError, ValueError):
        os.killpg(int((state / "host.pid").read_text()), signal.SIGKILL)


def _free_port() -> int:
    """A port nothing is listening on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _spec(tmp_path: Path, **overrides: Any) -> GymHostSpec:
    """A host spec for the fake host, with a staged environment on the job's storage."""
    environment = tmp_path / "storage" / "claim" / "jobs" / "env"
    environment.mkdir(parents=True, exist_ok=True)
    (environment / "nemo-environment.yaml").write_text("format: native-v1\n")

    sandbox = tmp_path / "in-sandbox"
    values: dict[str, Any] = {
        "job_id": "job-1",
        "runtime_image": "registry.example.com/gym-host@sha256:" + "0" * 64,
        "environment_mount": GymHostVolumeMount(
            pvc_claim="claim", sub_path="jobs/env", mount_path=str(sandbox / "environment"), read_only=True
        ),
        "workspace_mount": GymHostVolumeMount(
            pvc_claim="claim", sub_path="jobs/work", mount_path=str(sandbox / "work"), read_only=False
        ),
        "bootstrap_env": {
            "NHX_JOB_ID": "job-1",
            "NHX_ENVIRONMENT_PATH": str(sandbox / "environment"),
            "NHX_BROKER_URL": "http://job-broker:8091",
            "NHX_BROKER_TOKEN": "job-broker-token",
            "FAKE_SECRET": SECRET,
        },
        "egress_allow": (GymHostEgressRule(host="inference.example.com", port=443),),
        "runtime_http_port": _free_port(),
        "entrypoint": (sys.executable, "-I", str(FAKE_HOST)),
        # Port connections require async; the mailbox ignores the protocol, so one default serves both routes.
        "rollout_protocol": "async",
    }
    values.update(overrides)
    return GymHostSpec(**values)


def _provider(tmp_path: Path) -> SandboxBackendGymHostProvider:
    """A provider on the local test backend, keeping its files under ``tmp_path``."""
    return SandboxBackendGymHostProvider(
        backend="local-test",
        root_dir=str(tmp_path / "storage"),
        state_dir=str(tmp_path / "in-sandbox" / "state"),
        python=sys.executable,
        mailbox_wait_s=2.0,
    )


@contextlib.asynccontextmanager
async def _running_host(provider: SandboxBackendGymHostProvider, spec: GymHostSpec) -> AsyncGenerator[GymHostHandle]:
    """Create a host, and destroy it afterwards."""
    handle = await provider.create_host(spec)
    try:
        yield handle
    finally:
        await provider.destroy_host(handle)


def _post(handle: GymHostHandle, examples: list[dict[str, Any]]) -> dict[str, Any]:
    """Send a rollout, as the orchestrator does."""
    body = json.dumps({"examples": examples}).encode()
    with open_host(handle, handle.rollout_url, method="POST", data=body, timeout=60) as response:
        return json.loads(response.read())


@BOTH_ROUTES
async def test_runs_a_rollout_and_cleans_up(tmp_path: Path, backend: RecordingBackend, state_dir: Path) -> None:
    provider = _provider(tmp_path)
    async with _running_host(provider, _spec(tmp_path)) as handle:
        assert handle.health_url.startswith("http://127.0.0.1:")
        await provider.wait_ready(handle, timeout_s=60)

        reply = await asyncio.to_thread(_post, handle, [{"task": 1}])
        host_pid = int((state_dir / "host.pid").read_text())

    assert reply["results"] == [{"echo": {"task": 1}}]
    # The job's environment, copied in from its storage, and the job's secrets.
    assert reply["environment"] == ["nemo-environment.yaml"]
    assert reply["secret_sha256"] == hashlib.sha256(SECRET.encode()).hexdigest()
    assert reply["home"] == f"{state_dir}/home"
    # The job's broker is out of reach, so the host gets an address that fails at once and says why.
    assert reply["broker"] == [NO_EPISODES_BROKER_URL, NO_EPISODES_BROKER_URL, "unavailable", "unavailable"]
    # A backend may log commands; the job's secrets never go in one.
    for request in backend.requests:
        assert SECRET not in request.command
        assert SECRET not in json.dumps(request.env)

    # The sandbox is deleted and the host stopped.
    assert await backend.list_sandboxes({JOB_ID_METADATA_KEY: "job-1"}) == []
    await asyncio.sleep(0.5)
    with pytest.raises(ProcessLookupError):
        os.kill(host_pid, 0)


@BOTH_ROUTES
async def test_a_host_that_exits_fails_readiness_with_its_output(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    provider = _provider(tmp_path)
    spec = _spec(tmp_path)
    spec = spec.model_copy(update={"bootstrap_env": {**spec.bootstrap_env, "FAKE_HOST_MODE": "crash"}})
    async with _running_host(provider, spec) as handle:
        with pytest.raises(GymHostBootstrapFailed, match="bootstrap exploded"):
            await provider.wait_ready(handle, timeout_s=60)


#: Not a real certificate: the provider only copies the CA into the bundles, so its bytes are all a test can check.
FAKE_CA = "-----BEGIN CERTIFICATE-----\nMIIBplatformCAforTests\n-----END CERTIFICATE-----\n"


@BOTH_ROUTES
async def test_trusts_the_platforms_ca_when_the_job_does(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    """The host's TLS variables name bundles that hold the job's CA, so an agent can call the platform over HTTPS."""
    ca_file = tmp_path / "job" / "platform-ca.pem"
    ca_file.parent.mkdir()
    ca_file.write_text(FAKE_CA)
    provider = SandboxBackendGymHostProvider(
        backend="local-test",
        root_dir=str(tmp_path / "storage"),
        state_dir=str(state_dir),
        python=sys.executable,
        mailbox_wait_s=2.0,
        trusted_ca_file=str(ca_file),
    )
    async with _running_host(provider, _spec(tmp_path)) as handle:
        await provider.wait_ready(handle, timeout_s=60)
        reply = await asyncio.to_thread(_post, handle, [{"task": 1}])

    tls = state_dir / "tls"
    assert reply["ca_bundles"] == {
        "SSL_CERT_FILE": f"{tls}/ca-bundle.pem",
        "REQUESTS_CA_BUNDLE": f"{tls}/requests-ca-bundle.pem",
        "CURL_CA_BUNDLE": f"{tls}/curl-ca-bundle.pem",
        "NODE_EXTRA_CA_CERTS": f"{tls}/node-extra-ca-certs.pem",
    }
    for bundle in reply["ca_bundles"].values():
        assert Path(bundle).read_text().endswith(FAKE_CA)


async def test_only_the_cas_certificates_reach_the_sandbox(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    """A private key kept in the same file stays out: the sandbox runs code the platform doesn't control."""
    key = "-----BEGIN PRIVATE KEY-----\nMIIEnotARealKey\n-----END PRIVATE KEY-----\n"
    ca_file = tmp_path / "platform-ca.pem"
    ca_file.write_text(key + FAKE_CA)
    provider = SandboxBackendGymHostProvider(
        backend="local-test",
        root_dir=str(tmp_path / "storage"),
        state_dir=str(state_dir),
        python=sys.executable,
        mailbox_wait_s=2.0,
        trusted_ca_file=str(ca_file),
    )
    async with _running_host(provider, _spec(tmp_path)) as handle:
        await provider.wait_ready(handle, timeout_s=60)

    assert (state_dir / "tls" / "gateway-ca.pem").read_text() == FAKE_CA
    for bundle in (state_dir / "tls").iterdir():
        assert "PRIVATE KEY" not in bundle.read_text()


async def test_a_trusted_ca_without_certificates_fails_the_host_and_leaves_no_sandbox(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    ca_file = tmp_path / "platform-ca.pem"
    ca_file.write_text("not a certificate\n")
    provider = SandboxBackendGymHostProvider(
        backend="local-test",
        root_dir=str(tmp_path / "storage"),
        state_dir=str(state_dir),
        python=sys.executable,
        mailbox_wait_s=2.0,
        trusted_ca_file=str(ca_file),
    )

    with pytest.raises(GymHostBootstrapFailed, match="no PEM certificate"):
        await provider.create_host(_spec(tmp_path))
    assert await backend.list_sandboxes({JOB_ID_METADATA_KEY: "job-1"}) == []


@BOTH_ROUTES
async def test_without_a_trusted_ca_the_host_keeps_its_images_roots(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    provider = _provider(tmp_path)
    async with _running_host(provider, _spec(tmp_path)) as handle:
        await provider.wait_ready(handle, timeout_s=60)

    assert not (state_dir / "tls").exists()
    assert not any("with_gateway_ca" in request.command for request in backend.requests)


async def test_an_unreadable_trusted_ca_fails_the_host_and_leaves_no_sandbox(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    provider = SandboxBackendGymHostProvider(
        backend="local-test",
        root_dir=str(tmp_path / "storage"),
        state_dir=str(state_dir),
        python=sys.executable,
        mailbox_wait_s=2.0,
        trusted_ca_file=str(tmp_path / "missing-ca.pem"),
    )

    with pytest.raises(GymHostBootstrapFailed, match="couldn't be read"):
        await provider.create_host(_spec(tmp_path))
    assert await backend.list_sandboxes({JOB_ID_METADATA_KEY: "job-1"}) == []


@BOTH_ROUTES
async def test_a_job_that_staged_nothing_starts_without_job_storage(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    """With no root_dir there is nothing to copy in, and the host runs the environment its image bundles."""
    provider = SandboxBackendGymHostProvider(
        backend="local-test", state_dir=str(state_dir), python=sys.executable, mailbox_wait_s=2.0
    )
    async with _running_host(provider, _spec(tmp_path)) as handle:
        await provider.wait_ready(handle, timeout_s=60)

    assert not (tmp_path / "in-sandbox" / "environment" / "nemo-environment.yaml").exists()


async def test_a_dataset_without_job_storage_is_refused_and_leaves_no_sandbox(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    """Unlike the environment, a dataset has no image fallback: the host would be told of one that never arrived."""
    provider = SandboxBackendGymHostProvider(
        backend="local-test", state_dir=str(state_dir), python=sys.executable, mailbox_wait_s=2.0
    )
    dataset = GymHostVolumeMount(
        pvc_claim="claim", sub_path="jobs/data", mount_path=str(tmp_path / "in-sandbox" / "dataset"), read_only=True
    )

    with pytest.raises(ValueError, match="needs root_dir"):
        await provider.create_host(_spec(tmp_path, dataset_mount=dataset))
    assert await backend.list_sandboxes({JOB_ID_METADATA_KEY: "job-1"}) == []


async def test_sweeps_a_jobs_sandboxes_from_another_provider(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    owner = _provider(tmp_path)
    handle = await owner.create_host(_spec(tmp_path))
    try:
        # The reaper runs on a fresh provider, which only knows the job id.
        removed = await _provider(tmp_path).destroy_job_sandboxes("job-1")

        assert len(removed) == 1
        assert await backend.list_sandboxes({JOB_ID_METADATA_KEY: "job-1"}) == []
        assert await _provider(tmp_path).destroy_job_sandboxes("some-other-job") == ()
    finally:
        await owner.destroy_host(handle)


async def test_a_host_that_cant_be_connected_to_leaves_no_sandbox(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The orchestrator gets no handle to destroy, so the provider must delete the sandbox itself."""
    provider = _provider(tmp_path)

    def no_loopback_port(*args: Any) -> None:
        raise OSError("no free port")

    monkeypatch.setattr(provider, "_connect", no_loopback_port)

    with pytest.raises(OSError, match="no free port"):
        await provider.create_host(_spec(tmp_path))
    assert await backend.list_sandboxes({JOB_ID_METADATA_KEY: "job-1"}) == []
    # No other host uses the backend's client, and the orchestrator has no handle to close it through.
    assert backend.closed == 1


@BOTH_ROUTES
async def test_destroying_a_host_deletes_its_sandbox_even_if_closing_the_mailbox_fails(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _provider(tmp_path)
    handle = await provider.create_host(_spec(tmp_path))

    async def broken_close() -> None:
        raise RuntimeError("the pump had already failed")

    host = provider._require(handle)
    monkeypatch.setattr(host.mailbox, "aclose", broken_close)

    with pytest.raises(RuntimeError, match="already failed"):
        await provider.destroy_host(handle)
    assert await backend.list_sandboxes({JOB_ID_METADATA_KEY: "job-1"}) == []
    # The loopback server is closed too: nothing could close it once the host is untracked.
    if host.shim is not None:
        assert not host.shim._thread.is_alive()
    else:
        assert host.forwarder is not None and host.forwarder._server is not None
        assert not host.forwarder._server.is_serving()


async def test_a_readiness_timeout_doesnt_wait_long_for_the_hosts_output(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _provider(tmp_path)
    handle = await provider.create_host(_spec(tmp_path))
    try:

        async def stuck_tail() -> list[str]:
            await asyncio.sleep(60)
            return ["never"]

        monkeypatch.setattr(provider._require(handle).mailbox, "host_log_tail", stuck_tail)
        monkeypatch.setattr(sandbox_backend, "_LOG_TAIL_WAIT_S", 0.1)

        assert await asyncio.wait_for(provider._log_tail_briefly(provider._require(handle)), timeout=5) == []
    finally:
        await provider.destroy_host(handle)


def test_a_custom_label_cant_hide_the_sandbox_from_the_reaper(tmp_path: Path) -> None:
    sandbox_spec = _provider(tmp_path)._sandbox_spec(_spec(tmp_path, labels={JOB_ID_METADATA_KEY: "another-job"}))

    assert sandbox_spec.labels[JOB_ID_METADATA_KEY] == "job-1"


def test_the_host_keeps_its_deadline_and_callers_wait_out_the_mailbox_transit(tmp_path: Path) -> None:
    """No heartbeats get through the mailbox, so callers allow for the trip instead of the host cutting it short."""
    spec = _spec(tmp_path)
    spec = spec.model_copy(update={"bootstrap_env": {**spec.bootstrap_env, ROLLOUT_DEADLINE_ENV_KEY: "60"}})

    env = sandbox_backend._host_env(spec, "/state")

    assert env[ROLLOUT_DEADLINE_ENV_KEY] == "60"
    # A round each way, at the provider's 2 s wait plus a round's overhead.
    assert _provider(tmp_path)._transit_s == 2 * (2.0 + 60.0)


@pytest.mark.parametrize(("transit_s", "answered"), [(0.0, False), (5.0, True)])
def test_open_host_adds_the_hosts_transit_to_the_timeout(transit_s: float, answered: bool) -> None:
    class SlowHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's naming.
            time.sleep(0.5)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's signature.
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/health"
    handle: GymHostHandle = GymHostHandle(host_id="h", health_url=url, rollout_url=url, transit_s=transit_s)
    try:
        if answered:
            with open_host(handle, url, timeout=0.1) as response:
                assert response.read() == b"ok"
        else:
            with pytest.raises(TimeoutError):
                open_host(handle, url, timeout=0.1)
    finally:
        server.shutdown()
        server.server_close()


def test_sends_the_hosts_egress_allowlist_as_its_policy(tmp_path: Path) -> None:
    """The OpenSandbox provider's policy: deny by default, the allowed hosts, and explicit private-range denies."""
    sandbox_spec = _provider(tmp_path)._sandbox_spec(_spec(tmp_path, resolver_addresses=()))

    policy = sandbox_spec.egress
    assert isinstance(policy, EgressPolicy) and policy.default_action == "deny"
    assert [rule.target for rule in policy.rules if rule.action == "allow"] == ["inference.example.com"]
    # So an allowed name can't resolve to an internal address, such as the cloud metadata service.
    denied = {rule.target for rule in policy.rules if rule.action == "deny"}
    assert {"10.0.0.0/8", "169.254.0.0/16", "192.168.0.0/16"} <= denied
    assert sandbox_spec.labels == {JOB_ID_METADATA_KEY: "job-1"}


def test_refuses_open_internet_without_the_platforms_rules(tmp_path: Path) -> None:
    with pytest.raises(UnsupportedOperation, match="platform_egress"):
        _provider(tmp_path)._sandbox_spec(_spec(tmp_path, allow_internet=True))


def test_sizes_the_sandbox_from_the_hosts_resources(tmp_path: Path) -> None:
    resources = {"cpu": "1500m", "memory": "8Gi", "ephemeral-storage": "20Gi"}

    sandbox_spec = _provider(tmp_path)._sandbox_spec(_spec(tmp_path, resources=resources))

    assert sandbox_spec.resources.cpu == 1.5
    assert sandbox_spec.resources.memory_mib == 8192
    assert sandbox_spec.resources.disk_mib == 20480


def test_is_registered_by_name() -> None:
    provider = get_host_provider("sandbox-backend", {"backend": "some-backend", "platform_egress": True})

    assert isinstance(provider, SandboxBackendGymHostProvider)


@BOTH_ROUTES
async def test_a_host_that_exits_reports_its_output_with_the_jobs_secrets_masked(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    """The fake host prints its secret as it crashes; the tail leaves the sandbox, the secret mustn't."""
    provider = _provider(tmp_path)
    spec = _spec(tmp_path)
    crash = {"FAKE_HOST_MODE": "crash", "FAKE_CRASH_OUTPUT": f"fake host: bootstrap exploded with key {SECRET}"}
    spec = spec.model_copy(update={"bootstrap_env": {**spec.bootstrap_env, **crash}})

    async with _running_host(provider, spec) as handle:
        with pytest.raises(GymHostBootstrapFailed) as failed:
            await provider.wait_ready(handle, timeout_s=60)

    assert "bootstrap exploded with key ***" in str(failed.value)
    assert SECRET not in str(failed.value)


def test_masks_the_jobs_secrets_including_those_in_its_encoded_variables() -> None:
    job_env = {"USER_API_KEY": "user-key-0123456789", "USER_REGION": "us-west-2-region"}
    env = {
        "FAKE_SECRET": SECRET,
        "NHX_BROKER_TOKEN": "short",  # Too short to be a credential, as the runtime decides.
        "HOME": "/workspace/nhx-gym-host/home",
        JOB_ENV_ENV_KEY: encode_job_env(job_env),
    }

    masked = sandbox_backend._masked_values(env)

    assert set(masked) == {SECRET, "user-key-0123456789", env[JOB_ENV_ENV_KEY]}


async def test_the_preflight_asks_about_the_longest_command(tmp_path: Path, backend: RecordingBackend) -> None:
    """A backend refuses a command timeout past its ceiling, so it has to hear of the longest before create."""
    provider = _provider(tmp_path)

    async with _running_host(provider, _spec(tmp_path)):
        pass

    # The provider's preflight comes first; the local backend's create checks again with the spec alone.
    # The launch command's timeout, which is longer than a round's at the provider's 2 s wait.
    assert backend.needs[0].longest_command_s == sandbox_backend._START_TIMEOUT_S


@pytest.mark.parametrize("backend", [False, True], ids=["mailbox", "ports"], indirect=True)
async def test_the_preflight_counts_the_mailbox_wait_only_when_requests_use_the_mailbox(
    tmp_path: Path, backend: RecordingBackend
) -> None:
    """With port connections the mailbox only reads the host's status, so a long round wait mustn't refuse the host."""
    provider = SandboxBackendGymHostProvider(
        backend="local-test",
        root_dir=str(tmp_path / "storage"),
        state_dir=str(tmp_path / "in-sandbox" / "state"),
        python=sys.executable,
        mailbox_wait_s=600.0,
    )

    async with _running_host(provider, _spec(tmp_path)):
        pass

    through_ports = backend.capabilities.port_connections
    expected = sandbox_backend._START_TIMEOUT_S if through_ports else 600.0 + sandbox_backend._ROUND_OVERHEAD_S
    assert backend.needs[0].longest_command_s == expected


@pytest.mark.parametrize("backend", [True], indirect=True)
async def test_port_connections_refuse_the_sync_protocol_before_creating_a_sandbox(
    tmp_path: Path, backend: RecordingBackend
) -> None:
    """A dropped port connection would lose a whole sync batch, so the host is refused up front, with the fix."""
    with pytest.raises(UnsupportedOperation, match="rollout_protocol set to async"):
        await _provider(tmp_path).create_host(_spec(tmp_path, rollout_protocol="sync"))
    assert await backend.list_sandboxes({JOB_ID_METADATA_KEY: "job-1"}) == []


async def test_the_mailbox_accepts_the_sync_protocol(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    """Only port connections need async; mailbox hosts keep working on sync, as before."""
    async with _running_host(_provider(tmp_path), _spec(tmp_path, rollout_protocol="sync")) as handle:
        assert handle.host_id


@pytest.mark.parametrize("backend", [True], indirect=True)
async def test_port_connections_carry_requests_without_running_commands(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    """With port connections, a request is bytes on a connection: no mailbox rounds, and nothing added to timeouts."""
    provider = _provider(tmp_path)
    spec = _spec(tmp_path)
    # Several times the backend's read size, to check a large response arrives whole.
    spec = spec.model_copy(update={"bootstrap_env": {**spec.bootstrap_env, "FAKE_PADDING": str(3 * 2**20)}})
    async with _running_host(provider, spec) as handle:
        assert provider._require(handle).forwarder is not None
        assert handle.transit_s == 0.0
        await provider.wait_ready(handle, timeout_s=60)
        commands_before = len(backend.requests)

        replies = [await asyncio.to_thread(_post, handle, [{"task": n}]) for n in range(3)]

        assert len(backend.requests) == commands_before
    assert [reply["results"] for reply in replies] == [[{"echo": {"task": n}}] for n in range(3)]
    assert all(reply["padding"] == "x" * 3 * 2**20 for reply in replies)
    # Readiness checks and three rollouts, each on its own connection.
    assert backend.port_connections >= 4


async def test_without_port_connections_requests_go_through_the_mailbox(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    """The fallback: a backend without the capability gets the mailbox, its rounds and its transit time."""
    provider = _provider(tmp_path)
    async with _running_host(provider, _spec(tmp_path)) as handle:
        assert provider._require(handle).shim is not None
        assert handle.transit_s > 0
        await provider.wait_ready(handle, timeout_s=60)
        commands_before = len(backend.requests)

        await asyncio.to_thread(_post, handle, [{"task": 1}])

        assert any("exchange" in request.command for request in backend.requests[commands_before:])
    assert backend.port_connections == 0


@pytest.mark.parametrize("backend", [True], indirect=True)
async def test_a_sandbox_that_refuses_port_connections_fails_readiness_at_once(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backend can offer port connections and still refuse them for one sandbox, such as by its profile."""

    async def refuse(ref: SandboxRef, port: int) -> PortConnection:
        raise UnsupportedOperation("this sandbox's profile doesn't allow port connections")

    monkeypatch.setattr(backend, "connect_port", refuse)
    provider = _provider(tmp_path)
    async with _running_host(provider, _spec(tmp_path)) as handle:
        with pytest.raises(UnsupportedOperation, match="profile"):
            await asyncio.wait_for(provider.wait_ready(handle, timeout_s=60), timeout=20)


def test_the_port_readiness_check_does_not_follow_a_redirect() -> None:
    """A host that redirects /health elsewhere the job can reach gets its 302 back, not the other server's ready."""

    class _Ready(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's naming.
            body = b'{"status": "ready"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's signature.
            """Keep the test output quiet."""

    elsewhere = ThreadingHTTPServer(("127.0.0.1", 0), _Ready)

    class _Redirect(_Ready):
        def do_GET(self) -> None:  # noqa: N802 - http.server's naming.
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{elsewhere.server_address[1]}/health")
            self.send_header("Content-Length", "0")
            self.end_headers()

    host = ThreadingHTTPServer(("127.0.0.1", 0), _Redirect)
    for server in (elsewhere, host):
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        response = sandbox_backend._get(f"http://127.0.0.1:{host.server_address[1]}/health", 5)
    finally:
        for server in (elsewhere, host):
            server.shutdown()
            server.server_close()
    assert response.status == 302


async def test_the_port_readiness_status_read_stops_at_the_deadline(tmp_path: Path) -> None:
    """A status command slower than the time left ends the check at the deadline, as the mailbox route's does."""

    async def slow_status() -> None:
        await asyncio.sleep(60)

    # Nothing listens on the forwarder's address, so the check falls back to reading the host's status.
    forwarder = SimpleNamespace(url=f"http://127.0.0.1:{_free_port()}", last_error=None)
    host = SimpleNamespace(
        ref=SandboxRef(backend="local-test", id="s", name="s"), mailbox=SimpleNamespace(host_exit=slow_status)
    )
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await _provider(tmp_path)._not_ready_through_port(cast(Any, host), cast(Any, forwarder), timeout_s=0.5)
    assert time.monotonic() - started < 5


@contextlib.contextmanager
def _serving(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    """``handler`` on a loopback port, as the URL of its /health."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/health"
    finally:
        server.shutdown()
        server.server_close()


def _answering(status: int, body: bytes) -> type[BaseHTTPRequestHandler]:
    class _Answer(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's naming.
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's signature.
            """Keep the test output quiet."""

    return _Answer


@pytest.mark.parametrize("status", [200, 503])
def test_the_port_readiness_check_refuses_a_body_past_its_limit(status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """The body comes from the sandbox, so a status that carries one is no reason to read all of it."""
    monkeypatch.setattr(sandbox_backend, "_MAX_HEALTH_BODY_BYTES", 100)
    with _serving(_answering(status, b"x" * 101)) as url, pytest.raises(http.client.HTTPException, match="larger"):
        sandbox_backend._get(url, 5)


def test_the_port_readiness_check_closes_an_error_response_it_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """An oversized error body raises before the response is returned, so the connection is closed here.

    The rest of the body is never read, and the raised error keeps the refused response alive as its context, so
    only an explicit close ends the connection.
    """
    monkeypatch.setattr(sandbox_backend, "_MAX_HEALTH_BODY_BYTES", 100)
    closed = threading.Event()

    class _Oversized(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's naming.
            self.send_response(503)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"x" * 1000)
            self.wfile.flush()
            self.connection.settimeout(5)
            if self.rfile.read(1) == b"":
                closed.set()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's signature.
            """Keep the test output quiet."""

    with _serving(_Oversized) as url:
        with pytest.raises(http.client.HTTPException, match="larger") as refused:
            sandbox_backend._get(url, 5)
        assert closed.wait(3), refused.value


@pytest.mark.parametrize("status", [200, 503])
def test_the_port_readiness_check_refuses_a_body_shorter_than_its_content_length(status: int) -> None:
    """A sized read returns a short body without raising, so a cut-off ready answer must not count as ready."""

    class _CutOff(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's naming.
            self.send_response(status)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b'{"status":"ready"}')
            self.close_connection = True

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's signature.
            """Keep the test output quiet."""

    with _serving(_CutOff) as url, pytest.raises(http.client.IncompleteRead):
        sandbox_backend._get(url, 5)


@pytest.mark.parametrize("status", [200, 503])
def test_the_port_readiness_check_reads_a_body_of_exactly_its_limit(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox_backend, "_MAX_HEALTH_BODY_BYTES", 100)
    with _serving(_answering(status, b"x" * 100)) as url:
        response = sandbox_backend._get(url, 5)
    assert (response.status, len(response.body)) == (status, 100)


async def test_a_port_readiness_response_that_never_ends_stops_at_the_deadline(tmp_path: Path) -> None:
    """A socket timeout limits each wait, so a sandbox sending a byte at a time must be stopped by the deadline."""
    stop = threading.Event()

    class _Trickle(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's naming.
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            while not stop.is_set():
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.1)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's signature.
            """Keep the test output quiet."""

    async def host_exit() -> None:
        await asyncio.sleep(60)

    with _serving(_Trickle) as health_url:
        forwarder = SimpleNamespace(url=health_url.removesuffix("/health"), last_error=None)
        host = SimpleNamespace(
            ref=SandboxRef(backend="local-test", id="s", name="s"), mailbox=SimpleNamespace(host_exit=host_exit)
        )
        started = time.monotonic()
        try:
            with pytest.raises(TimeoutError):
                await _provider(tmp_path)._not_ready_through_port(cast(Any, host), cast(Any, forwarder), timeout_s=1)
            assert time.monotonic() - started < 5
        finally:
            # Ends the reading thread, which readiness leaves running until the forwarder is closed.
            stop.set()
