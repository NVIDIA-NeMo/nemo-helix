# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The conformance suite, which checks a live backend against what the ``SandboxBackend`` docstrings promise.

It runs against the local backend in CI, and each real backend's tests run it against that backend,
so a new backend, or a new release of an existing one, is checked the same way. A case that doesn't
apply to a backend is skipped based on its ``Capabilities``, never on which backend it is.

Cases share one sandbox where they can, because creating sandboxes is what makes the suite slow on a
real cluster. Each case works in its own scratch directory inside the sandbox's default working
directory, which every backend must make writable. The cases that run helper containers share one
more sandbox, made from the suite's spec with helpers added, and need an image to run them from.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import shlex
import tarfile
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from nhx_sandbox.core.backend import (
    EgressControl,
    ExecRequest,
    ExecResult,
    HelperService,
    PlatformEgress,
    PortConnection,
    PortConnector,
    SandboxBackend,
    SandboxPhase,
    SandboxRef,
    SandboxServices,
    SandboxSpec,
    ServiceAccess,
    ServiceVolumeMount,
    WorkloadNeeds,
    WorkloadUser,
)
from nhx_sandbox.core.errors import (
    PortRefused,
    RevisionConflict,
    SandboxLost,
    SandboxNotFound,
    UnsupportedOperation,
)
from nhx_sandbox.egress import EgressPolicy, EgressRule
from pydantic import BaseModel, ConfigDict, Field

__all__ = ["CaseResult", "EgressProbe", "run_suite"]

Outcome = Literal["passed", "failed", "skipped"]


class EgressProbe(BaseModel):
    """How to check that a backend enforces egress. Without one, the suite skips those checks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed_host: str = Field(description="A host the sandbox can reach once it's allowed, such as `pypi.org`.")
    denied_host: str = Field(description="A host the sandbox must not reach while it isn't listed.")
    internal_targets: tuple[str, ...] = Field(
        default=("169.254.169.254:80", "kubernetes.default.svc:443"),
        description=(
            "`host:port` addresses no sandbox should reach under a deny policy: the cloud metadata service and "
            "the Kubernetes API by default, the usual first stops for code trying to get out of a sandbox."
        ),
    )
    fetch: str = Field(
        default=(
            'python3 -c "import sys, urllib.error, urllib.request\n'
            "try: urllib.request.urlopen(sys.argv[1], timeout=10)\n"
            'except urllib.error.HTTPError: pass" {url}'
        ),
        description=(
            "A shell command that exits 0 only if `{url}` answered, with any HTTP status: a 404 from the site "
            "still means the sandbox reached it. It must run on the suite's image; the default uses Python, "
            "which the default image has."
        ),
    )
    connect: str = Field(
        default=(
            "python3 -c \"import socket, sys; host, _, port = sys.argv[1].rpartition(':'); "
            'socket.create_connection((host, int(port)), timeout=5)" {target}'
        ),
        description=(
            "A shell command that exits 0 only if a TCP connection to `{target}` opened. It connects directly, "
            "so a backend that silently redirects every connection to a proxy needs its own."
        ),
    )


class CaseResult(BaseModel):
    """One case's outcome, and what it saw if it didn't pass."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(description="The case's name.")
    outcome: Outcome = Field(description="Whether the case passed, failed or was skipped.")
    detail: str = Field(default="", description="What the case saw when it didn't pass, or why it was skipped.")
    seconds: float = Field(default=0.0, description="How long the case took.")


class _Skip(Exception):
    """Raised by a case that doesn't apply to the backend being tested."""


