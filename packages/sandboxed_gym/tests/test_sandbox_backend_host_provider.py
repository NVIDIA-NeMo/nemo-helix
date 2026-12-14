# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The sandbox-backend Gym host provider, end to end on the local test backend.

The mailbox has its own tests (``test_gym_host_mailbox.py``). These cover what the provider adds: creating the
sandbox, copying the job's files in, launching the host, readiness, and cleanup.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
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
from typing import Any

import pytest
from nhx_sandbox.backends.local import LocalProcessBackend
from nhx_sandbox.core.backend import ExecRequest, ExecResult, PortLimits, SandboxRef, SandboxSpec, WorkloadNeeds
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
    """The local backend, recording every command, so tests can check what a backend gets to see."""

    def __init__(self, base_dir: Path) -> None:
        super().__init__(base_dir=base_dir)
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

    async def aclose(self) -> None:
        """Count the close, then close."""
        self.closed += 1
        await super().aclose()


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RecordingBackend:
    """One recording backend, which the provider gets whatever backend name it asks for."""
    (tmp_path / "sandboxes").mkdir()
    shared = RecordingBackend(tmp_path / "sandboxes")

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


async def test_a_host_that_exits_fails_readiness_with_its_output(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    provider = _provider(tmp_path)
    spec = _spec(tmp_path)
    spec = spec.model_copy(update={"bootstrap_env": {**spec.bootstrap_env, "FAKE_HOST_MODE": "crash"}})
    async with _running_host(provider, spec) as handle:
        with pytest.raises(GymHostBootstrapFailed, match="bootstrap exploded"):
            await provider.wait_ready(handle, timeout_s=60)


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

    def no_loopback_port(*args: Any, **kwargs: Any) -> None:
        raise OSError("no free port")

    monkeypatch.setattr(provider, "_connect", no_loopback_port)

    with pytest.raises(OSError, match="no free port"):
        await provider.create_host(_spec(tmp_path))
    assert await backend.list_sandboxes({JOB_ID_METADATA_KEY: "job-1"}) == []
    # No other host uses the backend's client, and the orchestrator has no handle to close it through.
    assert backend.closed == 1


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
    assert not host.shim._thread.is_alive()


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


# --- Port requests -------------------------------------------------------------------------------------------------


def _port_provider(tmp_path: Path) -> SandboxBackendGymHostProvider:
    """A provider that sends requests with the backend's port requests; the local backend offers them."""
    return SandboxBackendGymHostProvider(
        backend="local-test",
        root_dir=str(tmp_path / "storage"),
        state_dir=str(tmp_path / "in-sandbox" / "state"),
        python=sys.executable,
        mailbox_wait_s=2.0,
        port_requests=True,
    )


def _exchanges(backend: RecordingBackend) -> int:
    """How many mailbox rounds the backend has run."""
    return sum(" exchange " in request.command for request in backend.requests)


async def test_port_requests_carry_rollouts_without_the_mailbox(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    provider = _port_provider(tmp_path)
    async with _running_host(provider, _spec(tmp_path)) as handle:
        await provider.wait_ready(handle, timeout_s=60)
        rounds = _exchanges(backend)

        reply = await asyncio.to_thread(_post, handle, [{"task": 1}])

        assert reply["results"] == [{"echo": {"task": 1}}]
        assert _exchanges(backend) == rounds, "a rollout ran a mailbox round"


async def test_port_requests_still_report_a_host_that_exited(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path
) -> None:
    """Nothing listening is normal while the host starts; only the mailbox can tell that it never will."""
    provider = _port_provider(tmp_path)
    spec = _spec(tmp_path)
    spec = spec.model_copy(update={"bootstrap_env": {**spec.bootstrap_env, "FAKE_HOST_MODE": "crash"}})
    async with _running_host(provider, spec) as handle:
        with pytest.raises(GymHostBootstrapFailed, match="bootstrap exploded"):
            await provider.wait_ready(handle, timeout_s=60)


async def test_a_sandbox_without_port_requests_falls_back_to_the_mailbox(
    tmp_path: Path, backend: RecordingBackend, state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def not_offered(*args: Any, **kwargs: Any) -> None:
        raise UnsupportedOperation("this profile takes no port requests")

    monkeypatch.setattr(backend, "port_request", not_offered)
    provider = _port_provider(tmp_path)
    async with _running_host(provider, _spec(tmp_path)) as handle:
        await provider.wait_ready(handle, timeout_s=60)
        reply = await asyncio.to_thread(_post, handle, [{"task": 1}])

    assert reply["results"] == [{"echo": {"task": 1}}]
    assert _exchanges(backend) > 0


def test_port_requests_hold_the_host_within_the_backends_limits(tmp_path: Path) -> None:
    """A batch longer than one request can carry ends with the host's own error instead of a lost answer."""
    limits = PortLimits(max_timeout_s=300, max_request_bytes=1 << 20, max_response_bytes=8 << 20)
    spec = _spec(tmp_path)
    long = spec.model_copy(update={"bootstrap_env": {**spec.bootstrap_env, ROLLOUT_DEADLINE_ENV_KEY: "14400"}})
    short = spec.model_copy(update={"bootstrap_env": {**spec.bootstrap_env, ROLLOUT_DEADLINE_ENV_KEY: "60"}})

    held = sandbox_backend._host_env(long, "/state", limits)
    kept = sandbox_backend._host_env(short, "/state", limits)

    assert held[ROLLOUT_DEADLINE_ENV_KEY] == "270"
    assert int(held["NHX_MAX_RESPONSE_BYTES"]) < limits.max_response_bytes
    assert kept[ROLLOUT_DEADLINE_ENV_KEY] == "60"
    assert sandbox_backend._host_env(long, "/state")[ROLLOUT_DEADLINE_ENV_KEY] == "14400"
