# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Running the ``gym`` CLI: locating it, watching it, and tearing it down.

Gym spawns a Ray cluster and several uvicorn servers, so a subprocess here is a process *tree*.
Everything about that lifecycle — resolution, streamed logs, readiness parsing, group teardown —
lives here so the runtime module can read as orchestration rather than process management.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import subprocess
from collections import deque
from collections.abc import Mapping, Sequence
from contextlib import suppress
from importlib.metadata import distributions
from pathlib import Path
from shutil import which

import psutil
from httpx import AsyncClient, HTTPError, InvalidURL
from nhx_evals_sdk.agent_eval.runtimes.gym.config import GymRuntimeConfig
from nhx_evals_sdk.agent_eval.runtimes.gym.gym_version_check import GYM_0_7_EXIT_CODE, OTHER_GYM_EXIT_CODE

logger = logging.getLogger(__name__)


_GYM_CLI = "gym"
#: Bound on `gym env validate`. It merges config without starting anything and returns in about a
#: second; this only exists so a wedged invocation cannot stall the run before it begins.
VALIDATE_TIMEOUT_S = 120.0
#: Bound the wait after SIGKILL. Older asyncio versions can wait for pipe EOF as well as process exit.
KILL_WAIT_S = 5.0
#: Where Gym's Hydra run directories are redirected, relative to the run's work dir.
#: Token-count keys read to decide whether a model was called at all. Both vocabularies, because
#: Gym's model servers report in either depending on the adapter: the Responses API spells them
#: `input_tokens`/`output_tokens`, Chat Completions `prompt_tokens`/`completion_tokens`.
LOG_TAIL_LINES = 40


#: Substrings that mark an override as carrying a credential. Matched case-insensitively against the
#: full dotted path, so nesting cannot hide one behind an innocuous leaf name.
def gym_executable() -> str:
    """Locate the ``gym`` CLI on PATH, or fail saying what to do about it.

    Deliberately PATH-only, with no config field pointing at a checkout or a particular venv: these
    runner configs become serialized job specs, and a local filesystem path cannot cross that
    boundary. Resolving here rather than at spawn time turns a missing Gym into one legible error
    instead of an ``ENOENT`` out of ``create_subprocess_exec`` after the run has already started.

    Note that Gym generally cannot live in this SDK's own environment: it imports Ray at module load,
    and nemo-helix excludes Ray by constraint over an unfixed CVE. Install Gym separately and put
    its ``bin`` on PATH; in a job image, the image owns PATH and this resolves normally.
    """
    resolved = which(_GYM_CLI)
    if resolved is None:
        raise RuntimeError(
            f"The {_GYM_CLI!r} CLI was not found on PATH. Install NeMo Gym in its own environment "
            "(it needs Ray, which nemo-helix excludes over an unfixed CVE, so it cannot share this "
            "one) and put that environment's `bin` directory on PATH. Each resources-server also "
            "ships its own requirements.txt, installed from that server's directory."
        )
    return resolved


def installed_gym_revision(gym: str, env: Mapping[str, str]) -> str | None:
    """The Git commit of the NeMo Gym that ``gym`` runs under ``env``, or ``None`` when it can't be told.

    Read from the package metadata beside the executable, because Gym lives in its own environment that this
    process can't import from. Only an install from Git records a commit: a PyPI release and an editable checkout
    don't, and a wrapper script outside Gym's environment hides it. ``None`` too when ``PYTHONPATH`` supplies
    another ``nemo_gym``, which Python imports first, or when more than one install is found. Never raises, so a
    run can report the commit without depending on it.
    """
    # Resolved because a tool installer puts a symlink to the environment's `gym` on PATH.
    environment = Path(gym).resolve().parent.parent
    site_packages = [str(path) for path in environment.glob("lib/python*/site-packages")]
    # Python ignores an empty PYTHONPATH, but reads an empty entry in a longer one as the working directory.
    pythonpath = env.get("PYTHONPATH")
    import_path = pythonpath.split(os.pathsep) if pythonpath else []
    try:
        if any(Path(entry, "nemo_gym").exists() for entry in import_path):
            return None
        packages = list(distributions(name="nemo-gym", path=site_packages))
        if len(packages) != 1:
            return None
        vcs = json.loads(packages[0].read_text("direct_url.json") or "{}").get("vcs_info", {})
        return vcs.get("commit_id") if vcs.get("vcs") == "git" else None
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning("Could not read which NeMo Gym commit %s runs: %s", gym, exc)
    return None


