# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run a training command on this machine or on a Slurm cluster, and report how it ended.

A launcher runs one command in a work directory. The command reads its inputs from that directory and writes its
results under ``<workdir>/out``. A launcher never raises for a job that fails or runs out of time; it returns a
``JobResult`` so the caller can resume or give up. It raises ``LauncherError`` only when it cannot run the job at all.

``LocalLauncher`` runs the command as a subprocess, optionally pinned to GPUs. ``SlurmLauncher`` copies the work
directory to a cluster login node with rsync over a configurable ssh command, submits an ``sbatch`` script, polls the
job, cancels it when the time limit passes, and copies ``out/`` and the job log back. Nothing about a particular cluster
is built in: the ssh command, host, remote directory, and ``#SBATCH`` options are all arguments.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

COMPLETED, FAILED, TIMEOUT = "completed", "failed", "timeout"


class LauncherError(RuntimeError):
    """The job could not be started or tracked (for example the cluster cannot be reached)."""


@dataclass(frozen=True)
class JobResult:
    """How a job ended: ``completed``, ``failed`` or ``timeout``, its exit code if known, and where its log is."""

    status: str
    returncode: int | None
    log: Path
    seconds: float

    @property
    def ok(self) -> bool:
        return self.status == COMPLETED


class Launcher(Protocol):
    def run(
        self,
        command: Sequence[str],
        *,
        workdir: Path,
        log: Path,
        timeout_seconds: float,
        env: Mapping[str, str] | None = None,
    ) -> JobResult:
        """Run ``command`` in ``workdir``; results go under ``workdir/out``; the output goes to ``log``."""


