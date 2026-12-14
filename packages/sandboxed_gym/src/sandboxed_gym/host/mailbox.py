# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""HTTP to a Gym host that the job can't reach over the network, carried as files through a sandbox backend.

The orchestrator talks to its Gym host over HTTP. Some sandbox backends, such as a managed sandbox service,
offer no route to a port inside the sandbox: only commands and file transfer. For those:

- :class:`LoopbackShim` serves the host's URLs on the job's own loopback, so the orchestrator works unchanged.
- :class:`SandboxMailbox` carries each request into the sandbox, and its response back out, by running the
  guest program (``mailbox_guest.py``) with the backend's ordinary commands.

One command, a "round", carries every request waiting at that moment. It hands over new requests, confirms the
responses already received, and waits briefly inside the sandbox for a response to be ready.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import shlex
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

from nhx_sandbox.core.backend import ExecRequest, SandboxBackend, SandboxRef
from nhx_sandbox.core.errors import SandboxLost, SandboxNotFound

LOGGER = logging.getLogger(__name__)

#: The guest program's source, which the caller uploads into the sandbox.
GUEST_SOURCE = Path(__file__).with_name("mailbox_guest.py")
#: How long one round waits in the sandbox for a response. A new request waits for the current round to end.
DEFAULT_WAIT_S = 20.0
#: Response bytes returned in a round's output; larger bodies are read as files, since output is limited.
DEFAULT_INLINE_LIMIT = 64 * 1024
#: Failed rounds in a row, such as during a brief outage of the service, before waiting requests fail.
_MAX_FAILED_ROUNDS = 5
_RETRY_BACKOFF_S = 5.0
#: Headers that describe one HTTP connection rather than the request, so they're never passed on.
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "transfer-encoding",
        "te",
        "trailer",
        "upgrade",
        "proxy-connection",
        "content-length",
        "host",
    }
)


class HostUnreachable(RuntimeError):
    """The request reached the sandbox but not the host. ``refused`` means nothing is listening on its port yet."""

    def __init__(self, message: str, *, refused: bool) -> None:
        super().__init__(message)
        self.refused = refused


class HostExited(RuntimeError):
    """The Gym host's process has exited. ``log_tail`` holds the end of its output."""

    def __init__(self, message: str, log_tail: list[str]) -> None:
        super().__init__(message)
        self.log_tail = log_tail


class MailboxError(RuntimeError):
    """The mailbox itself failed: rounds kept failing, the sandbox went away, or the mailbox was closed."""


@dataclass(frozen=True)
class MailboxResponse:
    """One response from the host."""

    status: int
    headers: list[tuple[str, str]]
    body: bytes


class HostCarrier(Protocol):
    """What :class:`LoopbackShim` needs: something that sends one request to the host and returns its response.

    :class:`SandboxMailbox` is one. A carrier raises :class:`HostUnreachable`, :class:`HostExited` or
    :class:`MailboxError` for a request it couldn't complete, which the shim turns into an HTTP error.
    """

    async def request(
        self, method: str, path: str, headers: Mapping[str, str] | None = None, body: bytes = b""
    ) -> MailboxResponse: ...


@dataclass(frozen=True)
class _Pending:
    """A request waiting for its response. ``submit`` is set until a round has handed the request over."""

    future: asyncio.Future[MailboxResponse]
    submit: dict[str, Any] | None


