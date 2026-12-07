# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Gym host mailbox, end to end on the local test backend.

The local backend runs each sandbox as a directory on this machine. These tests run the real guest program
and a fake Gym host process, and reach the host through the real mailbox and loopback shim.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from nhx_sandbox.backends.local import LocalProcessBackend
from nhx_sandbox.core.backend import ExecRequest, ExecResult, SandboxRef, SandboxSpec
from nhx_sandbox.core.errors import SandboxLost
from sandboxed_gym.host import mailbox
from sandboxed_gym.host.mailbox import GUEST_SOURCE, HostExited, LoopbackShim, SandboxMailbox
from sandboxed_gym.orchestrator import _proxy_reported_error, _sandbox_reported_error

FAKE_HOST = Path(__file__).parent / "fixtures" / "fake_gym_host.py"


class FlakyBackend(LocalProcessBackend):
    """The local backend, able to fail mailbox rounds the way a service outage or a lost sandbox would."""

    def __init__(self, base_dir: Path) -> None:
        super().__init__(base_dir=base_dir)
        self.requests: list[ExecRequest] = []
        self.running = 0
        self.most_running = 0
        #: The error a round fails with, if any.
        self.round_failure: Callable[[ExecRequest], BaseException | None] = lambda request: None
        #: Fail after the round ran, when the sandbox already has its requests, rather than before.
        self.fail_after_running = False

    async def exec(self, ref: SandboxRef, request: ExecRequest) -> ExecResult:
        """Run the command, recording it and how many run at once, and fail it if asked to."""
        self.requests.append(request)
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        try:
            failure = self.round_failure(request) if _is_round(request) else None
            if failure is not None and not self.fail_after_running:
                raise failure

            result = await super().exec(ref, request)
            if failure is not None:
                raise failure
            return result
        finally:
            self.running -= 1


@dataclass
class Host:
    """A fake Gym host running in a local sandbox, and the mailbox and shim that reach it."""

    state: Path
    mailbox: SandboxMailbox
    shim: LoopbackShim


def _is_round(request: ExecRequest) -> bool:
    """Whether a command is a mailbox round."""
    return " exchange " in request.command


def _free_port() -> int:
    """A port nothing is listening on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def backend(tmp_path: Path) -> FlakyBackend:
    (tmp_path / "sandboxes").mkdir()
    return FlakyBackend(tmp_path / "sandboxes")


@pytest.fixture(autouse=True)
def no_retry_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mailbox, "_RETRY_BACKOFF_S", 0.0)


@contextlib.asynccontextmanager
async def _running_host(backend: FlakyBackend, tmp_path: Path, **env: str) -> AsyncGenerator[Host]:
    """Start the fake host with the guest's ``start``, as the provider would, and open a mailbox to it."""
    ref = await backend.create(SandboxSpec(image="local", name_hint="mailbox-test"))
    state = tmp_path / "state"
    state.mkdir()
    env_file = state / "host-env.json"
    env_file.write_text(json.dumps({"FAKE_SECRET": "not-a-real-key", **env}))
    port = _free_port()

    start = [sys.executable, "-I", str(GUEST_SOURCE), "start", str(state), str(env_file), str(tmp_path), str(port)]
    host_command = [sys.executable, "-I", str(FAKE_HOST)]
    started = await backend.exec(ref, ExecRequest(command=shlex.join([*start, "--", *host_command])))
    assert started.exit_code == 0, started.stderr

    box = SandboxMailbox(
        backend, ref, guest_path=str(GUEST_SOURCE), state_dir=str(state), port=port, python=sys.executable, wait_s=2.0
    )
    shim = LoopbackShim(box, asyncio.get_running_loop())
    try:
        yield Host(state=state, mailbox=box, shim=shim)
    finally:
        await box.aclose()
        await asyncio.to_thread(shim.close)
        # The local backend never stops a sandbox's processes itself.
        with contextlib.suppress(OSError, ValueError):
            os.killpg(int((state / "host.pid").read_text()), signal.SIGKILL)
        await backend.delete(ref)


async def _wait_until_listening(host: Host) -> None:
    """Wait for the fake host to open its port, as the provider's readiness check does."""
    for _ in range(100):
        with contextlib.suppress(mailbox.HostUnreachable):
            await host.mailbox.request("GET", "/health")
            return
        await asyncio.sleep(0.1)
    raise AssertionError("the fake host never started listening")


def _post(host: Host, examples: list[dict[str, Any]]) -> dict[str, Any]:
    """Send a rollout to the shim, as the orchestrator does."""
    request = urllib.request.Request(
        f"{host.shim.url}/rollouts/run", data=json.dumps({"examples": examples}).encode(), method="POST"
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read())


def _post_refused(host: Host) -> tuple[int, str]:
    """The status and body of a rollout the shim refuses."""
    with pytest.raises(urllib.error.HTTPError) as refused:
        _post(host, [{"task": 1}])
    return refused.value.code, refused.value.read().decode()


async def test_carries_a_rollout_to_the_host_and_back(backend: FlakyBackend, tmp_path: Path) -> None:
    async with _running_host(backend, tmp_path, NHX_JOB_ID="job-1") as host:
        await _wait_until_listening(host)

        reply = await asyncio.to_thread(_post, host, [{"task": 1}, {"task": 2}])

    assert reply["results"] == [{"echo": {"task": 1}}, {"echo": {"task": 2}}]
    assert reply["job_id"] == "job-1"
    # Read once and deleted, so the job's secrets don't stay on the sandbox's disk.
    assert not (host.state / "host-env.json").exists()
    assert not any("not-a-real-key" in request.command for request in backend.requests)