class LocalLauncher:
    """Run the command as a subprocess on this machine, optionally limited to some GPUs."""

    def __init__(self, *, gpus: str | None = None) -> None:
        self._gpus = gpus

    def run(
        self,
        command: Sequence[str],
        *,
        workdir: Path,
        log: Path,
        timeout_seconds: float,
        env: Mapping[str, str] | None = None,
    ) -> JobResult:
        environment = {**os.environ, **(env or {})}
        if self._gpus is not None:
            environment["CUDA_VISIBLE_DEVICES"] = self._gpus
        log.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        with log.open("ab") as sink:
            try:
                process = subprocess.Popen(
                    list(command),
                    cwd=workdir,
                    env=environment,
                    stdout=sink,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as exc:
                raise LauncherError(f"cannot start {command[0]!r}: {exc}") from exc
            try:
                code = process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                _stop(process)
                return JobResult(TIMEOUT, None, log, time.monotonic() - started)
        return JobResult(COMPLETED if code == 0 else FAILED, code, log, time.monotonic() - started)


def _stop(process: subprocess.Popen[bytes]) -> None:
    """End the whole process group: ask, then insist."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    except ProcessLookupError:
        pass


class SlurmLauncher:
    """Run the command as a Slurm job, reached with an ssh command (for example ``["hhs"]`` or ``["ssh"]``).

    ``remote_dir`` is a directory on a filesystem the compute nodes can read and write; each job gets its own
    subdirectory. ``sbatch_options`` are ``#SBATCH`` lines without the prefix, such as ``"--account=a"``,
    ``"--partition=p"`` and ``"--gres=gpu:1"``. ``setup`` is shell run before the command, for example activating an
    environment. ``fetch`` copies ``out/`` back; turn it off when a result is too large to move and stays on the cluster.
    ``command_prefix`` goes before the command, for clusters that run jobs in containers, for example
    ``srun --container-image=/shared/nemo.sqsh --container-workdir={remote}``; ``{remote}`` is replaced with the job
    directory. A job may wait in the queue for up to ``max_queue_seconds`` before it starts; after that wait plus its own time limit
    plus ``grace_seconds`` it is cancelled and reported as ``timeout``.
    """

    def __init__(
        self,
        *,
        host: str,
        remote_dir: str,
        sbatch_options: Sequence[str] = (),
        ssh: Sequence[str] = ("ssh",),
        setup: str = "",
        poll_seconds: float = 30.0,
        fetch: bool = True,
        max_queue_seconds: float = 3600.0,
        grace_seconds: float = 60.0,
        command_prefix: str = "",
    ) -> None:
        self._host, self._remote_dir = host, remote_dir.rstrip("/")
        self._options, self._ssh, self._setup = list(sbatch_options), list(ssh), setup
        self._poll, self._fetch = poll_seconds, fetch
        self._max_queue, self._grace = max_queue_seconds, grace_seconds
        self._prefix = command_prefix

    def run(
        self,
        command: Sequence[str],
        *,
        workdir: Path,
        log: Path,
        timeout_seconds: float,
        env: Mapping[str, str] | None = None,
    ) -> JobResult:
        started = time.monotonic()
        remote = f"{self._remote_dir}/{workdir.name}"
        self._remote(f"mkdir -p {shlex.quote(remote)}")
        self._rsync([f"{workdir}/", f"{self._host}:{remote}/"])
        script = self.script(command, remote=remote, timeout_seconds=timeout_seconds, env=env)
        job_id = self._submit(script, remote)
        state, code = self._wait(job_id, time.monotonic() + self._max_queue + timeout_seconds + self._grace)
        log.parent.mkdir(parents=True, exist_ok=True)
        self._copy_back(remote, workdir, log)
        status = {"COMPLETED": COMPLETED, "TIMEOUT": TIMEOUT}.get(state, FAILED)
        return JobResult(status, code, log, time.monotonic() - started)

    def script(
        self, command: Sequence[str], *, remote: str, timeout_seconds: float, env: Mapping[str, str] | None = None
    ) -> str:
        """The sbatch script for ``command``. The time limit is the caller's timeout, rounded up to whole minutes."""
        minutes = max(1, int(-(-timeout_seconds // 60)))
        lines = [
            "#!/usr/bin/env bash",
            f"#SBATCH --time={minutes // 60}:{minutes % 60:02d}:00",
            "#SBATCH --job-name=asr-loop",
            f"#SBATCH --output={remote}/slurm.log",
        ]
        lines += [f"#SBATCH {option}" for option in self._options]
        lines += ["set -euo pipefail", f"cd {shlex.quote(remote)}"]
        if self._setup:
            lines.append(self._setup)
        lines += [f"export {key}={shlex.quote(value)}" for key, value in (env or {}).items()]
        prefix = self._prefix.replace("{remote}", remote)
        lines.append(f"{prefix} {shlex.join(command)}" if prefix else shlex.join(command))
        return "\n".join(lines) + "\n"

    def _remote(self, command: str) -> str:
        result = subprocess.run([*self._ssh, self._host, command], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise LauncherError(f"remote command failed ({command[:60]!r}): {result.stderr.strip()[:300]}")
        return result.stdout

    def _rsync(self, args: list[str]) -> None:
        rsh = shlex.join(self._ssh)
        result = subprocess.run(["rsync", "-a", "-e", rsh, *args], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise LauncherError(f"rsync failed: {result.stderr.strip()[:300]}")

    def _submit(self, script: str, remote: str) -> str:
        quoted = shlex.quote(remote)
        out = self._remote(
            f"cat > {quoted}/job.sh <<'ASR_LOOP_EOF'\n{script}ASR_LOOP_EOF\ncd {quoted} && sbatch --parsable job.sh"
        )
        job_id = out.strip().splitlines()[-1].split(";")[0] if out.strip() else ""
        if not job_id.isdigit():
            raise LauncherError(f"sbatch did not return a job id: {out.strip()[:200]!r}")
        return job_id

    def _wait(self, job_id: str, deadline: float) -> tuple[str, int | None]:
        """The job's final Slurm state and exit code. A job past the deadline is cancelled and counts as TIMEOUT."""
        while True:
            state = self._remote(f"squeue -h -j {job_id} -o %T 2>/dev/null || true").strip()
            if not state:
                break
            if time.monotonic() > deadline:
                self._remote(f"scancel {job_id} || true")
                return "TIMEOUT", None
            time.sleep(self._poll)
        rows = self._remote(f"sacct -n -P -X -j {job_id} -o State,ExitCode || true").strip().splitlines()
        if not rows:
            return "FAILED", None
        state, _, exit_code = rows[0].partition("|")
        return state.split()[0], int(exit_code.split(":")[0]) if exit_code else None

    def _copy_back(self, remote: str, workdir: Path, log: Path) -> None:
        # A job that failed or timed out early may have written nothing, so only fetch an `out/` that exists.
        if self._fetch and self._remote(f"test -d {shlex.quote(remote)}/out && echo yes || echo no").strip() == "yes":
            (workdir / "out").mkdir(exist_ok=True)
            self._rsync([f"{self._host}:{remote}/out/", f"{workdir}/out/"])
        result = subprocess.run(
            [*self._ssh, self._host, f"cat {shlex.quote(remote)}/slurm.log 2>/dev/null || true"],
            capture_output=True,
            check=False,
        )
        with log.open("ab") as sink:
            sink.write(result.stdout)
