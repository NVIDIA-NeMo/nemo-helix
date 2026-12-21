# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The conformance suite's helper-container cases against a multi-container fake, so CI runs them without a cluster.

No backend in this repository runs helper containers, so the fake builds them on the local backend:

* each container sees its volumes, and each helper its writable paths, as directories on this machine, which
  the fake puts in place of their paths in every command and file read;
* a ``run_once`` helper's command runs during ``create``, before main's first command, and an ``after_main``
  helper's runs in the background once main is up, as a real backend starts them;
* a sidecar isn't started and helper names don't resolve, so the case that reaches a sidecar over the network
  only runs against real backends;
* nothing here can mount a directory read-only, so a read-only mount is a copy, taken after the ``run_once``
  helpers ran, whose permissions refuse writes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from nhx_sandbox.backends.local import LocalProcessBackend
from nhx_sandbox.conformance import CASES, run_suite
from nhx_sandbox.core.backend import ExecRequest, ExecResult, HelperService, SandboxRef, SandboxSpec
from nhx_sandbox.core.errors import SandboxBackendError, SandboxNotFound

#: Every helper case but the one that needs a running sidecar reachable by name.
SERVICE_CASES = frozenset(name for name, _ in CASES if name.startswith("service_")) - {"service_reachable_by_name"}


@dataclass
class _Containers:
    """Where each container's paths live on this machine, the env the spec gives it, and helpers left running."""

    root: Path
    main: dict[str, Path] = field(default_factory=dict)
    main_env: dict[str, str] = field(default_factory=dict)
    helpers: dict[str, dict[str, Path]] = field(default_factory=dict)
    helper_env: dict[str, dict[str, str]] = field(default_factory=dict)
    running: list[asyncio.Task[ExecResult]] = field(default_factory=list)


def _rewrite(command: str, paths: dict[str, Path]) -> str:
    """``command`` with each container path in ``paths`` replaced by its directory here, longest first."""
    if not paths:
        return command
    alternatives = "|".join(re.escape(path) for path in sorted(paths, key=len, reverse=True))
    # Only a whole path: not ``/tmpfile`` for ``/tmp``, nor ``/a/tmp``.
    pattern = re.compile(rf"(?<![\w.~/-])({alternatives})(?=[/\s'\"]|$)")
    return pattern.sub(lambda match: str(paths[match.group(1)]), command)


def _located(path: str, paths: dict[str, Path]) -> Path:
    """Where the container path ``path`` lives here."""
    for prefix in sorted(paths, key=len, reverse=True):
        if path == prefix or path.startswith(f"{prefix}/"):
            return paths[prefix] / path[len(prefix) :].lstrip("/")
    raise SandboxBackendError(f"{path} isn't on a volume or writable path of the container")


def _set_writable(root: Path, writable: bool) -> None:
    """Make a copied tree refuse writes, or accept them again so it can be removed."""
    for directory, _, files in os.walk(root):
        for name in files:
            (Path(directory) / name).chmod(0o644 if writable else 0o444)
        Path(directory).chmod(0o755 if writable else 0o555)


def _start_command(helper: HelperService) -> str:
    return shlex.join([*(helper.command or []), *(helper.args or [])])


class MultiContainerFake(LocalProcessBackend):
    """The local backend with helper containers, emulated as described in the module docstring."""

    capabilities = LocalProcessBackend.capabilities.model_copy(update={"multi_container": True, "service_access": True})

    def __init__(self, base_dir: Path) -> None:
        super().__init__(base_dir=base_dir)
        self._base = base_dir
        self._containers: dict[str, _Containers] = {}

    async def create(self, spec: SandboxSpec) -> SandboxRef:
        ref = await super().create(spec)
        if spec.services is None:
            return ref
        services = spec.services
        containers = _Containers(root=self._base / f"containers-{ref.id}", main_env=dict(services.main_env))
        self._containers[ref.id] = containers

        # Every volume is a directory, and each helper sees the ones it mounts.
        volumes = {name: containers.root / "volumes" / name for name in services.volumes}
        for volume in volumes.values():
            volume.mkdir(parents=True)
        for helper in services.services:
            paths = {mount.path: volumes[mount.volume] for mount in helper.volume_mounts}
            for writable in helper.writable_paths:
                paths[writable] = containers.root / "helpers" / helper.name / writable.lstrip("/")
                paths[writable].mkdir(parents=True)
            containers.helpers[helper.name] = paths
            containers.helper_env[helper.name] = dict(helper.env)

        # The run_once helpers finish before main starts.
        for helper in services.services:
            if helper.role != "run_once":
                continue
            result = await self.service_exec(ref, helper.name, ExecRequest(command=_start_command(helper)))
            if result.exit_code != 0:
                await self.delete(ref)
                raise SandboxBackendError(f"run_once helper {helper.name} exited {result.exit_code}: {result.stderr}")

        # Main's mounts, read-only ones as a copy that refuses writes.
        for mount in services.main_volume_mounts:
            if not mount.read_only:
                containers.main[mount.path] = volumes[mount.volume]
                continue
            copy = containers.root / "read-only" / mount.volume
            shutil.copytree(volumes[mount.volume], copy)
            _set_writable(copy, writable=False)
            containers.main[mount.path] = copy

        # Main is up, so the after_main helpers start, and run until the sandbox is deleted.
        for helper in services.services:
            if helper.role == "after_main":
                request = ExecRequest(command=_start_command(helper))
                containers.running.append(asyncio.create_task(self.service_exec(ref, helper.name, request)))
        return ref

    async def exec(self, ref: SandboxRef, request: ExecRequest) -> ExecResult:
        containers = self._containers.get(ref.id)
        if containers is None:
            return await super().exec(ref, request)
        update = {"command": _rewrite(request.command, containers.main), "env": {**containers.main_env, **request.env}}
        return await super().exec(ref, request.model_copy(update=update))

    def _helper(self, ref: SandboxRef, service: str) -> tuple[dict[str, Path], dict[str, str]]:
        containers = self._containers.get(ref.id)
        if containers is None or service not in containers.helpers:
            raise SandboxNotFound(f"sandbox {ref.name} has no helper {service!r}")
        return containers.helpers[service], containers.helper_env[service]

    async def service_exec(self, ref: SandboxRef, service: str, request: ExecRequest) -> ExecResult:
        paths, env = self._helper(ref, service)
        update = {"command": _rewrite(request.command, paths), "env": {**env, **request.env}}
        return await super().exec(ref, request.model_copy(update=update))

    async def service_read_file(self, ref: SandboxRef, service: str, path: str) -> bytes:
        paths, _ = self._helper(ref, service)
        return _located(path, paths).read_bytes()

    async def delete(self, ref: SandboxRef) -> None:
        containers = self._containers.pop(ref.id, None)
        if containers is not None:
            # Cancelling exec stops its command, as the backend contract promises.
            for task in containers.running:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if (read_only := containers.root / "read-only").exists():
                _set_writable(read_only, writable=True)
            shutil.rmtree(containers.root, ignore_errors=True)
        await super().delete(ref)


