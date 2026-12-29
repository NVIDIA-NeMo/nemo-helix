# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for what a separate verifier needs from SandboxBackendEnvironment: its sandbox checked from the agent's
environment before the agent's is created, and artifact folders emptied before Harbor writes them back into it.

Kept apart from the main tests, which stick to APIs Harbor 0.20 shares, because the check reads the task's verifier
settings with Harbor 0.24's own rules, and only Harbor 0.24 empties folders through the environment.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("harbor.models.task.verifier_mode")

from nhx_sandbox.core.backend import ExecRequest, ExecResult, SandboxSpec, WorkloadNeeds
from nhx_sandbox.core.errors import UnsupportedOperation
from test_harbor_backend_environment import (  # noqa: F401 - ``backend`` is a fixture
    IMAGE,
    TRIAL,
    FakeBackend,
    _environment,
    backend,
)

GRADER = "registry.example/grader:1"

#: A task whose verifier runs in its own sandbox, on its own image.
SEPARATE_VERIFIER = f"""
[environment]
docker_image = "{IMAGE}"

[verifier]
environment_mode = "separate"

[verifier.environment]
docker_image = "{GRADER}"
cpus = 1
"""


def _task(tmp_path: Path, task_toml: str) -> None:
    """Write the task's ``task.toml`` and directories next to the environment ``_environment`` makes."""
    (tmp_path / "task.toml").write_text(task_toml)
    (tmp_path / "instruction.md").write_text("Say hello.\n")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test.sh").write_text("#!/bin/sh\nexit 0\n")


def _refuse_verifier(backend: FakeBackend, reason: str) -> None:  # noqa: F811 - the imported fixture's name
    """Make the backend refuse a verifier's sandbox only."""
    original = backend.check

    async def check(spec: SandboxSpec, needs: WorkloadNeeds = WorkloadNeeds()) -> list[str]:
        reasons = await original(spec, needs)
        return [*reasons, reason] if spec.name_hint == "harbor-verifier" else reasons

    backend.check = check  # ty: ignore[invalid-assignment]


SETTINGS: dict[str, Any] = {
    "extra_writable_paths": ["/app"],
    "verifier_writable_paths": ["/app", "/var/log/api"],
    "image_workdirs": {IMAGE: "/app", GRADER: "/grade"},
}