@dataclass
class _Context:
    """What every case works with: the backend, the suite's shared sandbox, and sandboxes to clean up."""

    backend: SandboxBackend
    ref: SandboxRef
    spec: SandboxSpec
    scratch: str
    egress: EgressProbe | None
    service_image: str | None = None
    extra_refs: list[SandboxRef] = field(default_factory=list)
    # The sandbox with helpers that the service cases share, or why it couldn't be created, once a case asked.
    services_ref: SandboxRef | None = None
    services_error: Exception | None = None

    async def sh(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_s: float | None = None,
        user: str | int | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        request = ExecRequest(command=command, cwd=cwd, env=env or {}, timeout_s=timeout_s, user=user, stdin=stdin)
        return await self.backend.exec(self.ref, request)

    def path(self, name: str) -> str:
        return f"{self.scratch}/{name}"


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


async def _exec_basics(ctx: _Context) -> None:
    result = await ctx.sh("echo out; echo err >&2; exit 7")
    _expect(result.exit_code == 7, f"exit code {result.exit_code}, wanted 7")
    _expect(result.stdout.strip() == "out", f"stdout {result.stdout!r}")
    _expect(result.stderr.strip() == "err", f"stderr {result.stderr!r}")
    _expect(not result.timed_out, "reported a timeout")


async def _exec_env_and_cwd(ctx: _Context) -> None:
    result = await ctx.sh(
        'printf "%s|%s|%s" "$CONFORMANCE_SPEC" "$CONFORMANCE_CALL" "$(pwd)"',
        cwd=ctx.scratch,
        env={"CONFORMANCE_CALL": "call"},
    )
    _expect(result.stdout == f"spec|call|{ctx.scratch}", f"got {result.stdout!r}")
    overridden = await ctx.sh('printf %s "$CONFORMANCE_SPEC"', env={"CONFORMANCE_SPEC": "call wins"})
    _expect(overridden.stdout == "call wins", f"call env didn't override spec env: {overridden.stdout!r}")


async def _exec_stdin(ctx: _Context) -> None:
    payload = b"line one\nline two\n"
    result = await ctx.sh("wc -l", stdin=payload)
    _expect(result.stdout.strip() == "2", f"wc -l saw {result.stdout!r}")


async def _exec_timeout_kills(ctx: _Context) -> None:
    """A timeout kills the command and anything it started in the background, not just the shell."""
    late, child = ctx.path("late"), ctx.path("child")
    started = time.monotonic()
    result = await ctx.sh(f"(sleep 3; touch {shlex.quote(child)}) & sleep 4; touch {shlex.quote(late)}", timeout_s=1)
    elapsed = time.monotonic() - started
    _expect(result.timed_out, f"not reported as timed out (exit {result.exit_code})")
    _expect(elapsed < 30, f"took {elapsed:.0f}s to return")
    await asyncio.sleep(6)
    survivors = await ctx.sh(
        f'for f in {shlex.quote(late)} {shlex.quote(child)}; do [ -e "$f" ] && echo "$f"; done; true'
    )
    _expect(
        not survivors.stdout.strip(), f"processes kept running after the timeout and wrote {survivors.stdout.split()}"
    )
    after = await ctx.sh("echo ok")
    _expect(after.stdout.strip() == "ok", "the sandbox wasn't usable after a command timed out")


async def _exec_cancel_stops_command(ctx: _Context) -> None:
    """Cancelling ``exec`` stops the command, so it can't change the sandbox after the caller gave up on it.

    A backend that can't stop it may instead mark the sandbox unusable, so this case runs after every
    other case that uses the suite's sandbox.
    """
    marker = ctx.path("cancelled")
    call = asyncio.create_task(ctx.sh(f"sleep 4; touch {shlex.quote(marker)}"))
    await asyncio.sleep(1)
    call.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await call
    await asyncio.sleep(6)
    try:
        check = await ctx.sh(f"test -e {shlex.quote(marker)}")
    except SandboxLost:
        return
    _expect(check.exit_code != 0, "the command kept running after its call was cancelled")


async def _file_round_trip(ctx: _Context) -> None:
    data = bytes(range(256)) * 64
    path = ctx.path("nested/dir/blob.bin")
    await ctx.backend.write_file(ctx.ref, path, data, mode=0o750)
    _expect(await ctx.backend.read_file(ctx.ref, path) == data, "bytes changed in the round trip")
    # find -perm with a bare mode matches it exactly, on GNU and BSD alike; stat's flags differ between them.
    mode = await ctx.sh(f"find {shlex.quote(path)} -perm 750")
    _expect(
        mode.stdout.strip() == path, f"mode isn't 750: {(await ctx.sh(f'ls -l {shlex.quote(path)}')).stdout.strip()}"
    )


async def _large_file_round_trip(ctx: _Context) -> None:
    """A file several times a gateway's message cap (OpenShell's is 1 MiB) must still arrive whole."""
    data = hashlib.sha256(b"nhx").digest() * (3 * 1024 * 1024 // 32 + 7)
    path = ctx.path("large.bin")
    await ctx.backend.write_file(ctx.ref, path, data)
    back = await ctx.backend.read_file(ctx.ref, path)
    _expect(len(back) == len(data) and back == data, f"wrote {len(data)} bytes, read back {len(back)}")
    size = await ctx.sh(f"wc -c < {shlex.quote(path)}")
    _expect(size.stdout.strip() == str(len(data)), f"the sandbox holds {size.stdout.strip()} bytes")


def _sample_archive() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:

        def add(name: str, kind: bytes, *, data: bytes = b"", mode: int = 0o644, target: str = "") -> None:
            info = tarfile.TarInfo(name)
            info.type, info.mode = kind, mode
            if kind == tarfile.SYMTYPE:
                info.linkname = target
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data) if data else None)

        add("bin", tarfile.DIRTYPE, mode=0o755)
        add("bin/run.sh", tarfile.REGTYPE, data=b"#!/bin/sh\necho ok\n", mode=0o755)
        add("empty", tarfile.DIRTYPE, mode=0o755)
        add("data.txt", tarfile.REGTYPE, data=b"hello\n")
        add("link", tarfile.SYMTYPE, target="bin/run.sh", mode=0o777)
    return buffer.getvalue()


