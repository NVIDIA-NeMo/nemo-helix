# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The sandbox side of the Gym host mailbox. See ``mailbox.py`` for the job side.

Some sandbox backends offer only commands and file transfer, with no way to reach a port inside the sandbox.
The job then talks to the Gym host through this program, which it uploads into the sandbox and runs with
the image's own Python. Subcommands:

- ``start``: launch the Gym host in the background, with its environment read from a file that is then
  deleted. The environment holds the job's secrets, and a backend may log a command's arguments.
- ``exchange``: take new requests and acknowledgements as JSON on stdin, wait briefly for responses, and print
  the finished ones as JSON.
- ``forward``: send one request to the host on loopback and save the response as files.
- ``stop``: stop the Gym host.

All files live under a state directory. Each is written to a temporary name and then renamed, so a reader
never sees half a file.

Standard library only, and Python 3.8 or later, because it runs on whatever Python the image has.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import signal
import subprocess
import sys
import time

#: How often ``exchange`` checks for finished responses while it waits.
_POLL_S = 0.2
#: Lines of the host's log to return when it has exited, or when the job asks.
_LOG_TAIL_LINES = 80
#: How long ``stop`` waits for the host to exit before it sends the next, stronger signal.
_STOP_GRACE_S = 5.0
#: Headers that describe one HTTP connection rather than the request, so they're never passed on.
_HOP_BY_HOP = frozenset(
    {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-connection", "content-length"}
)


# --- Files ---------------------------------------------------------------------------------------------------


def _write_atomic(path: str, data: bytes, mode: int = 0o600) -> None:
    """Write ``data`` to ``path`` so that a reader sees either nothing or the whole file."""
    temporary = f"{path}.tmp.{os.getpid()}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    except BaseException:
        # A partial file still holds its blocks, which on a full disk the caller's fallback write may need.
        _remove(temporary)
        raise


def _remove(path: str) -> None:
    """Delete ``path`` if it exists."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _paths(state: str, request_id: str) -> dict[str, str]:
    """The files that make up one request and its response."""
    # The id becomes a file name, so it can't be allowed to point anywhere else.
    if not request_id or "/" in request_id or request_id.startswith("."):
        raise ValueError(f"bad request id {request_id!r}")

    requests = os.path.join(state, "requests")
    responses = os.path.join(state, "responses")
    return {
        # Exists once a ``forward`` has claimed the request, so a resent request isn't sent twice.
        "taken": os.path.join(requests, f"{request_id}.taken"),
        "request": os.path.join(requests, f"{request_id}.json"),
        "request_body": os.path.join(requests, f"{request_id}.body"),
        # Written last, so the response is complete once this file exists.
        "response": os.path.join(responses, f"{request_id}.json"),
        "response_body": os.path.join(responses, f"{request_id}.body"),
    }


def _ensure_dirs(state: str) -> None:
    """Create the request and response directories."""
    for name in ("requests", "responses"):
        os.makedirs(os.path.join(state, name), mode=0o700, exist_ok=True)


# --- The host process ----------------------------------------------------------------------------------------


def _host_pid(state: str) -> int | None:
    """The Gym host's process id, or None if it was never started."""
    try:
        with open(os.path.join(state, "host.pid")) as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def _alive(pid: int) -> bool:
    """Whether ``pid`` is still running.

    A zombie counts as exited: nothing in the sandbox may ever reap it, so it would otherwise look alive forever.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

    try:
        with open(f"/proc/{pid}/stat") as handle:
            # The state letter follows the command name in parentheses, which may itself contain spaces.
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def _log_tail(state: str) -> list[str]:
    """The last lines of the Gym host's output, with the job's secrets masked as the runtime masks its own."""
    try:
        with open(os.path.join(state, "host.log"), "rb") as handle:
            # Only the end of the file: the log can be large.
            handle.seek(0, os.SEEK_END)
            start = max(0, handle.tell() - 64 * 1024)
            handle.seek(start)
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    if start > 0:
        # The window may begin inside a secret, whose fragment no mask would match: drop the partial line.
        text = text.partition("\n")[2]

    try:
        with open(os.path.join(state, "host.mask")) as handle:
            secrets = [str(value) for value in json.load(handle)]
    except (OSError, ValueError):
        # Without the list nothing can be masked, so return nothing rather than risk a secret.
        return ["(the host's output is withheld: its secrets list couldn't be read)"]
    # Longest first, so a secret that contains another is masked whole.
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text.splitlines()[-_LOG_TAIL_LINES:]


def _host_status(state: str, with_log: bool) -> dict:
    """Whether the Gym host was started and is still running, with its output when it has exited."""
    pid = _host_pid(state)
    alive = pid is not None and _alive(pid)
    status: dict = {"started": pid is not None, "alive": alive}
    if with_log or not alive:
        status["log_tail"] = _log_tail(state)
    return status


# --- start ---------------------------------------------------------------------------------------------------


def _host_env(state: str, env_file: str, port: str) -> dict[str, str]:
    """The Gym host's environment: this process's, plus the job's from ``env_file``, which is then deleted.

    ``env_file`` is ``{"env": {...}, "mask": [...]}``. ``mask`` lists the secret values among the job's, which
    are saved privately in ``state`` so that ``_log_tail`` can mask them: the host's raw output may print them,
    and the tail leaves the sandbox in command output and error messages. The host's own environment holds the
    same values, readable by the same user, so keeping them here exposes nothing new.
    """
    with open(env_file) as handle:
        payload = json.load(handle)
    _remove(env_file)
    _write_atomic(os.path.join(state, "host.mask"), json.dumps([str(value) for value in payload["mask"]]).encode())

    env = dict(os.environ)
    env.update({str(key): str(value) for key, value in payload["env"].items()})
    env["NHX_RUNTIME_HTTP_PORT"] = port
    return env


def start(state: str, env_file: str, cwd: str, port: str, argv: list[str]) -> int:
    """Launch the Gym host in the background, and record its process id."""
    _ensure_dirs(state)
    env = _host_env(state, env_file, port)
    for directory in (cwd, env.get("HOME"), env.get("TMPDIR")):
        if directory:
            os.makedirs(directory, exist_ok=True)

    # A session of its own, so the host keeps running after this command returns.
    with open(os.path.join(state, "host.log"), "ab") as log:
        process = subprocess.Popen(
            argv,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    _write_atomic(os.path.join(state, "host.pid"), str(process.pid).encode())
    print(json.dumps({"pid": process.pid}))
    return 0


# --- exchange ------------------------------------------------------------------------------------------------


def _submit(state: str, item: dict, port: int) -> None:
    """Save one request and start a ``forward`` process to send it. A request a ``forward`` already owns is ignored.

    The job resends a request when it doesn't know whether the last exchange got through. ``forward`` claims the
    request itself (see there), so a resend that starts a second one is harmless, and an exchange interrupted
    before its ``forward`` started leaves no claim behind for the resend to trip over.
    """
    paths = _paths(state, item["id"])
    if os.path.exists(paths["taken"]):
        return

    # Saving the same request again is harmless: each file is replaced whole, with the same content.
    _write_atomic(paths["request_body"], base64.b64decode(item.get("body_b64") or ""))
    meta = {"method": item["method"], "path": item["path"], "headers": item.get("headers") or []}
    _write_atomic(paths["request"], json.dumps(meta).encode())

    # Detached, so a rollout that runs for minutes outlives this exchange.
    with open(os.path.join(state, "forward.log"), "ab") as log:
        subprocess.Popen(
            [sys.executable, "-I", os.path.abspath(__file__), "forward", state, item["id"], str(port)],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )


def _acknowledge(state: str, request_id: str) -> None:
    """Delete a request's files once the job has its response.

    Best effort: a file that can't be deleted mustn't fail the exchange, which still has other requests'
    results to return. It goes with the sandbox.

    The claim goes last, and only once the request itself is gone: a late ``forward`` that finds no claim
    must find nothing left to send, or it would run the finished request again.
    """
    paths = _paths(state, request_id)
    for name in ("response", "response_body"):
        with contextlib.suppress(OSError):
            _remove(paths[name])
    try:
        _remove(paths["request"])
        _remove(paths["request_body"])
    except OSError:
        return  # Keeps the claim, so a late forward still finds the request taken.
    with contextlib.suppress(OSError):
        _remove(paths["taken"])


def _read_response(state: str, request_id: str, inline_room: int) -> dict | None:
    """The finished response to ``request_id``, or None if it isn't ready.

    The body comes inline when it fits in ``inline_room`` bytes. Otherwise the job reads the body file itself,
    because a command's output is limited.
    """
    paths = _paths(state, request_id)
    try:
        with open(paths["response"]) as handle:
            response = json.load(handle)
    except FileNotFoundError:
        return None

    body_path = paths["response_body"]
    if not os.path.exists(body_path):
        # No body, such as forward's error response after the host's response couldn't be saved.
        response.update(body_size=0, body_b64="")
        return response

    response["body_size"] = os.path.getsize(body_path)
    if response["body_size"] <= inline_room:
        with open(body_path, "rb") as handle:
            response["body_b64"] = base64.b64encode(handle.read()).decode("ascii")
    else:
        response["body_path"] = body_path
    return response


def _wait_for_responses(
    state: str, awaited: list[str], inline_limit: int, wait_s: float, with_log: bool, done: dict
) -> dict:
    """Wait until a response is ready, the host exits, or ``wait_s`` passes, and return what's ready.

    ``done`` holds responses already known, such as requests that couldn't be handed over; any end the wait.
    """
    deadline = time.monotonic() + wait_s
    inline_room = inline_limit

    while True:
        for request_id in awaited:
            if request_id in done:
                continue
            response = _read_response(state, request_id, inline_room)
            if response is not None:
                done[request_id] = response
                if "body_b64" in response:
                    inline_room -= response["body_size"]

        host = _host_status(state, with_log)
        if done or not awaited or not host["alive"] or time.monotonic() >= deadline:
            return {"host": host, "done": done}
        time.sleep(_POLL_S)


def exchange(state: str) -> int:
    """Handle one round from the job: acknowledgements, new requests, then the responses that are ready."""
    _ensure_dirs(state)
    order = json.load(sys.stdin)

    for request_id in order.get("ack") or []:
        _acknowledge(state, request_id)

    awaited = list(order.get("wait") or [])
    failed: dict = {}
    for item in order.get("submit") or []:
        try:
            _submit(state, item, int(order["port"]))
        except Exception as exc:  # noqa: BLE001 - fails this request only, so the others still get their answers.
            failed[item["id"]] = {
                "error": "failed",
                "detail": f"couldn't hand the request to the Gym host: {type(exc).__name__}: {exc}",
            }
            continue
        awaited.append(item["id"])

    result = _wait_for_responses(
        state,
        awaited,
        inline_limit=int(order.get("inline_limit", 0)),
        wait_s=float(order.get("wait_s", 0)),
        with_log=bool(order.get("with_log")),
        done=failed,
    )
    print(json.dumps(result))
    return 0


# --- forward -------------------------------------------------------------------------------------------------


def _send_to_host(port: int, method: str, path: str, headers: dict[str, str], body: bytes) -> tuple[dict, bytes]:
    """Send one request to the Gym host and return its status and headers, and its body.

    A failure comes back as ``{"error", "detail"}`` rather than raising, so the job always gets an answer.
    ``refused`` means nothing is listening yet, which is normal while the host starts up.
    """
    # No timeout: the host limits how long a batch may run, and gives up just before the job would.
    connection = http.client.HTTPConnection("127.0.0.1", port)
    try:
        connection.request(method, path, body=body or None, headers=headers)
        reply = connection.getresponse()
        data = reply.read()
        headers_out = [[name, value] for name, value in reply.getheaders() if name.lower() not in _HOP_BY_HOP]
        return {"status": reply.status, "headers": headers_out}, data
    except ConnectionRefusedError:
        return {"error": "refused", "detail": f"nothing is listening on port {port} yet"}, b""
    except Exception as exc:  # noqa: BLE001 - every failure has to reach the job as a response.
        return {"error": "failed", "detail": f"{type(exc).__name__}: {exc}"}, b""
    finally:
        connection.close()


def forward(state: str, request_id: str, port: str) -> int:
    """Send one saved request to the Gym host, and save its response for the next ``exchange``.

    It first claims the request: creating ``taken`` fails if it already exists, so each request reaches the host
    only once even when a resend starts a second ``forward``. Only a running ``forward`` ever holds the claim.
    """
    paths = _paths(state, request_id)
    try:
        os.close(os.open(paths["taken"], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return 0
    except OSError as exc:
        # Such as a full disk. The exchange that started this process has already returned, so only a
        # response can tell the job; otherwise it would wait for this request until the host exits.
        error = {"error": "failed", "detail": f"couldn't claim the request: {exc}"}
        _write_atomic(paths["response"], json.dumps(error).encode())
        return 0

    try:
        with open(paths["request"]) as handle:
            meta = json.load(handle)
        with open(paths["request_body"], "rb") as handle:
            body = handle.read()
    except (OSError, ValueError) as exc:
        # The claim is held, so nothing else will answer: report it rather than leave the job waiting.
        response, data = {"error": "failed", "detail": f"couldn't read the saved request: {exc}"}, b""
    else:
        headers = {name: value for name, value in meta["headers"] if name.lower() not in _HOP_BY_HOP}
        response, data = _send_to_host(int(port), meta["method"], meta["path"], headers, body)

    try:
        # The body first: the response file marks the response as complete.
        _write_atomic(paths["response_body"], data)
        _write_atomic(paths["response"], json.dumps(response).encode())
    except OSError as exc:
        # Without a response the job would wait for this request until the host exits. A short error usually
        # still fits where the full response didn't, such as on a nearly full disk.
        _remove(paths["response_body"])
        error = {"error": "failed", "detail": f"couldn't save the Gym host's response: {exc}"}
        _write_atomic(paths["response"], json.dumps(error).encode())

    _remove(paths["request"])
    _remove(paths["request_body"])
    return 0


# --- stop ----------------------------------------------------------------------------------------------------


def stop(state: str) -> int:
    """Stop the Gym host and everything it started: SIGTERM, a grace period for the host to exit, then SIGKILL."""
    pid = _host_pid(state)
    if pid is None:
        return 0

    # The host leads its own session, so signalling its group reaches its children too.
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return 0

    deadline = time.monotonic() + _STOP_GRACE_S
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.1)

    # Even once the host has exited, a child that ignored SIGTERM may still be running in its group.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)
    return 0


def main(argv: list[str]) -> int:
    """Run one subcommand."""
    command, rest = argv[0], argv[1:]
    if command == "start":
        if rest[4:5] != ["--"] or len(rest) < 6:
            raise SystemExit("usage: start STATE ENV_FILE CWD PORT -- COMMAND...")
        state, env_file, cwd, port = rest[:4]
        return start(state, env_file, cwd, port, rest[5:])
    if command == "exchange":
        return exchange(rest[0])
    if command == "forward":
        return forward(*rest[:3])
    if command == "stop":
        return stop(rest[0])
    raise SystemExit(f"unknown command {command!r}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