async def test_a_refused_verifier_fails_the_start_before_the_agents_sandbox_exists(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    _task(tmp_path, SEPARATE_VERIFIER)
    _refuse_verifier(backend, "the image's /grade can't be made writable")
    environment = _environment(tmp_path, **SETTINGS)

    with pytest.raises(UnsupportedOperation, match="separate verifier") as error:
        await environment.start(force_build=False)

    assert "the image's /grade can't be made writable" in str(error.value)
    assert backend.specs == []


async def test_an_accepted_verifier_is_checked_with_the_spec_its_own_start_would_ask_for(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    _task(tmp_path, SEPARATE_VERIFIER)
    agent = _environment(tmp_path, **SETTINGS)

    await agent.start(force_build=False)

    (agent_spec,) = backend.specs
    assert agent_spec.image == IMAGE
    checked = [spec for spec, _ in backend.checked]
    assert [spec.name_hint for spec in checked] == ["harbor-agent", "harbor-verifier"]
    assert checked[0].model_dump(exclude={"ttl_s"}) == agent_spec.model_dump(exclude={"ttl_s"})

    # What the verifier's own environment, made as Harbor makes it, asks for when it starts.
    verifier = _environment(
        tmp_path,
        session_id=f"{TRIAL}__verifier__grade",
        task={"docker_image": GRADER, "cpus": 1},
        **SETTINGS,
    )
    await verifier.start(force_build=False)
    started = backend.specs[-1]
    assert checked[1].model_dump(exclude={"ttl_s"}) == started.model_dump(exclude={"ttl_s"})
    assert (checked[1].image, checked[1].workdir, checked[1].resources.cpu) == (GRADER, "/grade", 1.0)
    assert {"/app", "/var/log/api", "/grade"} <= set(checked[1].writable_paths)


async def test_a_verifier_that_shares_the_agents_sandbox_isnt_checked_separately(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    _task(tmp_path, f'[environment]\ndocker_image = "{IMAGE}"\n')
    _refuse_verifier(backend, "never asked")

    await _environment(tmp_path, **SETTINGS).start(force_build=False)

    assert [spec.name_hint for spec, _ in backend.checked] == ["harbor-agent"]
    assert len(backend.specs) == 1


async def test_a_run_that_turns_verification_off_doesnt_check_the_verifier(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    _task(tmp_path, SEPARATE_VERIFIER)
    _refuse_verifier(backend, "never asked")
    environment = _environment(tmp_path, **SETTINGS)
    environment.trial_paths.trial_dir.mkdir(parents=True, exist_ok=True)
    environment.trial_paths.config_path.write_text(json.dumps({"verifier": {"disable": True}}))

    await environment.start(force_build=False)

    assert len(backend.specs) == 1


async def test_a_separate_verifiers_own_environment_doesnt_check_again(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    _task(tmp_path, SEPARATE_VERIFIER)
    verifier = _environment(tmp_path, session_id=f"{TRIAL}__verifier__grade", task={"docker_image": GRADER})

    await verifier.start(force_build=False)

    assert [spec.name_hint for spec, _ in backend.checked] == ["harbor-verifier"]


# -- emptying a folder before Harbor writes an artifact back -----------------------------------------------------------


def _run_here(request: ExecRequest) -> ExecResult:
    """Run the command in a shell on this machine, so the test sees what it really does to the folders."""
    if request.command == "id -u; id -un":
        return ExecResult(exit_code=0, stdout="1000\nsandbox\n", stderr="")
    done = subprocess.run(["sh", "-c", request.command], capture_output=True, text=True, check=False)  # noqa: S603
    return ExecResult(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)


async def _started_here(tmp_path: Path, backend: FakeBackend) -> Any:  # noqa: F811 - the imported fixture's name
    """A started environment whose commands run in a shell here."""
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    backend.answer = _run_here
    return environment


async def test_a_linked_folder_is_emptied_through_the_link_and_the_link_stays(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    """A folder the backend made writable as a link must lose the image's files, as a Docker folder would."""
    writable = tmp_path / "writable" / "app"
    writable.mkdir(parents=True)
    (writable / "deleted-by-the-agent.txt").write_text("from the image")
    (writable / "nested").mkdir()
    (writable / "nested" / "file").write_text("x")
    link = tmp_path / "app"
    link.symlink_to(writable, target_is_directory=True)
    environment = await _started_here(tmp_path, backend)

    await environment.empty_dirs([str(link)], chmod=False)

    assert link.is_symlink() and link.resolve() == writable.resolve()
    assert list(writable.iterdir()) == []


async def test_a_real_folder_is_emptied_a_missing_one_created_and_a_file_replaced(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    real, missing, file = tmp_path / "real", tmp_path / "missing" / "deep", tmp_path / "file"
    real.mkdir()
    (real / ".hidden").write_text("x")
    file.write_text("not a folder")
    environment = await _started_here(tmp_path, backend)

    await environment.empty_dirs([str(real), str(missing), str(file)])

    for folder in (real, missing, file):
        assert folder.is_dir() and not folder.is_symlink() and list(folder.iterdir()) == []


async def test_a_link_to_a_file_is_replaced_by_an_empty_folder(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    target = tmp_path / "target.txt"
    target.write_text("kept")
    link = tmp_path / "out"
    link.symlink_to(target)
    environment = await _started_here(tmp_path, backend)

    await environment.empty_dirs([str(link)])

    assert link.is_dir() and not link.is_symlink()
    assert target.read_text() == "kept"


async def test_a_folder_that_cant_be_emptied_raises(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    """Harbor ignores its own command's exit code; here the verifier must not see the folder's old files."""
    environment = await _started_here(tmp_path, backend)
    backend.answer = lambda request: (
        ExecResult(exit_code=1, stdout="", stderr="rm: Read-only file system")
        if request.command.startswith("set -e")
        else _run_here(request)
    )

    with pytest.raises(RuntimeError, match="Read-only file system") as error:
        await environment.empty_dirs(["/app"])

    assert "/app" in str(error.value)


async def test_opening_a_folder_to_everyone_only_warns_when_it_fails(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = tmp_path / "out"
    environment = await _started_here(tmp_path, backend)
    backend.answer = lambda request: (
        ExecResult(exit_code=1, stdout="", stderr="Operation not permitted")
        if request.command.startswith("chmod")
        else _run_here(request)
    )

    with caplog.at_level(logging.WARNING):
        result = await environment.empty_dirs([str(folder)], chmod=True)

    assert result is not None and result.return_code == 0
    assert folder.is_dir()
    assert "Operation not permitted" in caplog.text