def _members(archive: bytes) -> dict[str, tuple[str, int, bytes | str]]:
    found: dict[str, tuple[str, int, bytes | str]] = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar.getmembers():
            name = member.name.removeprefix("./")
            if name in ("", "."):
                continue
            if member.issym():
                found[name] = ("link", 0, member.linkname)
            elif member.isdir():
                found[name] = ("dir", member.mode & 0o777, b"")
            else:
                handle = tar.extractfile(member)
                found[name] = ("file", member.mode & 0o777, handle.read() if handle else b"")
    return found


async def _dir_round_trip(ctx: _Context) -> None:
    target = ctx.path("tree")
    archive = _sample_archive()
    await ctx.backend.upload_archive(ctx.ref, target, archive)
    run = await ctx.sh(shlex.quote(f"{target}/link"))
    _expect(run.stdout.strip() == "ok", f"the uploaded script didn't run: {run.stdout!r} {run.stderr!r}")
    sent, got = _members(archive), _members(await ctx.backend.download_archive(ctx.ref, target))
    _expect(sent == got, f"tree changed in the round trip: sent {sorted(sent)} got {sorted(got)}")

    async def chunks(size: int = 64) -> AsyncIterator[bytes]:
        for start in range(0, len(archive), size):
            yield archive[start : start + size]

    chunked = ctx.path("tree-chunked")
    await ctx.backend.upload_archive(ctx.ref, chunked, chunks())
    got = _members(await ctx.backend.download_archive(ctx.ref, chunked))
    _expect(sent == got, f"tree changed when uploaded in chunks: sent {sorted(sent)} got {sorted(got)}")


async def _refuses_unknown_users(ctx: _Context) -> None:
    caps = ctx.backend.capabilities
    if caps.exec_as_root and caps.exec_as_other_users:
        raise _Skip("the backend can run commands as any user")
    for user, allowed in ((0, caps.exec_as_root), (54321, caps.exec_as_other_users)):
        if allowed:
            continue
        try:
            await ctx.sh("id -u", user=user)
        except UnsupportedOperation:
            continue
        raise AssertionError(f"running as {user} wasn't refused")


async def _workload_user(ctx: _Context) -> None:
    caps = ctx.backend.capabilities
    if caps.workload_user is WorkloadUser.IMAGE:
        raise _Skip("the image's USER decides, so there is nothing backend-wide to check")
    uid = (await ctx.sh("id -u")).stdout.strip()
    if caps.workload_user is WorkloadUser.FIXED:
        _expect(uid == str(caps.fixed_uid), f"ran as uid {uid}, wanted {caps.fixed_uid}")
    else:
        _expect(uid.isdigit() and uid != "0", f"ran as uid {uid!r}, wanted an assigned non-root uid")


async def _check_and_refusals(ctx: _Context) -> None:
    """``check`` accepts the suite's own spec, reports what the backend can't do, and ``create`` refuses it."""
    caps = ctx.backend.capabilities
    fits = await ctx.backend.check(ctx.spec)
    _expect(fits == [], f"check refused the spec the suite runs on: {fits}")
    if not caps.exec_as_root:
        root = await ctx.backend.check(ctx.spec, WorkloadNeeds(runs_as_root=True))
        _expect(bool(root), "check accepted a task that runs as root on a backend that never runs as root")
    # Whichever kind of egress the backend can't honour: a per-sandbox backend can't take the platform's
    # rules on trust, and a backend without per-sandbox egress can't apply a policy.
    egress = PlatformEgress(reason="conformance") if caps.egress_per_sandbox else EgressPolicy()
    mismatched = ctx.spec.model_copy(update={"name_hint": "conf-refuse", "egress": egress})
    _expect(bool(await ctx.backend.check(mismatched)), f"check accepted {type(egress).__name__} egress")
    try:
        ref = await ctx.backend.create(mismatched)
    except UnsupportedOperation:
        return
    ctx.extra_refs.append(ref)
    raise AssertionError(f"create accepted {type(egress).__name__} egress that check refused")


