# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The conformance suite's helper-container cases against a multi-container fake, so CI runs them without a cluster.

No backend in this repository runs helper containers, so the fake builds them on the local backend. Each container
sees its volumes and writable folders as directories on this machine, which the fake puts in place of their paths
in every command and file read. It runs a ``run_once`` helper's command at create, before main's first command, as a
real backend does. It starts no sidecar and resolves no helper names, so the case that reaches a sidecar over the
network isn't run here. Nothing here can mount a directory read-only, so a read-only mount is a copy, taken after
the ``run_once`` helpers ran, whose permissions refuse writes.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from nhx_sandbox.backends.local import LocalProcessBackend
from nhx_sandbox.conformance import CASES, run_suite
from nhx_sandbox.core.backend import ExecRequest, ExecResult, SandboxRef, SandboxSpec
from nhx_sandbox.core.errors import SandboxBackendError, SandboxNotFound

#: Every helper case but the one that needs a running sidecar reachable by name.
SERVICE_CASES = frozenset(name for name, _ in CASES if name.startswith("service_")) - {"service_reachable_by_name"}


@dataclass
class _Containers:
    """Where each container's paths live on this machine, and the env the spec gives it."""

    root: Path
    main: dict[str, Path] = field(default_factory=dict)
    main_env: dict[str, str] = field(default_factory=dict)
    helpers: dict[str, dict[str, Path]] = field(default_factory=dict)
    helper_env: dict[str, dict[str, str]] = field(default_factory=dict)


def _rewrite(command: str, paths: dict[str, Path]) -> str:
    """``command`` with each container path in ``paths`` replaced by its directory here, longest first."""
    if not paths:
        return command
    alternatives = "|".join(re.escape(path) for path in sorted(paths, key=len, reverse=True))
    pattern = re.compile(rf"(?<![\w.~/-])({alternatives})(?=[/\s'\"]|$)")
    return pattern.sub(lambda match: str(paths[match.group(1)]), command)


def _located(path: str, paths: dict[str, Path]) -> Path:
    """Where the container path ``path`` lives here."""
    for prefix in sorted(paths, key=len, reverse=True):
        if path == prefix or path.startswith(f"{prefix}/"):
            return paths[prefix] / path[len(prefix) :].lstrip("/")
    raise SandboxBackendError(f"{path} isn't on a volume or writable folder of the container")


def _set_writable(root: Path, writable: bool) -> None:
    """Make a copied tree refuse writes, or accept them again so it can be removed."""
    for directory, _, files in os.walk(root):
        for name in files:
            (Path(directory) / name).chmod(0o644 if writable else 0o444)
        Path(directory).chmod(0o755 if writable else 0o555)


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

        for helper in services.services:
            if helper.role != "run_once":
                continue
            command = shlex.join([*(helper.command or []), *(helper.args or [])])
            result = await self.service_exec(ref, helper.name, ExecRequest(command=command, timeout_s=60))
            if result.exit_code != 0:
                await self.delete(ref)
                raise SandboxBackendError(f"run_once helper {helper.name} exited {result.exit_code}: {result.stderr}")

        for mount in services.main_volume_mounts:
            if not mount.read_only:
                containers.main[mount.path] = volumes[mount.volume]
                continue
            copy = containers.root / "read-only" / mount.volume
            shutil.copytree(volumes[mount.volume], copy)
            _set_writable(copy, writable=False)
            containers.main[mount.path] = copy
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
        # macOS's tar adds a ``._`` file of extended attributes per entry unless told not to; a helper's Linux tar
        # never does.
        env = {"COPYFILE_DISABLE": "1", **env, **request.env}
        update = {"command": _rewrite(request.command, paths), "env": env}
        return await super().exec(ref, request.model_copy(update=update))

    async def service_read_file(self, ref: SandboxRef, service: str, path: str) -> bytes:
        paths, _ = self._helper(ref, service)
        return _located(path, paths).read_bytes()

    async def delete(self, ref: SandboxRef) -> None:
        containers = self._containers.pop(ref.id, None)
        if containers is not None:
            if (read_only := containers.root / "read-only").exists():
                _set_writable(read_only, writable=True)
            shutil.rmtree(containers.root, ignore_errors=True)
        await super().delete(ref)


def test_the_fake_rewrites_only_whole_container_paths(tmp_path: Path) -> None:
    paths = {"/conf-out": tmp_path / "out", "/tmp": tmp_path / "tmp"}

    command = _rewrite("tar cf /tmp/x.tar -C '/conf-out/dir' . && cat /tmpfile /a/tmp", paths)

    assert command == f"tar cf {tmp_path}/tmp/x.tar -C '{tmp_path}/out/dir' . && cat /tmpfile /a/tmp"


async def test_the_helper_cases_pass_on_a_backend_that_runs_helpers(tmp_path: Path) -> None:
    """Root ignores file permissions, so the fake's read-only copy can't refuse its writes."""
    cases = SERVICE_CASES - ({"service_read_only_volume"} if os.geteuid() == 0 else set())
    backend = MultiContainerFake(tmp_path)
    spec = SandboxSpec(image="local", name_hint="conf", labels={"nhx-conformance-run": "services"})

    results = await run_suite(backend, spec, only=cases, service_image="local")

    assert {result.name for result in results} == cases
    failed = [f"{result.name}: {result.outcome} {result.detail}" for result in results if result.outcome != "passed"]
    assert not failed, "\n".join(failed)
    assert not list(tmp_path.iterdir()), "the suite left sandboxes behind"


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