class SandboxMailbox:
    """Carries HTTP requests to the Gym host in one sandbox, and the responses back.

    Use it only from the event loop that owns ``backend``, because the backend's client belongs to that loop.
    Other threads go through ``asyncio.run_coroutine_threadsafe``, as :class:`LoopbackShim` does.

    Args:
        backend: The backend that created the sandbox.
        ref: The sandbox.
        guest_path: Where the guest program was uploaded in the sandbox.
        state_dir: The guest program's working directory in the sandbox.
        port: The host's port inside the sandbox.
        python: The image's Python, which runs the guest program.
        wait_s: How long one round waits in the sandbox for a response.
        inline_limit: Response bytes a round may return in its output.
    """

    def __init__(
        self,
        backend: SandboxBackend,
        ref: SandboxRef,
        *,
        guest_path: str,
        state_dir: str,
        port: int,
        python: str = "python3",
        wait_s: float = DEFAULT_WAIT_S,
        inline_limit: int = DEFAULT_INLINE_LIMIT,
    ) -> None:
        self._backend = backend
        self._ref = ref
        self._command = shlex.join([python, "-I", guest_path, "exchange", state_dir])
        self._port = port
        self._wait_s = wait_s
        self._inline_limit = inline_limit

        self._pending: dict[str, _Pending] = {}
        # Responses received, to confirm in the next round so the guest can delete their files.
        self._acks: list[str] = []
        self._wake = asyncio.Event()
        # Held while a command runs in the sandbox (see _round).
        self._exec_lock = asyncio.Lock()
        self._pump: asyncio.Task[None] | None = None
        self._exited: HostExited | None = None
        self._closed = False

    async def request(
        self, method: str, path: str, headers: Mapping[str, str] | None = None, body: bytes = b""
    ) -> MailboxResponse:
        """Send one request to the host and return its response.

        Raises:
            HostUnreachable: Nothing answered on the host's port.
            HostExited: The host's process has exited.
            MailboxError: The request couldn't be carried, or the mailbox was closed.
        """
        if self._closed:
            raise MailboxError("the mailbox is closed")
        if self._exited is not None:
            raise self._exited

        request_id = uuid.uuid4().hex
        future: asyncio.Future[MailboxResponse] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = _Pending(
            future=future, submit=_submit_item(request_id, method, path, headers, body)
        )

        self._ensure_pump()
        self._wake.set()
        return await future

    async def host_log_tail(self) -> list[str]:
        """The end of the host's output, for an error message. Empty if it can't be read."""
        try:
            result = await self._round({"submit": [], "wait": [], "ack": [], "wait_s": 0, "with_log": True})
        except Exception:  # noqa: BLE001 - only adds detail to an error that's already being raised.
            LOGGER.debug("could not read the Gym host's log", exc_info=True)
            return []
        return [str(line) for line in result.get("host", {}).get("log_tail") or []]

    async def host_exited(self) -> HostExited | None:
        """Whether the host's process has exited, asked with one round; None while it runs.

        For a caller that reaches the host another way, to tell "not listening yet" from "gone for good".

        Raises:
            Exception: The round itself failed, so the host's state is unknown.
        """
        result = await self._round({"submit": [], "wait": [], "ack": [], "wait_s": 0, "with_log": True})
        return _exited_from(result.get("host") or {})

    async def aclose(self) -> None:
        """Stop carrying requests, and fail the ones still waiting."""
        self._closed = True
        if self._pump is not None:
            self._pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pump
        self._fail_all(MailboxError("the mailbox was closed while the request was waiting"))

    def _ensure_pump(self) -> None:
        """Start the task that runs rounds, if it isn't running."""
        if self._pump is None or self._pump.done():
            self._pump = asyncio.get_running_loop().create_task(self._run(), name="gym-host-mailbox")

    async def _run(self) -> None:
        """Run rounds while requests are waiting, and sleep until a new one arrives."""
        failed_rounds = 0
        while not self._closed:
            if not self._pending:
                self._wake.clear()
                await self._wake.wait()
                continue

            order = self._next_order()
            try:
                result = await self._round(order)
            except (SandboxLost, SandboxNotFound) as exc:
                # Nothing to retry: the sandbox is gone.
                self._fail_all(MailboxError(f"the Gym host's sandbox is gone: {exc}"))
                continue
            except Exception as exc:  # noqa: BLE001 - retried a few times, then reported to every caller.
                failed_rounds += 1
                await self._round_failed(exc, failed_rounds)
                if failed_rounds >= _MAX_FAILED_ROUNDS:
                    failed_rounds = 0
                continue

            failed_rounds = 0
            await self._round_succeeded(order, result)

    def _next_order(self) -> dict[str, Any]:
        """What the next round sends: new requests, the ids still awaited, and the responses to confirm."""
        return {
            "submit": [pending.submit for pending in self._pending.values() if pending.submit is not None],
            "wait": [request_id for request_id, pending in self._pending.items() if pending.submit is None],
            "ack": list(self._acks),
            "port": self._port,
            "wait_s": self._wait_s,
            "inline_limit": self._inline_limit,
        }

    async def _round(self, order: Mapping[str, Any]) -> dict[str, Any]:
        """Run one ``exchange`` in the sandbox and return its JSON output.

        One at a time, even when ``host_log_tail`` asks while the pump's round is still running: a managed service
        may run only one command per sandbox, and would queue or refuse a second.
        """
        async with self._exec_lock:
            result = await self._backend.exec(
                self._ref,
                ExecRequest(
                    command=self._command,
                    stdin=json.dumps({"port": self._port, **order}).encode(),
                    # Room for the wait in the sandbox, plus the backend's own overhead.
                    timeout_s=float(order.get("wait_s") or 0) + 60.0,
                ),
            )
        if result.exit_code != 0 or result.timed_out:
            detail = (result.stderr or result.stdout).strip()[-2000:]
            raise MailboxError(f"the mailbox command exited {result.exit_code}: {detail}")
        if result.stdout_truncated:
            raise MailboxError("the sandbox backend cut the mailbox command's output short")
        return json.loads(result.stdout)

    async def _round_failed(self, exc: Exception, failed_rounds: int) -> None:
        """Retry after a pause, or fail every waiting request once too many rounds in a row have failed."""
        if failed_rounds >= _MAX_FAILED_ROUNDS:
            self._fail_all(MailboxError(f"{failed_rounds} rounds to the Gym host failed; the last: {exc}"))
            return
        LOGGER.warning("a round to the Gym host failed and will be retried: %s", exc)
        await asyncio.sleep(_RETRY_BACKOFF_S)

    async def _round_succeeded(self, order: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        """Record what the round handed over and confirmed, deliver its responses, and notice a host that exited."""
        # Only now are these requests known to be in the sandbox. Until then they're resent each round, and the
        # guest ignores a request it has already seen.
        for submit in order["submit"]:
            pending = self._pending.get(submit["id"])
            if pending is not None:
                self._pending[submit["id"]] = _Pending(future=pending.future, submit=None)
        self._acks = [request_id for request_id in self._acks if request_id not in order["ack"]]

        # Checked before delivering: a forward that failed because the host died is the host's failure.
        exited = _exited_from(result.get("host") or {})

        await self._deliver(result.get("done") or {}, exited)

        if exited is not None:
            self._exited = exited
            self._fail_all(exited)

    async def _deliver(self, done: Mapping[str, Mapping[str, Any]], exited: HostExited | None) -> None:
        """Hand each finished response to the request waiting for it.

        A request stays in ``_pending`` until its result is set, so if the pump is cancelled while a large body is
        being read, ``aclose`` still finds it and fails it. A response is acknowledged, which lets the guest
        delete its files, only once its body has been read or the reads have failed for good.
        """
        for request_id, reply in done.items():
            pending = self._pending.get(request_id)
            if pending is None:
                self._acks.append(request_id)
                continue

            try:
                if exited is not None and reply.get("error"):
                    raise exited
                response = await self._response(reply)
            except Exception as exc:  # noqa: BLE001 - goes to the one request it concerns.
                outcome: MailboxResponse | Exception = exc
            else:
                outcome = response

            self._acks.append(request_id)
            del self._pending[request_id]
            # Its caller may have given up while the body was being read, which cancels the future.
            if pending.future.done():
                continue
            if isinstance(outcome, Exception):
                pending.future.set_exception(outcome)
            else:
                pending.future.set_result(outcome)

    async def _response(self, reply: Mapping[str, Any]) -> MailboxResponse:
        """Turn the guest's description of a response into a response, reading a large body from its file."""
        if reply.get("error"):
            raise HostUnreachable(str(reply.get("detail") or reply["error"]), refused=reply["error"] == "refused")

        if "body_b64" in reply:
            body = base64.b64decode(reply["body_b64"])
        else:
            body = await self._read_body(str(reply["body_path"]))
        headers = [(str(name), str(value)) for name, value in reply.get("headers") or []]
        return MailboxResponse(status=int(reply["status"]), headers=headers, body=body)

    async def _read_body(self, path: str) -> bytes:
        """Read a large response body from its file, retrying a brief failure.

        The response is finished work, such as a whole batch of rollouts, so one dropped connection shouldn't
        lose it. A sandbox that's gone isn't retried.
        """
        for attempt in range(1, _MAX_FAILED_ROUNDS + 1):
            try:
                return await self._backend.read_file(self._ref, path)
            except (SandboxLost, SandboxNotFound):
                raise
            except Exception as exc:
                if attempt == _MAX_FAILED_ROUNDS:
                    raise
                LOGGER.warning(
                    "reading a response body from the Gym host's sandbox failed and will be retried: %s", exc
                )
                await asyncio.sleep(_RETRY_BACKOFF_S)
        raise AssertionError("unreachable: the loop either returns or raises")

    def _fail_all(self, error: Exception) -> None:
        """Fail every waiting request with ``error``."""
        for pending in self._pending.values():
            if not pending.future.done():
                pending.future.set_exception(error)
        self._pending.clear()


def _exited_from(host: Mapping[str, Any]) -> HostExited | None:
    """A ``HostExited`` from the guest's report on the host's process, or None while it's alive."""
    if host.get("alive", True):
        return None
    started = " before it ever started" if not host.get("started") else ""
    return HostExited(f"the Gym host exited{started}", [str(line) for line in host.get("log_tail") or []])


def _submit_item(
    request_id: str, method: str, path: str, headers: Mapping[str, str] | None, body: bytes
) -> dict[str, Any]:
    """One request in the form the guest program reads."""
    return {
        "id": request_id,
        "method": method,
        "path": path,
        "headers": [[name, value] for name, value in (headers or {}).items() if name.lower() not in _HOP_BY_HOP],
        "body_b64": base64.b64encode(body).decode("ascii"),
    }


def error_response(exc: BaseException) -> tuple[int, dict[str, Any]]:
    """The HTTP status and JSON body the shim returns for a request it couldn't complete.

    It uses the two shapes the orchestrator already tells apart, so failures are blamed correctly. When the
    request never reached the host, it's a flat ``{"code", "message"}``, as a sandbox proxy sends. When the
    host itself exited, the environment failed, so it's the host's own nested ``{"error": {...}}``.
    """
    if isinstance(exc, HostExited):
        error: dict[str, Any] = {"code": "host_exited", "message": str(exc)}
        if exc.log_tail:
            error["host_output_tail"] = exc.log_tail
        return 502, {"error": error}

    if isinstance(exc, HostUnreachable):
        # 503 while the host is still starting, so a caller can tell "not yet" from "broken".
        return (503 if exc.refused else 502), {"code": "host_unreachable", "message": str(exc)}

    return 502, {"code": "mailbox_failed", "message": f"{type(exc).__name__}: {exc}"}


class LoopbackShim:
    """Serves the Gym host's URLs on the job's loopback, carrying each request with ``carrier``.

    The carrier is the mailbox, or anything else with its ``request``, such as a backend's port requests. The
    orchestrator and readiness checks talk HTTP to the shim exactly as they would to the host. It runs on its own
    thread, because the orchestrator makes blocking HTTP calls.
    """

    def __init__(self, carrier: HostCarrier, loop: asyncio.AbstractEventLoop) -> None:
        handler = type("_MailboxHandler", (_MailboxHandler,), {"carrier": carrier, "loop": loop})
        # Port 0: the OS picks a free port.
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="gym-host-shim", daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        """The base URL the orchestrator uses in place of the host's."""
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        """Stop serving. Blocks until the server thread ends."""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=10)