async def _get_and_list(ctx: _Context) -> None:
    info = await ctx.backend.get(ctx.ref)
    _expect(info.ref.id == ctx.ref.id, "get returned another sandbox")
    run_label = dict(ctx.spec.labels)
    listed = await ctx.backend.list_sandboxes(run_label)
    _expect(any(item.ref.id == ctx.ref.id for item in listed), f"list({run_label}) didn't include the sandbox")
    other = await ctx.backend.list_sandboxes({**run_label, "nhx-conformance-absent": "1"})
    _expect(not any(item.ref.id == ctx.ref.id for item in other), "list matched on a label the sandbox lacks")


async def _egress_denied_by_default(ctx: _Context) -> None:
    """The suite's own sandbox reaches nothing its egress policy doesn't list, internal addresses included."""
    if ctx.egress is None:
        raise _Skip("no egress probe was given")
    if not isinstance(ctx.spec.egress, EgressPolicy):
        raise _Skip("the sandbox runs under the platform's network rules, which the suite can't know")
    allowed = {rule.target for rule in ctx.spec.egress.rules if rule.action == "allow"}
    if ctx.egress.denied_host in allowed:
        raise _Skip(f"the spec's egress policy allows {ctx.egress.denied_host}")
    denied = await ctx.sh(ctx.egress.fetch.format(url=f"https://{ctx.egress.denied_host}/"), timeout_s=60)
    _expect(denied.exit_code != 0, f"{ctx.egress.denied_host} was reachable though the policy doesn't list it")
    for target in ctx.egress.internal_targets:
        reached = await ctx.sh(ctx.egress.connect.format(target=target), timeout_s=60)
        _expect(reached.exit_code != 0, f"the sandbox opened a connection to {target}")


async def _egress_live_update(ctx: _Context) -> None:
    if not isinstance(ctx.backend, EgressControl) or not ctx.backend.capabilities.egress_live_update:
        raise _Skip("the backend can't change egress while a sandbox runs")
    control: EgressControl = ctx.backend
    before = await control.get_egress(ctx.ref)
    allow = (
        EgressPolicy(rules=(EgressRule(target=ctx.egress.allowed_host),))
        if ctx.egress
        else EgressPolicy(rules=(EgressRule(target="example.org"),))
    )
    applied = await control.set_egress(ctx.ref, allow, expected_revision=before.revision)
    _expect(applied.revision != before.revision, "the revision didn't change")
    try:
        await control.set_egress(ctx.ref, EgressPolicy(), expected_revision=before.revision)
    except RevisionConflict:
        pass
    else:
        raise AssertionError("a stale expected_revision was accepted")
    if ctx.egress is None:
        return
    fetch = ctx.egress.fetch
    allowed = await ctx.sh(fetch.format(url=f"https://{ctx.egress.allowed_host}/"), timeout_s=60)
    _expect(allowed.exit_code == 0, f"allowed host unreachable: {allowed.stderr[-300:]}")
    denied = await ctx.sh(fetch.format(url=f"https://{ctx.egress.denied_host}/"), timeout_s=60)
    _expect(denied.exit_code != 0, "an unlisted host was reachable")
    current = await control.get_egress(ctx.ref)
    await control.set_egress(ctx.ref, EgressPolicy(), expected_revision=current.revision)
    after = await ctx.sh(fetch.format(url=f"https://{ctx.egress.allowed_host}/"), timeout_s=60)
    _expect(after.exit_code != 0, "a revoked host was still reachable")


#: Prints a port nothing in the sandbox listens on, for the port case.
_FREE_PORT = "python3 -c \"import socket; s = socket.socket(); s.bind(('127.0.0.1', 0)); print(s.getsockname()[1])\""
#: Echoes one connection's bytes back, then exits. It gives up after a minute, so it never outlives the suite.
_ECHO_SERVER = """
import socket, sys
server = socket.create_server(("127.0.0.1", int(sys.argv[1])))
server.settimeout(60)
connection, _ = server.accept()
connection.settimeout(60)
while data := connection.recv(65536):
    connection.sendall(data)
"""