async def test_reads_a_large_response_as_a_file(backend: FlakyBackend, tmp_path: Path) -> None:
    async with _running_host(backend, tmp_path, FAKE_PADDING="200000") as host:
        await _wait_until_listening(host)

        reply = await asyncio.to_thread(_post, host, [{"task": 1}])

    assert len(reply["padding"]) == 200_000


async def test_concurrent_requests_share_rounds(backend: FlakyBackend, tmp_path: Path) -> None:
    async with _running_host(backend, tmp_path) as host:
        await _wait_until_listening(host)

        replies = await asyncio.gather(*(asyncio.to_thread(_post, host, [{"task": n}]) for n in range(4)))

    assert sorted(reply["results"][0]["echo"]["task"] for reply in replies) == [0, 1, 2, 3]
    # Each request reaches the host exactly once, however many rounds it waits through.
    assert sorted(reply["rollouts_seen"] for reply in replies) == [1, 2, 3, 4]
    # A managed service runs one command per sandbox at a time, so the mailbox never asks for two.
    assert backend.most_running == 1


async def test_a_round_that_fails_after_the_sandbox_took_the_request_starts_one_rollout(
    backend: FlakyBackend, tmp_path: Path
) -> None:
    async with _running_host(backend, tmp_path) as host:
        await _wait_until_listening(host)
        # The two rounds that hand the rollout over fail after the sandbox took it, so it's resent twice.
        failures = iter([RuntimeError("connection reset by the service")] * 2)
        backend.round_failure = lambda request: (
            next(failures, None) if b"/rollouts/run" in (request.stdin or b"") else None
        )
        backend.fail_after_running = True

        reply = await asyncio.to_thread(_post, host, [{"task": 1}])

    assert next(failures, None) is None
    assert reply["rollouts_seen"] == 1


@pytest.mark.parametrize(
    ("failure", "rounds", "reason"),
    [
        (RuntimeError("the service is unavailable"), 5, "5 rounds to the Gym host failed"),
        (SandboxLost("the service deleted it"), 1, "the Gym host's sandbox is gone"),
    ],
    ids=["outage", "lost-sandbox"],
)
async def test_a_request_that_cant_be_carried_is_a_transport_failure(
    backend: FlakyBackend, tmp_path: Path, failure: Exception, rounds: int, reason: str
) -> None:
    async with _running_host(backend, tmp_path) as host:
        await _wait_until_listening(host)
        backend.round_failure = lambda request: failure
        before = len(backend.requests)

        status, body = await asyncio.to_thread(_post_refused, host)

    # The orchestrator blames the transport, not the environment.
    assert status == 502
    assert _sandbox_reported_error(body) is None
    reported = _proxy_reported_error(body) or ""
    assert reported.startswith("mailbox_failed:") and reason in reported
    # An outage is retried a few times; a sandbox that's gone isn't.
    assert sum(_is_round(request) for request in backend.requests[before:]) == rounds


async def test_a_host_not_listening_yet_is_a_transport_failure(backend: FlakyBackend, tmp_path: Path) -> None:
    async with _running_host(backend, tmp_path, FAKE_STARTUP_S="60") as host:
        status, body = await asyncio.to_thread(_post_refused, host)

    assert status == 503
    assert _sandbox_reported_error(body) is None
    assert (_proxy_reported_error(body) or "").startswith("host_unreachable:")


async def test_a_host_that_exited_is_an_environment_failure(backend: FlakyBackend, tmp_path: Path) -> None:
    async with _running_host(backend, tmp_path, FAKE_HOST_MODE="crash") as host:
        # The mailbox notices the exit on a round; until then a request finds nothing listening.
        for _ in range(100):
            try:
                await host.mailbox.request("GET", "/health")
            except HostExited:
                break
            except mailbox.HostUnreachable:
                await asyncio.sleep(0.1)

        status, body = await asyncio.to_thread(_post_refused, host)

    assert status == 502
    reported = _sandbox_reported_error(body)
    assert reported is not None and "host_exited" in reported and "bootstrap exploded" in reported


def test_a_request_sent_twice_reaches_the_host_once(tmp_path: Path) -> None:
    """A round can fail after the sandbox took its requests; the resend must not start a second rollout."""
    state = tmp_path / "state"
    request_id = uuid.uuid4().hex
    order = {
        "port": _free_port(),
        "submit": [{"id": request_id, "method": "GET", "path": "/health", "headers": [], "body_b64": ""}],
        "wait_s": 0,
    }

    for _ in range(2):
        subprocess.run(
            [sys.executable, "-I", str(GUEST_SOURCE), "exchange", str(state)],
            input=json.dumps(order).encode(),
            capture_output=True,
            check=True,
        )

    assert [path.name for path in (state / "requests").glob("*.taken")] == [f"{request_id}.taken"]
    # Nothing listens on the port, so the one forward reports it as refused.
    response = state / "responses" / f"{request_id}.json"
    for _ in range(100):
        if response.exists():
            break
        time.sleep(0.05)
    assert json.loads(response.read_text())["error"] == "refused"
