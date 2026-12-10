# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Gym host mailbox, end to end on the local test backend.

The local backend runs each sandbox as a directory on this machine. These tests run the real guest program
and a fake Gym host process, and reach the host through the real mailbox and loopback shim.
"""

from __future__ import annotations

import asyncio
import base64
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
from sandboxed_gym.host import mailbox, mailbox_guest
from sandboxed_gym.host.mailbox import GUEST_SOURCE, HostExited, LoopbackShim, SandboxMailbox
from sandboxed_gym.orchestrator import _proxy_reported_error, _sandbox_reported_error

FAKE_HOST = Path(__file__).parent / "fixtures" / "fake_gym_host.py"
#: A synthetic secret in the fake host's environment, which the guest must mask.
SECRET = "not-a-real-key-0123456789"


class FlakyBackend(LocalProcessBackend):
    """The local backend, able to fail mailbox rounds the way a service outage or a lost sandbox would."""

    def __init__(self, base_dir: Path) -> None:
        super().__init__(base_dir=base_dir)
        self.requests: list[ExecRequest] = []
        #: Every command's output, as the backend's service would see it.
        self.outputs: list[str] = []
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
            self.outputs.append(result.stdout + result.stderr)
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
    env_file.write_text(json.dumps({"env": {"FAKE_SECRET": SECRET, **env}, "mask": [SECRET]}))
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
    assert not any(SECRET in request.command for request in backend.requests)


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
    crash_output = f"fake host: bootstrap exploded with key {SECRET}"
    async with _running_host(backend, tmp_path, FAKE_HOST_MODE="crash", FAKE_CRASH_OUTPUT=crash_output) as host:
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
    assert reported is not None and "host_exited" in reported and "bootstrap exploded with key ***" in reported
    # The host printed its secret; it never leaves the sandbox, neither in the error nor in any command's output.
    assert SECRET not in body
    assert not any(SECRET in output for output in backend.outputs)


class ScriptedBackend(LocalProcessBackend):
    """Answers mailbox rounds itself, without a guest program, so a test can hold a round or a body read open."""

    def __init__(self, base_dir: Path) -> None:
        super().__init__(base_dir=base_dir)
        self.running = 0
        self.most_running = 0
        #: How long each round takes.
        self.round_s = 0.0
        #: What the next round reports as finished.
        self.done: dict[str, Any] = {}
        #: Set to let a body read finish.
        self.release_body = asyncio.Event()
        #: Body reads that fail, as a dropped connection would, before one succeeds.
        self.body_failures = 0
        #: Whether rounds report the host as running.
        self.host_alive = True
        #: Each round's order, and whether that round reported responses.
        self.rounds: list[tuple[dict[str, Any], bool]] = []

    async def exec(self, ref: SandboxRef, request: ExecRequest) -> ExecResult:
        """Report the scripted responses, counting how many commands run at once."""
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        try:
            await asyncio.sleep(self.round_s)
            done, self.done = self.done, {}
            self.rounds.append((json.loads(request.stdin or b"{}"), bool(done)))
            host = {"alive": self.host_alive, "started": True, "log_tail": ["the host's last line"]}
            return ExecResult(exit_code=0, stdout=json.dumps({"host": host, "done": done}), stderr="")
        finally:
            self.running -= 1

    async def read_file(self, ref: SandboxRef, path: str) -> bytes:
        """A large response body, once the test allows it."""
        await self.release_body.wait()
        if self.body_failures:
            self.body_failures -= 1
            raise ConnectionResetError("connection reset by the service")
        return b"large body"


async def _scripted_mailbox(tmp_path: Path) -> tuple[ScriptedBackend, SandboxMailbox]:
    """A mailbox on the scripted backend."""
    (tmp_path / "sandboxes").mkdir()
    backend = ScriptedBackend(tmp_path / "sandboxes")
    ref = await backend.create(SandboxSpec(image="local", name_hint="mailbox-test"))
    return backend, SandboxMailbox(backend, ref, guest_path="guest.py", state_dir="/state", port=1, wait_s=0)


async def test_a_request_cancelled_while_its_body_is_read_leaves_the_pump_running(tmp_path: Path) -> None:
    """A caller can give up mid-read, as readiness does with wait_for; the other requests must still complete."""
    backend, box = await _scripted_mailbox(tmp_path)
    try:
        abandoned = asyncio.ensure_future(box.request("GET", "/health"))
        while not box._pending:
            await asyncio.sleep(0)
        [abandoned_id] = box._pending
        backend.done = {abandoned_id: {"status": 200, "headers": [], "body_path": "/state/responses/a.body"}}
        await asyncio.sleep(0.1)  # the round reports it, and the body read starts and blocks
        abandoned.cancel()

        backend.release_body.set()
        other = await asyncio.wait_for(_answered(box, backend, abandoned_id), timeout=5)

        assert other.body == b"small body"
        assert box._pump is not None and not box._pump.done()
    finally:
        await box.aclose()


async def _answered(box: SandboxMailbox, backend: ScriptedBackend, earlier: str) -> mailbox.MailboxResponse:
    """Send one more request, after the ``earlier`` one, and answer it inline."""
    task = asyncio.ensure_future(box.request("GET", "/health"))
    while not (new := [request_id for request_id in box._pending if request_id != earlier]):
        await asyncio.sleep(0.01)
    backend.done = {new[0]: {"status": 200, "headers": [], "body_b64": base64.b64encode(b"small body").decode()}}
    return await task


async def test_a_request_sent_in_answer_to_a_response_rides_the_next_round(tmp_path: Path) -> None:
    """The orchestrator refills a rollout slot as soon as one returns; missing the next round costs a whole round."""
    backend, box = await _scripted_mailbox(tmp_path)
    backend.round_s = 0.01
    first = asyncio.ensure_future(box.request("POST", "/rollouts/run"))
    second = asyncio.ensure_future(box.request("POST", "/rollouts/run"))
    waiting = [second]
    try:
        while len(box._pending) < 2:
            await asyncio.sleep(0)
        first_id, second_id = box._pending
        backend.done = {first_id: {"status": 200, "headers": [], "body_b64": ""}}

        await asyncio.wait_for(first, timeout=5)
        waiting.append(asyncio.ensure_future(box.request("POST", "/rollouts/run")))
        while not (new := [request_id for request_id in box._pending if request_id not in (first_id, second_id)]):
            await asyncio.sleep(0)
        while not any(item["id"] == new[0] for order, _ in backend.rounds for item in order["submit"]):
            await asyncio.sleep(0.01)

        delivered = next(index for index, (_, reported) in enumerate(backend.rounds) if reported)
        assert [item["id"] for item in backend.rounds[delivered + 1][0]["submit"]] == new
    finally:
        await box.aclose()
        for task in waiting:
            with contextlib.suppress(mailbox.MailboxError):
                await task


async def test_closing_while_a_body_is_read_fails_the_request(tmp_path: Path) -> None:
    """The request is still registered during the read, so closing the mailbox fails it instead of losing it."""
    backend, box = await _scripted_mailbox(tmp_path)
    waiting = asyncio.ensure_future(box.request("GET", "/health"))
    while not box._pending:
        await asyncio.sleep(0)
    [request_id] = box._pending
    backend.done = {request_id: {"status": 200, "headers": [], "body_path": "/state/responses/a.body"}}
    await asyncio.sleep(0.1)  # the body read starts and blocks

    await box.aclose()

    with pytest.raises(mailbox.MailboxError, match="closed"):
        await asyncio.wait_for(waiting, timeout=5)


async def test_reading_the_hosts_log_waits_for_the_round_in_flight(tmp_path: Path) -> None:
    """A managed service may run one command per sandbox, so the log read must not run beside a round."""
    backend, box = await _scripted_mailbox(tmp_path)
    backend.round_s = 0.2
    waiting = asyncio.ensure_future(box.request("GET", "/health"))
    try:
        await asyncio.sleep(0.05)  # a round is running

        assert await box.host_log_tail() == ["the host's last line"]
        assert backend.most_running == 1
    finally:
        await box.aclose()
        with contextlib.suppress(mailbox.MailboxError):
            await waiting


async def test_a_body_read_that_fails_briefly_is_retried_before_the_response_is_acknowledged(tmp_path: Path) -> None:
    """The body is finished work, such as a whole batch; acknowledging it lets the guest delete it."""
    backend, box = await _scripted_mailbox(tmp_path)
    backend.release_body.set()
    backend.body_failures = 2
    try:
        waiting = asyncio.ensure_future(box.request("POST", "/rollouts/run"))
        while not box._pending:
            await asyncio.sleep(0)
        [request_id] = box._pending
        backend.done = {request_id: {"status": 200, "headers": [], "body_path": "/state/responses/a.body"}}

        response = await asyncio.wait_for(waiting, timeout=5)

        assert response.body == b"large body"
        assert backend.body_failures == 0
        assert box._acks == [request_id]
    finally:
        await box.aclose()


async def test_a_forward_that_failed_as_the_host_exited_is_the_hosts_failure(tmp_path: Path) -> None:
    """Blamed on the transport, the orchestrator would retry a rollout the environment broke."""
    backend, box = await _scripted_mailbox(tmp_path)
    try:
        waiting = asyncio.ensure_future(box.request("POST", "/rollouts/run"))
        while not box._pending:
            await asyncio.sleep(0)
        [request_id] = box._pending
        backend.host_alive = False
        backend.done = {request_id: {"error": "failed", "detail": "RemoteDisconnected: closed without a response"}}

        with pytest.raises(HostExited) as exited:
            await asyncio.wait_for(waiting, timeout=5)
        assert exited.value.log_tail == ["the host's last line"]
    finally:
        await box.aclose()


def test_a_handoff_interrupted_before_forward_started_can_be_submitted_again(tmp_path: Path) -> None:
    """Only a running forward holds the claim, so the resend isn't skipped with nothing left to answer it."""
    state = str(tmp_path / "state")
    mailbox_guest._ensure_dirs(state)
    item = {"id": uuid.uuid4().hex, "method": "GET", "path": "/health", "headers": [], "body_b64": ""}
    paths = mailbox_guest._paths(state, item["id"])
    # What an exchange stopped after saving the request, but before starting its forward, leaves behind.
    mailbox_guest._write_atomic(paths["request_body"], b"")
    mailbox_guest._write_atomic(
        paths["request"], json.dumps({"method": "GET", "path": "/health", "headers": []}).encode()
    )
    assert not Path(paths["taken"]).exists()

    mailbox_guest._submit(state, item, _free_port())

    # Nothing listens on the port, so the forward that now owns it reports it as refused.
    response = _wait_for_file(Path(paths["response"]))
    assert json.loads(response.read_text())["error"] == "refused"