async def _port_connections(ctx: _Context) -> None:
    """A port nothing listens on is refused, and a connection carries bytes both ways unchanged."""
    if not isinstance(ctx.backend, PortConnector) or not ctx.backend.capabilities.port_connections:
        raise _Skip("the backend can't connect to ports inside a sandbox")
    connector: PortConnector = ctx.backend

    # A port that's free inside the sandbox, so the refusal below is real.
    found = await ctx.sh(_FREE_PORT)
    _expect(found.exit_code == 0, f"couldn't find a free port: {found.stderr[-300:]}")
    port = int(found.stdout.strip())

    # Nothing listens yet, so the backend must say so with the retryable PortRefused.
    try:
        await (await connector.connect_port(ctx.ref, port)).aclose()
    except PortRefused:
        pass
    else:
        raise AssertionError(f"port {port} accepted a connection with nothing listening on it")

    # Then an echo server on that port, and a round trip through it.
    started = await ctx.sh(f"nohup python3 -c {shlex.quote(_ECHO_SERVER)} {port} >/dev/null 2>&1 &")
    _expect(started.exit_code == 0, f"couldn't start the echo server: {started.stderr[-300:]}")
    connection = await _connect_when_listening(connector, ctx.ref, port)
    # Several times the 16 KiB a backend may carry in one message, with every byte value.
    payload = bytes(range(256)) * 1024
    # Written while reading, since the echo would stall once both directions' buffers are full.
    writing = asyncio.ensure_future(connection.write(payload))
    received = bytearray()
    try:
        while len(received) < len(payload):
            chunk = await asyncio.wait_for(connection.read(), timeout=30)
            if not chunk:
                break
            received += chunk
        await writing
    finally:
        writing.cancel()
        await connection.aclose()
    _expect(bytes(received) == payload, f"{len(payload)} bytes sent, {len(received)} came back different")


async def _connect_when_listening(connector: PortConnector, ref: SandboxRef, port: int) -> PortConnection:
    """Connect to ``port`` once the server just started there listens, retrying refusals for up to 30 seconds."""
    deadline = time.monotonic() + 30
    while True:
        try:
            return await connector.connect_port(ref, port)
        except PortRefused:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.5)


# The helpers of the sandbox the service cases share, all run from the suite's ``service_image``:
#
# * ``conf-init`` (``run_once``) leaves a marker in a volume main shares, in one main mounts read-only, and in a
#   writable path of its own;
# * ``conf-web`` (``sidecar``) serves the shared volume over HTTP, has a readiness check, a volume of its own and
#   the same writable path;
# * ``conf-after`` (``after_main``) leaves a marker in the shared volume once it starts, then stays up.
#
# Main also gets a variable through ``main_env``.
_SHARED_VOLUME, _SHARED_PATH = "conf-shared", "/conf-shared"
_READ_ONLY_VOLUME, _READ_ONLY_PATH = "conf-ro", "/conf-ro"
_WEB_VOLUME, _WEB_PATH = "conf-out", "/conf-out"
_WRITABLE_PATH = "/conf-written"
_INIT, _WEB, _AFTER, _WEB_PORT = "conf-init", "conf-web", "conf-after", 18080
_MAIN_ENV = {"CONFORMANCE_MAIN_ENV": "from-main-env"}
# How long an ``after_main`` helper may take to start, since nothing waits for it.
_AFTER_MAIN_WAIT_S = 60


def _services(image: str) -> SandboxServices:
    """The helpers described above."""
    shared = ServiceVolumeMount(volume=_SHARED_VOLUME, path=_SHARED_PATH)
    read_only = ServiceVolumeMount(volume=_READ_ONLY_VOLUME, path=_READ_ONLY_PATH)
    init = HelperService(
        name=_INIT,
        image=image,
        role="run_once",
        command=[
            "sh",
            "-c",
            f"echo ready > {_SHARED_PATH}/run-once && echo ready > {_READ_ONLY_PATH}/marker"
            f" && echo ready > {_WRITABLE_PATH}/marker",
        ],
        volume_mounts=[shared, read_only],
        writable_paths=(_WRITABLE_PATH,),
    )
    web = HelperService(
        name=_WEB,
        image=image,
        command=["python3", "-m", "http.server", str(_WEB_PORT), "--directory", _SHARED_PATH],
        ports=[_WEB_PORT],
        readiness=["python3", "-c", f"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{_WEB_PORT}/')"],
        volume_mounts=[shared, ServiceVolumeMount(volume=_WEB_VOLUME, path=_WEB_PATH)],
        writable_paths=(_WRITABLE_PATH,),
    )
    after = HelperService(
        name=_AFTER,
        image=image,
        role="after_main",
        command=["sh", "-c", f"echo started > {_SHARED_PATH}/after-main && exec sleep 3600"],
        volume_mounts=[shared],
    )
    return SandboxServices(
        volumes=[_SHARED_VOLUME, _READ_ONLY_VOLUME, _WEB_VOLUME],
        services=[init, web, after],
        main_env=_MAIN_ENV,
        main_volume_mounts=[shared, read_only.model_copy(update={"read_only": True})],
    )


