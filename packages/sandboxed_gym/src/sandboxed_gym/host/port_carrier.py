# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""HTTP to a Gym host through the backend's port requests, one request per call, with the mailbox as fallback.

The mailbox (``mailbox.py``) carries every request through commands and files, which adds seconds to each and
runs one round at a time. A backend that implements ``PortAccess`` can send the request to the host's port
directly. :class:`PortCarrier` does that, and has the same ``request`` as the mailbox, so the loopback shim
serves either one.

The mailbox stays in use for what only commands can do: telling a host that exited from one still starting, and
reading its output. It also carries any request the port route can't: one larger than the backend allows, or
every request once the sandbox turns out not to offer port requests.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping

from nhx_sandbox.core.backend import PortAccess, PortRequest, PortResponse, SandboxRef
from nhx_sandbox.core.errors import (
    PortUnanswered,
    SandboxBackendError,
    SandboxNotFound,
    TransientBackendError,
    UnsupportedOperation,
)

from sandboxed_gym.host.mailbox import HostUnreachable, MailboxError, MailboxResponse, SandboxMailbox

LOGGER = logging.getLogger(__name__)

#: Attempts at a request the backend says it didn't send, and the longest pause between them.
_NOT_SENT_ATTEMPTS = 5
_NOT_SENT_MAX_PAUSE_S = 8.0


class PortCarrier:
    """Sends each request to the Gym host with ``backend.port_request``; the mailbox handles the rest.

    Args:
        backend: The sandbox's backend, which implements ``PortAccess``.
        ref: The sandbox.
        port: The host's port inside the sandbox.
        mailbox: The sandbox's mailbox: it reports a host that exited, reads its output, and carries what the port
            route can't.
    """

    def __init__(self, backend: PortAccess, ref: SandboxRef, port: int, mailbox: SandboxMailbox) -> None:
        self._backend = backend
        self._ref = ref
        self._port = port
        self._mailbox = mailbox
        # Cleared for good once the backend says this sandbox doesn't offer port requests.
        self._ports_offered = True

    async def request(
        self, method: str, path: str, headers: Mapping[str, str] | None = None, body: bytes = b""
    ) -> MailboxResponse:
        """Send one request to the host and return its response.

        Raises:
            HostUnreachable: Nothing answered on the host's port, or the host answered badly.
            HostExited: The host's process has exited.
            MailboxError: The request couldn't be carried, or its outcome is unknown.
        """
        limits = self._backend.port_limits
        if not self._ports_offered or len(body) > limits.max_request_bytes:
            return await self._mailbox.request(method, path, headers, body)

        request = PortRequest(
            method=method, path=path, headers=dict(headers or {}), body=body, timeout_s=limits.max_timeout_s
        )
        try:
            response = await self._send(request)
        except UnsupportedOperation as exc:
            # Raised before anything was sent: this sandbox's profile doesn't offer port requests.
            LOGGER.warning(
                "the Gym host's sandbox %s takes no port requests (%s); using the mailbox", self._ref.name, exc
            )
            self._ports_offered = False
            return await self._mailbox.request(method, path, headers, body)
        except PortUnanswered as exc:
            raise await self._unanswered(exc) from None
        except SandboxNotFound as exc:
            raise MailboxError(f"the Gym host's sandbox is gone: {exc}") from None
        except SandboxBackendError as exc:
            # The request may have reached the host, so it's never sent again.
            raise MailboxError(f"a request to the Gym host may or may not have arrived: {exc}") from None

        return MailboxResponse(status=response.status, headers=list(response.headers), body=response.body)

    async def host_log_tail(self) -> list[str]:
        """The end of the host's output, read through the mailbox."""
        return await self._mailbox.host_log_tail()

    async def aclose(self) -> None:
        """Close the mailbox. Port requests hold nothing open."""
        await self._mailbox.aclose()

    async def _send(self, request: PortRequest) -> PortResponse:
        """``port_request``, sent again while the backend says it wasn't sent, a few times with growing pauses."""
        for attempt in range(1, _NOT_SENT_ATTEMPTS + 1):
            try:
                return await self._backend.port_request(self._ref, self._port, request)
            except TransientBackendError as exc:
                if attempt == _NOT_SENT_ATTEMPTS:
                    raise MailboxError(f"a request to the Gym host was refused {attempt} times: {exc}") from None
                await asyncio.sleep(min(_NOT_SENT_MAX_PAUSE_S, 0.5 * 2**attempt))
        raise AssertionError("unreachable: the loop either returns or raises")

    async def _unanswered(self, exc: PortUnanswered) -> Exception:
        """The mailbox's error for a request the host didn't answer, telling a host that exited from one starting."""
        if exc.reason != "refused":
            return HostUnreachable(str(exc), refused=False)

        # Nothing is listening: the host is still setting up, or its process is gone. Only a command can tell.
        try:
            exited = await self._mailbox.host_exited()
        except Exception:  # noqa: BLE001 - the refusal is the answer; the host's state only refines it.
            LOGGER.debug("could not ask whether the Gym host exited", exc_info=True)
            exited = None
        return exited or HostUnreachable(str(exc), refused=True)
