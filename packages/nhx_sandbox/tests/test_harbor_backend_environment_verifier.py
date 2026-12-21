# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for checking a separate verifier's sandbox from the agent's environment, before the agent's is created.

Kept apart from the main tests, which stick to APIs Harbor 0.20 shares, because the check reads the task's verifier
settings with Harbor 0.24's own rules.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("harbor.models.task.verifier_mode")

from nhx_sandbox import harbor_backend_environment
from nhx_sandbox.core.backend import SandboxSpec, WorkloadNeeds
from nhx_sandbox.core.errors import UnsupportedOperation
from nhx_sandbox.harbor_backend_environment import IMPORT_PATH, SandboxBackendEnvironment, _verifier_network_plan
from test_harbor_backend_environment import (  # noqa: F401 - ``backend`` is a fixture
    IMAGE,
    RESOLVERS,
    TRIAL,
    TRUSTED,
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

#: Settings that differ by image, so a verifier's spec built from the agent's image would show.
SETTINGS: dict[str, Any] = {"image_workdirs": {IMAGE: "/app", GRADER: "/grade"}}


def _task(tmp_path: Path, task_toml: str) -> None:
    """Write the task's ``task.toml`` and tests next to the environment ``_environment`` makes."""
    (tmp_path / "task.toml").write_text(task_toml)
    (tmp_path / "instruction.md").write_text("Say hello.\n")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test.sh").write_text("#!/bin/sh\nexit 0\n")


def _agent(tmp_path: Path, *, verifier: dict[str, Any] | None = None) -> SandboxBackendEnvironment:
    """The agent's environment, with the trial config Harbor writes before it starts any environment."""
    kwargs = {"backend": "fake", "trusted_allowed_hosts": TRUSTED, "resolver_addresses": RESOLVERS, **SETTINGS}
    config = {
        "task": {"path": str(tmp_path)},
        "trial_name": TRIAL,
        "environment": {"import_path": IMPORT_PATH, "kwargs": kwargs},
        "verifier": verifier or {},
    }
    (tmp_path / TRIAL).mkdir(exist_ok=True)
    (tmp_path / TRIAL / "config.json").write_text(json.dumps(config))
    return _environment(tmp_path, **SETTINGS)


def _refuse_verifier(backend: FakeBackend, reason: str) -> None:  # noqa: F811 - the imported fixture's name
    """Make the backend refuse a verifier's sandbox only."""
    original = backend.check

    async def check(spec: SandboxSpec, needs: WorkloadNeeds = WorkloadNeeds()) -> list[str]:
        reasons = await original(spec, needs)
        return [*reasons, reason] if spec.name_hint == "harbor-verifier" else reasons

    backend.check = check  # ty: ignore[invalid-assignment]


async def test_a_refused_verifier_fails_the_start_before_the_agents_sandbox_exists(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    _task(tmp_path, SEPARATE_VERIFIER)
    _refuse_verifier(backend, "the image's /grade can't be made writable")

    with pytest.raises(UnsupportedOperation, match=r"separate verifier \(verifier\)") as error:
        await _agent(tmp_path).start(force_build=False)

    assert "the image's /grade can't be made writable" in str(error.value)
    assert backend.specs == []


async def test_an_accepted_verifier_is_checked_with_the_spec_its_own_start_would_ask_for(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    _task(tmp_path, SEPARATE_VERIFIER)
    agent = _agent(tmp_path)

    await agent.start(force_build=False)

    (agent_spec,) = backend.specs
    checked = [spec for spec, _ in backend.checked]
    assert [spec.name_hint for spec in checked] == ["harbor-agent", "harbor-verifier"]
    assert checked[0].model_dump(exclude={"ttl_s"}) == agent_spec.model_dump(exclude={"ttl_s"})

    # What the verifier's own environment, made as Harbor makes it, asks for when it starts.
    verifier = _environment(
        tmp_path, session_id=f"{TRIAL}__verifier__trial", task={"docker_image": GRADER, "cpus": 1}, **SETTINGS
    )
    await verifier.start(force_build=False)
    assert checked[1].model_dump(exclude={"ttl_s"}) == backend.specs[-1].model_dump(exclude={"ttl_s"})
    assert (checked[1].image, checked[1].workdir, checked[1].resources.cpu) == (GRADER, "/grade", 1.0)


async def test_a_verifier_that_shares_the_agents_sandbox_isnt_checked_separately(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    _task(tmp_path, f'[environment]\ndocker_image = "{IMAGE}"\n')
    _refuse_verifier(backend, "never asked")

    await _agent(tmp_path).start(force_build=False)

    assert [spec.name_hint for spec, _ in backend.checked] == ["harbor-agent"]


async def test_a_run_that_turns_verification_off_doesnt_check_the_verifier(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    _task(tmp_path, SEPARATE_VERIFIER)
    _refuse_verifier(backend, "never asked")

    await _agent(tmp_path, verifier={"disable": True}).start(force_build=False)

    assert len(backend.specs) == 1


async def test_without_the_trial_config_nothing_is_checked(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    """An environment Harbor didn't make for a trial has no config to build the verifier's from."""
    _task(tmp_path, SEPARATE_VERIFIER)
    _refuse_verifier(backend, "never asked")

    await _environment(tmp_path, **SETTINGS).start(force_build=False)

    assert len(backend.specs) == 1


async def test_a_separate_verifiers_own_environment_doesnt_check_again(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    _task(tmp_path, SEPARATE_VERIFIER)
    _agent(tmp_path)
    verifier = _environment(tmp_path, session_id=f"{TRIAL}__verifier__trial", task={"docker_image": GRADER})

    await verifier.start(force_build=False)

    assert [spec.name_hint for spec, _ in backend.checked] == ["harbor-verifier"]


def _network_plan_call(resolve: Any) -> None:
    """Call ``_verifier_network_plan`` with stand-ins, so only how it binds its arguments is under test."""
    trial = SimpleNamespace(agent="agent", environment="environment", verifier="verifier")
    _verifier_network_plan(resolve, task="task", trial=trial, step="step", mode="separate", env_config="env")  # ty: ignore[invalid-argument-type]


def test_the_network_plan_is_resolved_with_harbor_0_24s_signature() -> None:
    calls: list[tuple[Any, ...]] = []

    def resolve(task_cfg, trial_agent_cfg, trial_env_cfg, step_cfg, *, verifier_mode, env_config=None):  # noqa: ANN001, ANN202
        calls.append((task_cfg, trial_agent_cfg, trial_env_cfg, step_cfg, verifier_mode, env_config))

    _network_plan_call(resolve)

    assert calls == [("task", "agent", "environment", "step", "separate", "env")]


def test_the_network_plan_is_resolved_with_the_later_signature_that_adds_the_trials_verifier() -> None:
    """Harbor 0.28 inserts the trial's verifier config before the step, which a positional call would misbind."""
    calls: list[tuple[Any, ...]] = []

    def resolve(  # noqa: ANN202
        task_cfg,  # noqa: ANN001
        trial_agent_cfg,  # noqa: ANN001
        trial_env_cfg,  # noqa: ANN001
        trial_verifier_cfg,  # noqa: ANN001
        step_cfg,  # noqa: ANN001
        *,
        verifier_mode,  # noqa: ANN001
        env_config=None,  # noqa: ANN001
    ):
        calls.append(
            (task_cfg, trial_agent_cfg, trial_env_cfg, trial_verifier_cfg, step_cfg, verifier_mode, env_config)
        )

    _network_plan_call(resolve)

    assert calls == [("task", "agent", "environment", "verifier", "step", "separate", "env")]


async def test_an_unexpected_failure_building_the_verifier_skips_the_check_with_a_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    """Harbor builds the verifier's environment again later, so a drifted internal mustn't fail the trial here."""

    def drifted(*args: Any, **kwargs: Any) -> Any:
        raise TypeError("resolve_trial_network_plan() missing 1 required positional argument")

    monkeypatch.setattr(harbor_backend_environment, "_verifier_network_plan", drifted)
    _task(tmp_path, SEPARATE_VERIFIER)
    _refuse_verifier(backend, "never asked")

    await _agent(tmp_path).start(force_build=False)

    assert [spec.name_hint for spec, _ in backend.checked] == ["harbor-agent"]
    assert len(backend.specs) == 1
    assert "Skipped checking the separate verifier's sandbox" in caplog.text
    assert "missing 1 required positional argument" in caplog.text