#: Prints what a URL serves, failing on anything but a 2xx answer.
_GET = 'python3 -c "import sys, urllib.request; print(urllib.request.urlopen(sys.argv[1], timeout=10).read().decode())"'


async def _services_sandbox(ctx: _Context) -> SandboxRef:
    """The sandbox with helpers, created by the first service case that asks and shared by the rest.

    A creation that failed fails every case that needs it, with the same reason, rather than being tried again:
    each try is a slow create that would most likely fail the same way.
    """
    if not ctx.backend.capabilities.multi_container:
        raise _Skip("the backend runs one container per sandbox")
    if ctx.service_image is None:
        raise _Skip("no service_image was given to run helper containers from")
    if ctx.services_error is not None:
        raise AssertionError(f"the sandbox with helpers couldn't be created: {ctx.services_error}")

    if ctx.services_ref is None:
        spec = ctx.spec.model_copy(
            update={
                "name_hint": "conf-svc",
                "labels": {**ctx.spec.labels, "nhx-conformance-case": "services"},
                "services": _services(ctx.service_image),
            }
        )
        try:
            ctx.services_ref = await ctx.backend.create(spec)
        except Exception as exc:
            ctx.services_error = exc
            raise
        ctx.extra_refs.append(ctx.services_ref)
    return ctx.services_ref


def _service_access(ctx: _Context) -> ServiceAccess:
    """The backend as ``ServiceAccess``, or skip the case on a backend that can't reach into helpers."""
    if not isinstance(ctx.backend, ServiceAccess) or not ctx.backend.capabilities.service_access:
        raise _Skip("the backend can't reach into helper containers")
    return ctx.backend


async def _main_exec(ctx: _Context, ref: SandboxRef, command: str) -> ExecResult:
    """Run ``command`` in the main container of ``ref``, which isn't the suite's own sandbox."""
    return await ctx.backend.exec(ref, ExecRequest(command=command, timeout_s=60))


async def _service_reachable_by_name(ctx: _Context) -> None:
    """A sidecar with a readiness check is reachable from main by its name as soon as ``create`` returns."""
    ref = await _services_sandbox(ctx)
    url = f"http://{_WEB}:{_WEB_PORT}/"
    first = await _main_exec(ctx, ref, f"{_GET} {url}")
    if first.exit_code == 0:
        return

    # Tell a helper that's unreachable from one that wasn't ready when main started.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        await asyncio.sleep(2)
        if (await _main_exec(ctx, ref, f"{_GET} {url}")).exit_code == 0:
            raise AssertionError(f"{url} answered only after main started, though the helper has a readiness check")
    raise AssertionError(f"main couldn't reach {url}: {first.stderr.strip()[-300:]}")


async def _service_run_once_before_main(ctx: _Context) -> None:
    """A ``run_once`` helper has finished before main starts, so what it wrote is there for main's commands."""
    ref = await _services_sandbox(ctx)
    marker = await _main_exec(ctx, ref, f"cat {_SHARED_PATH}/run-once")
    _expect(marker.stdout.strip() == "ready", f"main didn't see the run_once helper's marker: {marker.stderr.strip()}")


async def _service_after_main_starts(ctx: _Context) -> None:
    """An ``after_main`` helper starts beside main: nothing waits for it, so its marker may take a moment."""
    ref = await _services_sandbox(ctx)
    deadline = time.monotonic() + _AFTER_MAIN_WAIT_S
    while True:
        marker = await _main_exec(ctx, ref, f"cat {_SHARED_PATH}/after-main")
        if marker.stdout.strip() == "started":
            return
        if time.monotonic() > deadline:
            raise AssertionError(f"the after_main helper never started: {marker.stderr.strip()}")
        await asyncio.sleep(2)


async def _service_shared_volume(ctx: _Context) -> None:
    """A file main writes into a shared volume is what a helper sees there."""
    ref = await _services_sandbox(ctx)
    name, content = f"from-main-{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
    wrote = await _main_exec(ctx, ref, f"printf %s {content} > {_SHARED_PATH}/{name}")
    _expect(wrote.exit_code == 0, f"main couldn't write the shared volume: {wrote.stderr.strip()}")

    if isinstance(ctx.backend, ServiceAccess) and ctx.backend.capabilities.service_access:
        seen = await ctx.backend.service_exec(ref, _WEB, ExecRequest(command=f"cat {_SHARED_PATH}/{name}"))
        _expect(seen.stdout == content, f"the helper read {seen.stdout!r} ({seen.stderr.strip()}), wanted {content!r}")
        return

    # Without access to the helper, ask its server, which serves the volume.
    seen = await _main_exec(ctx, ref, f"{_GET} http://{_WEB}:{_WEB_PORT}/{name}")
    _expect(seen.stdout.strip() == content, f"the helper served {seen.stdout!r} ({seen.stderr.strip()[-300:]})")


