# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""How ``PortCarrier`` turns a backend's port request outcomes into the mailbox's, and when it uses the mailbox.

The provider's own tests run it end to end on the local backend. These cover what the local backend can't make
happen: a request the backend didn't send, one whose outcome is unknown, and one too large for the port route.
"""

from __future__ import annotations

from typing import Any

import pytest
from nhx_sandbox.core.backend import PortLimits, PortRequest, PortResponse, SandboxRef
from nhx_sandbox.core.errors import PortUnanswered, SandboxBackendError, SandboxLost, TransientBackendError
from sandboxed_gym.host import port_carrier
from sandboxed_gym.host.mailbox import HostExited, HostUnreachable, MailboxError, MailboxResponse
from sandboxed_gym.host.port_carrier import PortCarrier

REF = SandboxRef(backend="fake", id="sandbox-1", name="gym-host")


class _Backend:
    """Answers each port request with the next of ``outcomes``: a response, or an exception to raise."""

    port_limits = PortLimits(max_timeout_s=300, max_request_bytes=16, max_response_bytes=1024)

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.sent: list[PortRequest] = []

    async def port_request(self, ref: SandboxRef, port: int, request: PortRequest) -> PortResponse:
        self.sent.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _Mailbox:
    """Carries what the port route can't, and reports the host's process as ``exited``."""

    def __init__(self, exited: HostExited | None = None) -> None:
        self.exited = exited
        self.carried: list[tuple[str, str]] = []

    async def request(self, method: str, path: str, headers: Any = None, body: bytes = b"") -> MailboxResponse:
        self.carried.append((method, path))
        return MailboxResponse(status=200, headers=[], body=b"via mailbox")

    async def host_exited(self) -> HostExited | None:
        return self.exited


@pytest.fixture(autouse=True)
def _no_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(port_carrier, "_NOT_SENT_MAX_PAUSE_S", 0.0)


def _carrier(backend: _Backend, mailbox: _Mailbox | None = None) -> PortCarrier:
    return PortCarrier(backend, REF, 8080, mailbox or _Mailbox())  # ty: ignore[invalid-argument-type]


async def test_an_answer_comes_back_as_the_hosts_response() -> None:
    backend = _Backend(PortResponse(status=201, headers=[("X-A", "1")], body=b"{}"))

    response = await _carrier(backend).request("POST", "/rollouts/run", {"X-Trace": "t"}, b"{}")

    assert (response.status, response.headers, response.body) == (201, [("X-A", "1")], b"{}")
    assert backend.sent[0].timeout_s == 300 and backend.sent[0].headers == {"X-Trace": "t"}


async def test_a_request_the_backend_did_not_send_is_sent_again() -> None:
    backend = _Backend(TransientBackendError("busy"), TransientBackendError("busy"), PortResponse(status=200))

    assert (await _carrier(backend).request("GET", "/health")).status == 200
    assert len(backend.sent) == 3


async def test_a_request_that_may_have_arrived_is_never_sent_again() -> None:
    backend = _Backend(SandboxBackendError("stream lost"), PortResponse(status=200))

    with pytest.raises(MailboxError, match="may or may not have arrived"):
        await _carrier(backend).request("POST", "/rollouts/run")
    assert len(backend.sent) == 1


async def test_nothing_listening_is_told_apart_from_a_host_that_exited() -> None:
    refused = PortUnanswered("refused", "nothing is listening")

    with pytest.raises(HostUnreachable) as starting:
        await _carrier(_Backend(refused)).request("GET", "/health")
    assert starting.value.refused

    exited = HostExited("the Gym host exited", ["bootstrap exploded"])
    with pytest.raises(HostExited):
        await _carrier(_Backend(refused), _Mailbox(exited)).request("GET", "/health")


async def test_a_server_that_answered_badly_is_unreachable_not_starting() -> None:
    with pytest.raises(HostUnreachable) as unreachable:
        await _carrier(_Backend(PortUnanswered("timeout", "too slow"))).request("POST", "/rollouts/run")
    assert not unreachable.value.refused


async def test_a_gone_sandbox_fails_the_request() -> None:
    with pytest.raises(MailboxError, match="gone"):
        await _carrier(_Backend(SandboxLost("evicted"))).request("GET", "/health")


async def test_what_the_port_route_cannot_carry_goes_through_the_mailbox() -> None:
    from nhx_sandbox.core.errors import UnsupportedOperation

    mailbox = _Mailbox()
    backend = _Backend(UnsupportedOperation("no port requests on this profile"))
    carrier = _carrier(backend, mailbox)

    # Larger than the backend's request limit: never offered to it.
    assert (await carrier.request("POST", "/rollouts/run", body=b"x" * 17)).body == b"via mailbox"
    assert backend.sent == []

    # Not offered on this sandbox: this request and every later one use the mailbox.
    assert (await carrier.request("GET", "/health")).body == b"via mailbox"
    assert (await carrier.request("GET", "/health")).body == b"via mailbox"
    assert len(backend.sent) == 1 and len(mailbox.carried) == 3