class _MailboxHandler(BaseHTTPRequestHandler):
    """Handles one HTTP request to the shim by sending it with the shim's carrier."""

    carrier: HostCarrier
    loop: asyncio.AbstractEventLoop
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - http.server's naming.
        """Carry a GET, such as ``/health``."""
        self._carry()

    def do_POST(self) -> None:  # noqa: N802 - http.server's naming.
        """Carry a POST, such as ``/rollouts/run``."""
        self._carry()

    def _carry(self) -> None:
        """Send this request with the carrier and write back the host's response, or an error."""
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        headers = {name: value for name, value in self.headers.items() if name.lower() not in _HOP_BY_HOP}

        # The carrier lives on the provider's event loop; this handler runs on a server thread.
        call = asyncio.run_coroutine_threadsafe(self.carrier.request(self.command, self.path, headers, body), self.loop)
        try:
            response = call.result()
        except Exception as exc:  # noqa: BLE001 - every failure has to reach the caller as a response.
            status, payload = error_response(exc)
            self._send(status, [("Content-Type", "application/json")], json.dumps(payload).encode())
            return

        self._send(response.status, response.headers, response.body)

    def _send(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        """Write one complete response."""
        self.send_response(status)
        for name, value in headers:
            if name.lower() not in _HOP_BY_HOP:
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's signature.
        """Log at debug level rather than to stderr."""
        LOGGER.debug("gym host shim: " + format, *args)