def test_the_fake_rewrites_only_whole_container_paths(tmp_path: Path) -> None:
    paths = {"/conf-out": tmp_path / "out", "/tmp": tmp_path / "tmp"}

    command = _rewrite("cat /tmp/x -C '/conf-out/dir' . && cat /tmpfile /a/tmp", paths)

    assert command == f"cat {tmp_path}/tmp/x -C '{tmp_path}/out/dir' . && cat /tmpfile /a/tmp"


async def test_the_helper_cases_pass_on_a_backend_that_runs_helpers(tmp_path: Path) -> None:
    """Root ignores file permissions, so the fake's read-only copy can't refuse its writes there."""
    cases = SERVICE_CASES - ({"service_read_only_volume"} if os.geteuid() == 0 else set())
    spec = SandboxSpec(image="local", name_hint="conf", labels={"nhx-conformance-run": "services"})

    results = await run_suite(MultiContainerFake(tmp_path), spec, only=cases, service_image="local")

    assert {result.name for result in results} == cases
    failed = [f"{result.name}: {result.outcome} {result.detail}" for result in results if result.outcome != "passed"]
    assert not failed, "\n".join(failed)
    assert not list(tmp_path.iterdir()), "the suite left sandboxes behind"


async def test_the_helper_cases_skip_without_a_service_image(tmp_path: Path) -> None:
    spec = SandboxSpec(image="local", name_hint="conf", labels={"nhx-conformance-run": "services"})

    results = await run_suite(MultiContainerFake(tmp_path), spec, only=SERVICE_CASES)

    assert {result.outcome for result in results} == {"skipped"}


async def test_the_after_main_case_fails_a_backend_that_never_starts_the_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case has to catch a backend that accepts an ``after_main`` helper and doesn't run it."""

    class NoAfterMain(MultiContainerFake):
        async def create(self, spec: SandboxSpec) -> SandboxRef:
            if spec.services is not None:
                helpers = [helper for helper in spec.services.services if helper.role != "after_main"]
                spec = spec.model_copy(update={"services": spec.services.model_copy(update={"services": helpers})})
            return await super().create(spec)

    # The case waits a minute for the helper; let it give up at once.
    monkeypatch.setattr("nhx_sandbox.conformance._AFTER_MAIN_WAIT_S", 0)
    spec = SandboxSpec(image="local", name_hint="conf", labels={"nhx-conformance-run": "services"})

    (result,) = await run_suite(
        NoAfterMain(tmp_path), spec, only=frozenset({"service_after_main_starts"}), service_image="local"
    )

    assert result.outcome == "failed" and "after_main" in result.detail


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the permissions the fake's read-only copy relies on")
async def test_the_read_only_case_fails_a_backend_that_lets_main_write(tmp_path: Path) -> None:
    """The case has to catch a backend that mounts a read-only volume writable."""

    class WritableMounts(MultiContainerFake):
        async def create(self, spec: SandboxSpec) -> SandboxRef:
            if spec.services is not None:
                mounts = [mount.model_copy(update={"read_only": False}) for mount in spec.services.main_volume_mounts]
                services = spec.services.model_copy(update={"main_volume_mounts": mounts})
                spec = spec.model_copy(update={"services": services})
            return await super().create(spec)

    spec = SandboxSpec(image="local", name_hint="conf", labels={"nhx-conformance-run": "services"})

    (result,) = await run_suite(
        WritableMounts(tmp_path), spec, only=frozenset({"service_read_only_volume"}), service_image="local"
    )

    assert result.outcome == "failed" and "read-only" in result.detail