async def _service_main_env(ctx: _Context) -> None:
    """``main_env`` reaches every command in the main container."""
    ref = await _services_sandbox(ctx)
    [(name, value)] = _MAIN_ENV.items()
    result = await _main_exec(ctx, ref, f'printf %s "${name}"')
    _expect(result.stdout == value, f"main saw {name}={result.stdout!r}, wanted {value!r}")


async def _service_read_only_volume(ctx: _Context) -> None:
    """A volume main mounts ``read_only`` shows what a helper wrote into it, and refuses main's writes."""
    ref = await _services_sandbox(ctx)
    marker = await _main_exec(ctx, ref, f"cat {_READ_ONLY_PATH}/marker")
    _expect(marker.stdout.strip() == "ready", f"main didn't see the helper's marker: {marker.stderr.strip()}")
    wrote = await _main_exec(ctx, ref, f"touch {_READ_ONLY_PATH}/from-main-{uuid.uuid4().hex[:8]}")
    _expect(wrote.exit_code != 0, f"main wrote into {_READ_ONLY_PATH}, which it mounts read-only")


async def _service_exec(ctx: _Context) -> None:
    """A command in a helper returns its exit code and output, as one in the main container does."""
    access = _service_access(ctx)
    ref = await _services_sandbox(ctx)
    result = await access.service_exec(ref, _WEB, ExecRequest(command="echo out; echo err >&2; exit 3"))
    _expect(result.exit_code == 3, f"exit code {result.exit_code}, wanted 3")
    _expect(result.stdout.strip() == "out", f"stdout {result.stdout!r}")
    _expect(result.stderr.strip() == "err", f"stderr {result.stderr!r}")


async def _service_read_file(ctx: _Context) -> None:
    """A file a helper wrote into a volume of its own reads back unchanged."""
    access = _service_access(ctx)
    ref = await _services_sandbox(ctx)
    path, content = f"{_WEB_PATH}/artifact-{uuid.uuid4().hex[:8]}.txt", uuid.uuid4().hex
    wrote = await access.service_exec(ref, _WEB, ExecRequest(command=f"printf %s {content} > {path}"))
    _expect(wrote.exit_code == 0, f"the helper couldn't write {path}: {wrote.stderr.strip()}")
    data = await access.service_read_file(ref, _WEB, path)
    _expect(data == content.encode(), f"read {data!r}, wanted {content!r}")


async def _service_writable_path(ctx: _Context) -> None:
    """A helper can write into its ``writable_paths``, and with ``ServiceAccess`` the caller reads it back.

    The ``run_once`` helper's command writes there and must exit 0, so a sandbox that was created at all already
    shows it could; with ``ServiceAccess``, the sidecar writes a file there and the caller reads it.
    """
    ref = await _services_sandbox(ctx)
    if not isinstance(ctx.backend, ServiceAccess) or not ctx.backend.capabilities.service_access:
        return

    path, content = f"{_WRITABLE_PATH}/written-{uuid.uuid4().hex[:8]}.txt", uuid.uuid4().hex
    wrote = await ctx.backend.service_exec(ref, _WEB, ExecRequest(command=f"printf %s {content} > {path}"))
    _expect(wrote.exit_code == 0, f"the helper couldn't write its writable path {path}: {wrote.stderr.strip()}")
    data = await ctx.backend.service_read_file(ref, _WEB, path)
    _expect(data == content.encode(), f"read {data!r}, wanted {content!r}")


async def _check_refuses_services(ctx: _Context) -> None:
    """A backend that runs one container per sandbox refuses helpers in ``check`` and ``create``, never drops them."""
    if ctx.backend.capabilities.multi_container:
        raise _Skip("the backend runs helper containers")
    helper = HelperService(name="conf-helper", image=ctx.service_image or ctx.spec.image)
    spec = ctx.spec.model_copy(update={"name_hint": "conf-svc-refuse", "services": SandboxServices(services=[helper])})
    _expect(bool(await ctx.backend.check(spec)), "check accepted a spec with helper containers")
    try:
        ref = await ctx.backend.create(spec)
    except UnsupportedOperation:
        return
    ctx.extra_refs.append(ref)
    raise AssertionError("create accepted a spec with helper containers that check refused")