#: Run by path with Gym's interpreter, which doesn't have this SDK installed.
_GYM_VERSION_CHECK = Path(__file__).with_name("gym_version_check.py")


def is_gym_0_7(gym: str, env: Mapping[str, str]) -> bool:
    """Whether the NeMo Gym that ``gym`` runs under ``env`` is a 0.7 release.

    Asks the interpreter beside it, because Gym lives in its own environment and ``PYTHONPATH`` can supply another
    ``nemo_gym``. The version isn't enough: development builds of the next Gym also call themselves 0.7.0.
    ``False``, with a warning, when it can't be told (``gym`` is a wrapper script, say), which keeps the current
    Gym's rules.
    """
    # Resolved because a tool installer puts a symlink to the environment's `gym` on PATH.
    python = Path(gym).resolve().parent / "python"
    try:
        check = subprocess.run(
            # -P keeps the script's own directory, which is this package, off the import path.
            [python, "-P", _GYM_VERSION_CHECK],
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if check.returncode not in (GYM_0_7_EXIT_CODE, OTHER_GYM_EXIT_CODE):
            check.check_returncode()
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("Could not tell which Gym %s runs, so its results are read as the current Gym's: %s", gym, error)
        return False
    return check.returncode == GYM_0_7_EXIT_CODE


_READY = re.compile(r"All \d+ / \d+ servers ready! Polling every")
_BIND = re.compile(r"Uvicorn running on http://(\S+):(\d{1,5})\s")
#: Used only when Gym's sockets cannot be listed. Other output on the same line hides the address from it.
_CLEAN_BIND = re.compile(r"^INFO:[ \t]+Uvicorn running on http://([^\s/@?#]+):(\d{1,5})\s", re.MULTILINE)


def bound_head(text: str, supervisor_pid: int) -> tuple[str, int] | None:
    """The announced port that Gym's own process listens on, or None until its components are ready.

    Processes share this log, so other output can precede any message on its line. The head runs inside
    the supervisor process and components do not. The address comes from its socket, not from the log,
    because a component can use the same port on another address.

    If the process cannot be inspected, fall back to the last unprefixed address in the log.
    """
    ready = _READY.search(text)
    if not ready:
        return None
    announced = {(host.strip("[]"), int(port)) for host, port in _BIND.findall(text)}
    ports = {port for _, port in announced}
    # Uvicorn logs the configured host, but a socket reports the address it resolved to.
    announced |= {(ip, port) for host, port in announced if host == "localhost" for ip in ("127.0.0.1", "::1")}
    try:
        connections = psutil.Process(supervisor_pid).net_connections(kind="tcp")
    except (psutil.Error, OSError) as error:
        # Components prefix their lines, so an unprefixed address is normally the head's.
        clean = _CLEAN_BIND.findall(text, 0, ready.start())
        if clean:
            host, port = clean[-1]
            # Never log the host: it is log text, so it could be anything, including a secret.
            logger.warning(
                "Cannot inspect Gym PID %s (%s). Using port %s from its startup log.",
                supervisor_pid,
                type(error).__name__,
                port,
            )
            return {"0.0.0.0": "127.0.0.1", "[::]": "[::1]"}.get(host, host), int(port)
        raise RuntimeError(
            f"Cannot find Gym's head server: inspecting PID {supervisor_pid} failed "
            f"({type(error).__name__}). Allow Helix to inspect its own child processes."
        ) from error
    own = [c.laddr for c in connections if c.status == psutil.CONN_LISTEN and c.laddr.port in ports]
    if own:
        # Another socket in this process, such as Ray's, can share a component's port number on a different
        # address. Prefer the socket whose full address was announced.
        head = max(own, key=lambda address: (address.ip, address.port) in announced)
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(head.ip, head.ip)
        logger.info("Gym head found on port %s from its process's sockets.", head.port)
        return f"[{host}]" if ":" in host else host, head.port
    raise RuntimeError(
        "Gym started its components, but its own process is not listening on any announced port "
        f"({', '.join(map(str, sorted(ports))) or 'none'}). "
        "Check the Uvicorn startup lines in gym_env.log and the installed Gym version. "
        "If `gym` on PATH is a wrapper script, start Gym with `exec` so that it keeps the wrapper's process."
    )


async def head_ready(host: str, port: int) -> bool:
    """Gym marks the head ready only after its upstream model endpoints answer."""
    async with AsyncClient(trust_env=False, timeout=2.0) as client:
        try:
            response = await client.get(f"http://{host}:{port}/readyz")
            if response.status_code in (404, 405):
                raise RuntimeError(
                    f"Gym head on port {port} does not support GET /readyz (HTTP {response.status_code}). "
                    "Upgrade NeMo Gym on PATH to the revision in the Gym runner installation guide."
                )
            return response.status_code == 200 and response.json() == {"status": "ok"}
        except InvalidURL:
            # HTTPX quotes the address, which can come from the log. "from None" keeps it out of the traceback.
            raise RuntimeError(f"Gym announced an invalid head address on port {port}. Check gym_env.log.") from None
        except (HTTPError, ValueError):
            return False


_PENDING_SERVERS_RE = re.compile(r"(\d+)\s*/\s*(\d+) servers ready\. Waiting for servers to spin up: \[([^\]]*)\]")


def pending_servers(text: str) -> tuple[int, int, tuple[str, ...]] | None:
    """Recover ``(ready, total, still-pending)`` from the *last* readiness line Gym logged.

    The last line is the one that matters: earlier polls list servers that have since come up.
    Returns ``None`` when Gym never got as far as printing one (it died during composition, say),
    which the caller must treat as "no detail available" rather than "nothing pending".

    Never raises — this only ever decorates an error that is already being reported, and a parsing
    failure here must not replace the real one. Gym's log format is not contractual.
    """
    matches = _PENDING_SERVERS_RE.findall(text)
    if not matches:
        return None
    ready, total, names = matches[-1]
    try:
        return int(ready), int(total), tuple(re.findall(r"['\"]([^'\"]+)['\"]", names))
    except ValueError:  # pragma: no cover - the regex only matches digits
        return None


async def pump_stream(
    stream: asyncio.StreamReader | None,
    path: Path,
    *,
    label: str,
    tails: dict[str, deque[str]] | None = None,
    key: str = "stdout",
) -> None:
    """Stream a subprocess pipe to ``path`` while mirroring it to the module logger at ``DEBUG``.

    Reads in chunks rather than by line so a pathologically long line can't overrun asyncio's stream
    limit, and retains only the last :data:`LOG_TAIL_LINES` lines in memory (via ``tails[key]``) for
    inclusion in a failure message — the file on disk is the complete record.
    """
    tail: deque[str] = deque(maxlen=LOG_TAIL_LINES)
    if tails is not None:
        tails[key] = tail
    if stream is None:
        return

    def emit(raw: bytes) -> None:
        text = raw.decode("utf-8", errors="replace").rstrip("\r")
        logger.debug("[%s %s] %s", label, key, text)
        tail.append(text)

    with path.open("wb") as handle:
        buffer = b""
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            handle.write(chunk)
            handle.flush()
            buffer += chunk
            *complete, buffer = buffer.split(b"\n")
            for line in complete:
                emit(line)
        if buffer:
            emit(buffer)


async def drain_pumps(pumps: Sequence[asyncio.Task[None]], *, grace_s: float, what: str) -> None:
    """Await log pumps after teardown, but never block on them indefinitely.

    A pump ends at pipe EOF, which requires *every* inheritor of the write end to close it. Gym's
    descendants inherit it, and Ray daemonizes ``gcs_server`` into its own session where our
    process-group signals can't reach it (see :func:`terminate`) — so a leaked grandchild can hold
    the pipe open forever. Waiting unconditionally would hang the whole run inside a ``finally``.

    Bounded instead: give the pumps ``grace_s`` to flush, then cancel and move on. Everything read
    before the stall is already written and flushed to the log file, so cancelling costs at most the
    tail of a transcript belonging to a process we just killed — and it is reported, not silent.
    """
    if not pumps:
        return
    _done, pending = await asyncio.wait(pumps, timeout=grace_s)
    if not pending:
        return
    logger.warning(
        "%d `%s` log pump(s) did not finish within %.1fs; the pipe is still held open (likely a Gym "
        "grandchild that outlived teardown, e.g. Ray's detached gcs_server). Abandoning them — the log "
        "file holds everything read up to this point, but its tail may be truncated.",
        len(pending),
        what,
        grace_s,
    )
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


def _signal_group(pgid: int, sig: int) -> None:
    """Send ``sig`` to a process group, tolerating an already-dead group."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def _component_groups(pid: int) -> list[psutil.Process]:
    """Snapshot Gym's direct child group leaders before SIGINT can orphan their workers."""
    try:
        children = psutil.Process(pid).children()
    except psutil.NoSuchProcess:
        return []
    except (psutil.Error, OSError) as error:
        # Best-effort: a sandboxed host can deny the PID scan itself with a plain PermissionError.
        # Gym must still receive SIGINT, and teardown must not replace the run's own result.
        logger.warning("Cannot inspect Gym component groups for PID %s: %s", pid, error)
        return []
    groups = []
    for child in children:
        with suppress(ProcessLookupError):
            if os.getpgid(child.pid) == child.pid:
                groups.append(child)
    return groups


async def terminate(proc: asyncio.subprocess.Process, *, grace_s: float = 30.0) -> None:
    """Give Gym a chance to shut down gracefully via SIGINT.

    Gym starts each component in a separate process group. Record these groups
    before shutdown so we can kill remaining servers if the supervisor times out.

    Detached Ray daemons still depend on Gym's graceful shutdown.
    """
    if proc.returncode is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return
    components = _component_groups(proc.pid)
    # Keep using Ctrl-C. The pinned `gym env start` also converts SIGTERM to KeyboardInterrupt.
    _signal_group(pgid, signal.SIGINT)
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_s)
    except asyncio.TimeoutError:
        for component in components:
            # A group can outlive its leader. Skip a PID reused during the grace period.
            if component.is_running() or not psutil.pid_exists(component.pid):
                _signal_group(component.pid, signal.SIGKILL)
        _signal_group(pgid, signal.SIGKILL)
        # A detached component can keep stdout open indefinitely. Newer asyncio versions return
        # on process exit, so drain_pumps also bounds the wait for EOF independently.
        try:
            await asyncio.wait_for(proc.wait(), timeout=KILL_WAIT_S)
        except asyncio.TimeoutError:
            logger.warning(
                "Gym PID %s was killed but its output pipe is still held open; continuing teardown", proc.pid
            )