def test_a_request_that_cant_be_handed_over_fails_alone(tmp_path: Path) -> None:
    """It's answered with an error at once, rather than failing the whole round and the requests beside it."""
    state = tmp_path / "state"
    order = {
        "port": _free_port(),
        # An id the guest refuses to turn into a file name, so saving the request fails.
        "submit": [{"id": ".bad", "method": "GET", "path": "/health", "headers": [], "body_b64": ""}],
        "wait": [uuid.uuid4().hex],
        "wait_s": 5,
    }

    started = time.monotonic()
    exchanged = subprocess.run(
        [sys.executable, "-I", str(GUEST_SOURCE), "exchange", str(state)],
        input=json.dumps(order).encode(),
        capture_output=True,
        check=True,
    )

    done = json.loads(exchanged.stdout)["done"]
    assert list(done) == [".bad"]
    assert done[".bad"]["error"] == "failed" and "bad request id" in done[".bad"]["detail"]
    # Answered at once, not after the round's wait.
    assert time.monotonic() - started < 5


def test_a_forward_that_cant_read_its_request_answers_with_an_error(tmp_path: Path) -> None:
    """It holds the claim, so nothing else would ever answer the request."""
    state = str(tmp_path / "state")
    mailbox_guest._ensure_dirs(state)

    assert mailbox_guest.forward(state, "r1", str(_free_port())) == 0

    response = mailbox_guest._read_response(state, "r1", inline_room=1024)
    assert response is not None
    assert response["error"] == "failed" and "couldn't read the saved request" in response["detail"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_forward_that_cant_claim_its_request_answers_with_an_error(tmp_path: Path) -> None:
    """The exchange that started it has returned, so without a response the job would wait for the request."""
    state = str(tmp_path / "state")
    mailbox_guest._ensure_dirs(state)
    requests = Path(state) / "requests"
    requests.chmod(0o500)  # The claim can't be created, as on a full disk.
    try:
        assert mailbox_guest.forward(state, "r1", str(_free_port())) == 0
    finally:
        requests.chmod(0o700)

    response = mailbox_guest._read_response(state, "r1", inline_room=1024)
    assert response is not None
    assert response["error"] == "failed" and "couldn't claim the request" in response["detail"]


def test_a_secret_cut_by_the_log_window_isnt_returned(tmp_path: Path) -> None:
    """The tail is read from the last 64 KiB; if that starts inside a secret, its fragment matches no mask."""
    state = tmp_path / "state"
    mailbox_guest._ensure_dirs(str(state))
    (state / "host.mask").write_text(json.dumps([SECRET]))
    # Sized so the 64 KiB window starts five characters into the secret, with one long line after it.
    after = "\n" + "z" * (64 * 1024 - len(SECRET) + 5 - 2) + "\n"
    (state / "host.log").write_text("x" * 100 + SECRET + after)

    tail = mailbox_guest._log_tail(str(state))

    assert not any(SECRET[5:] in line for line in tail)
    assert tail == [after.strip()]


def test_acknowledging_keeps_the_claim_while_the_request_remains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late forward that finds no claim must find nothing to send, or it would run the request again."""
    state = str(tmp_path / "state")
    mailbox_guest._ensure_dirs(state)
    paths = mailbox_guest._paths(state, "r1")
    for path in paths.values():
        Path(path).write_text("x")
    remove = mailbox_guest._remove

    def request_stuck(path: str) -> None:
        if path == paths["request"]:
            raise PermissionError(path)
        remove(path)

    monkeypatch.setattr(mailbox_guest, "_remove", request_stuck)
    mailbox_guest._acknowledge(state, "r1")
    assert Path(paths["taken"]).exists()

    monkeypatch.undo()
    mailbox_guest._acknowledge(state, "r1")
    assert not any(Path(path).exists() for path in paths.values())


def _wait_for_file(path: Path) -> Path:
    """Wait for a detached process to write ``path``."""
    for _ in range(100):
        if path.exists():
            return path
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


def test_a_response_that_cant_be_saved_becomes_an_error_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a response the job would wait for the request until the host exits."""
    state = str(tmp_path / "state")
    mailbox_guest._ensure_dirs(state)
    paths = mailbox_guest._paths(state, "r1")
    Path(paths["request"]).write_text(json.dumps({"method": "GET", "path": "/health", "headers": []}))
    Path(paths["request_body"]).write_bytes(b"")
    write_atomic = mailbox_guest._write_atomic

    def disk_full_for_the_body(path: str, data: bytes) -> None:
        if path == paths["response_body"]:
            raise OSError(28, "No space left on device")
        write_atomic(path, data)

    monkeypatch.setattr(mailbox_guest, "_write_atomic", disk_full_for_the_body)

    assert mailbox_guest.forward(state, "r1", str(_free_port())) == 0

    # The next exchange reads it like any other response: the error, with an empty body.
    response = mailbox_guest._read_response(state, "r1", inline_room=1024)
    assert response is not None
    assert response["error"] == "failed" and "No space left on device" in response["detail"]
    assert (response["body_size"], response["body_b64"]) == (0, "")


def test_a_failed_write_leaves_no_partial_file(tmp_path: Path) -> None:
    """A partial file would keep its blocks, which on a full disk the fallback error response needs."""
    target = tmp_path / "response.json"
    target.mkdir()  # So the final rename fails after the data was written.

    with pytest.raises(OSError):
        mailbox_guest._write_atomic(str(target), b"a response")

    assert [path.name for path in tmp_path.iterdir()] == ["response.json"]


@pytest.mark.skipif(sys.platform == "win32", reason="process groups")
def test_stop_kills_a_child_that_outlives_the_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The host exits on SIGTERM, but a child that ignores it is still in the host's group and must be killed."""
    state = tmp_path / "state"
    env_file = tmp_path / "env.json"
    env_file.write_text(json.dumps({"env": {}, "mask": []}))
    child_pid_file = tmp_path / "child.pid"
    script = f"(trap '' TERM; exec sleep 60) & echo $! > {shlex.quote(str(child_pid_file))}; wait"
    start = [sys.executable, "-I", str(GUEST_SOURCE), "start", str(state), str(env_file), str(tmp_path), "1"]
    subprocess.run([*start, "--", "sh", "-c", script], check=True, capture_output=True)
    for _ in range(100):
        if child_pid_file.exists() and child_pid_file.read_text().strip():
            break
        time.sleep(0.05)
    child = int(child_pid_file.read_text())
    monkeypatch.setattr(mailbox_guest, "_STOP_GRACE_S", 2.0)

    mailbox_guest.stop(str(state))

    # The guest's own check, which counts a zombie as exited: nothing may reap the child promptly.
    for _ in range(100):
        if not mailbox_guest._alive(child):
            return
        time.sleep(0.05)
    raise AssertionError("the child that ignored SIGTERM is still running")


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

    # The detached forward claims the request, so wait for its answer before looking for the claim.
    # Nothing listens on the port, so the one forward reports it as refused.
    response = _wait_for_file(state / "responses" / f"{request_id}.json")
    assert json.loads(response.read_text())["error"] == "refused"
    assert [path.name for path in (state / "requests").glob("*.taken")] == [f"{request_id}.taken"]