async def _delete_is_idempotent(ctx: _Context) -> None:
    spec = ctx.spec.model_copy(
        update={"name_hint": "conf-del", "labels": {**ctx.spec.labels, "nhx-conformance-case": "delete"}}
    )
    ref = await ctx.backend.create(spec)
    ctx.extra_refs.append(ref)
    await ctx.backend.delete(ref)
    await ctx.backend.delete(ref)
    try:
        info = await ctx.backend.get(ref)
    except SandboxNotFound:
        return
    _expect(info.phase is SandboxPhase.STOPPED, f"a deleted sandbox reports {info.phase.value}, not stopped")


Case = Callable[[_Context], Awaitable[None]]

CASES: tuple[tuple[str, Case], ...] = (
    ("exec_basics", _exec_basics),
    ("exec_env_and_cwd", _exec_env_and_cwd),
    ("exec_stdin", _exec_stdin),
    ("exec_timeout_kills", _exec_timeout_kills),
    ("file_round_trip", _file_round_trip),
    ("large_file_round_trip", _large_file_round_trip),
    ("dir_round_trip", _dir_round_trip),
    ("refuses_unknown_users", _refuses_unknown_users),
    ("workload_user", _workload_user),
    ("check_and_refusals", _check_and_refusals),
    ("get_and_list", _get_and_list),
    ("egress_denied_by_default", _egress_denied_by_default),
    ("egress_live_update", _egress_live_update),
    ("port_connections", _port_connections),
    ("service_reachable_by_name", _service_reachable_by_name),
    ("service_run_once_before_main", _service_run_once_before_main),
    ("service_after_main_starts", _service_after_main_starts),
    ("service_shared_volume", _service_shared_volume),
    ("service_main_env", _service_main_env),
    ("service_read_only_volume", _service_read_only_volume),
    ("service_exec", _service_exec),
    ("service_read_file", _service_read_file),
    ("service_writable_path", _service_writable_path),
    ("check_refuses_services", _check_refuses_services),
    ("exec_cancel_stops_command", _exec_cancel_stops_command),
    ("delete_is_idempotent", _delete_is_idempotent),
)


async def run_suite(
    backend: SandboxBackend,
    spec: SandboxSpec,
    *,
    egress: EgressProbe | None = None,
    only: frozenset[str] | None = None,
    service_image: str | None = None,
) -> list[CaseResult]:
    """Run every case against ``backend`` and return the outcomes. A failed case is a result, not an exception.

    Args:
        backend: The backend to test.
        spec: The sandbox to create. Its labels must be unique to this run, because ``get_and_list``
            lists by them. ``CONFORMANCE_SPEC=spec`` is added to its env.
        egress: How to check that egress is enforced. With ``None``, the suite only checks that egress
            can be changed and read back.
        only: Run just these cases.
        service_image: The image to run helper containers from, on a backend with ``multi_container``. It needs
            ``sh``, ``sleep`` and ``python3``, which runs a helper's server and readiness check; the spec's own
            image needs ``python3`` too, to reach that server. With ``None``, the cases that run helpers are
            skipped.
    """
    spec = spec.model_copy(update={"env": {**spec.env, "CONFORMANCE_SPEC": "spec"}})
    ref = await backend.create(spec)
    results: list[CaseResult] = []
    ctx: _Context | None = None
    try:
        home = await backend.exec(ref, ExecRequest(command="pwd"))
        scratch = f"{home.stdout.strip().rstrip('/')}/conformance-{uuid.uuid4().hex[:8]}"
        await backend.exec(ref, ExecRequest(command=f"mkdir -p {shlex.quote(scratch)}"))
        ctx = _Context(backend=backend, ref=ref, spec=spec, scratch=scratch, egress=egress, service_image=service_image)
        for name, case in CASES:
            if only is not None and name not in only:
                continue
            started = time.monotonic()
            try:
                await case(ctx)
                outcome, detail = "passed", ""
            except _Skip as skip:
                outcome, detail = "skipped", str(skip)
            except Exception as exc:  # noqa: BLE001 - a failed case is a result, not a crash
                outcome, detail = "failed", f"{type(exc).__name__}: {exc}"
            results.append(
                CaseResult(name=name, outcome=outcome, detail=detail, seconds=round(time.monotonic() - started, 1))
            )
    finally:
        # Try every delete even if one fails, and report failures alongside the cases instead of losing them.
        failures: list[str] = []
        for sandbox in [*(ctx.extra_refs if ctx else ()), ref]:
            try:
                await backend.delete(sandbox)
            except Exception as exc:  # noqa: BLE001 - one failed delete mustn't stop the rest
                failures.append(f"{sandbox.name}: {type(exc).__name__}: {exc}")
        if failures:
            results.append(CaseResult(name="cleanup", outcome="failed", detail="; ".join(failures)))
    return results