def gym_invocation_env(config: GymRuntimeConfig, secret_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment the ``gym`` CLI is invoked with.

    Four layers, lowest precedence first:

    1. **This process's environment.** Gym reads credentials from its own gitignored ``env.yaml``,
       but honours plenty of ordinary variables (``HF_TOKEN``, proxies) a caller expects to carry
       over.
    2. **``RAY_ENABLE_UV_RUN_RUNTIME_ENV=0``.** Gym launches each server from its own subdir with its
       own ``.venv``; Ray (>=2.56) otherwise detects a ``uv run`` ancestor and tries to replicate that
       uv project onto its workers, asserting the project's ``pyproject.toml`` lives in the driver's
       cwd — which aborts startup. That hook is wrong for Gym, whose servers manage their own deps.
    3. **``config.env_vars``.** Named explicitly in the run config, so it wins over both. That
       includes the Ray setting: it is a default that makes Gym work, not an invariant, and someone
       debugging that hook needs a way to put it back.
    4. **Resolved ``config.env_secrets``.** Last, though nothing should depend on that: naming a
       variable in both ``env_vars`` and ``env_secrets`` is rejected when the config is built, so the
       two layers cannot disagree.

    Lives here rather than in the runtime so the precedence is assertable without starting Ray.
    """
    return {**os.environ, "RAY_ENABLE_UV_RUN_RUNTIME_ENV": "0", **config.env_vars, **(secret_env or {})}
