# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A Harbor task's compose file mapped to the generic ``SandboxServices`` a sandbox backend takes."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest
from nemo_evals.harbor.compose.models import ComposeError, ComposeTask
from nemo_evals.harbor.compose.parser import parse_compose
from nemo_evals.harbor.compose.sandbox_services import (
    check_sandbox_services_task,
    sandbox_services_kwarg,
    sandbox_services_notices,
    to_sandbox_services,
)
from nhx_sandbox.core.backend import SandboxServices, ServiceVolumeMount


def _parsed(tmp_path: Path, compose: str, *, files: dict[str, str] | None = None) -> ComposeTask:
    """The compose file as submit and the task Job read it: ``main``'s Dockerfile ENTRYPOINT left out."""
    environment = tmp_path / "demo" / "environment"
    environment.mkdir(parents=True)
    (environment / "Dockerfile").write_text('FROM python:3.12-slim\nENTRYPOINT ["/init"]\n', encoding="utf-8")
    (environment / "docker-compose.yaml").write_text(textwrap.dedent(compose), encoding="utf-8")
    for name, content in (files or {}).items():
        (environment / name).parent.mkdir(parents=True, exist_ok=True)
        (environment / name).write_text(content, encoding="utf-8")
    task = parse_compose(tmp_path / "demo", read_entrypoint=False)
    assert task is not None
    return task


def _error(task: ComposeTask, images: dict[str, str] | None = None) -> ComposeError:
    with pytest.raises(ComposeError) as caught:
        to_sandbox_services(task, images)
    return caught.value


FULL = """
    services:
      main:
        environment:
          MODE: test
        cap_add: [SYS_PTRACE]
        healthcheck:
          test: ["CMD", "test", "-f", "/tmp/ready"]
        volumes: [shared:/data]
        depends_on:
          db: {condition: service_healthy}
      db:
        image: postgres:16
        command: ["postgres", "-c", "fsync=off"]
        environment:
          POSTGRES_PASSWORD: pa$$word
        expose: ["5432"]
        healthcheck:
          test: ["CMD-SHELL", "pg_isready -U postgres"]
        volumes: [shared:/srv]
        shm_size: 1000000
    volumes:
      shared: {}
"""


def test_a_compose_file_maps_to_helpers_and_mains_settings(tmp_path: Path) -> None:
    """Values reach the backend as Compose has them: no `$` doubling, which only Kubernetes needs."""
    services = to_sandbox_services(_parsed(tmp_path, FULL))

    [db] = services.services
    assert (db.name, db.image, db.role) == ("db", "docker.io/library/postgres:16", "sidecar")
    assert (db.command, db.args) == (None, ["postgres", "-c", "fsync=off"])
    assert db.env == {"POSTGRES_PASSWORD": "pa$word"}
    assert db.ports == [5432]
    assert db.readiness == ["sh", "-c", "pg_isready -U postgres"]
    assert db.volume_mounts == [ServiceVolumeMount(volume="shared", path="/srv")]
    # Rounded up: never less shared memory than Compose gives.
    assert db.shm_size_mib == 1
    assert services.volumes == ["shared"]
    assert services.main_env == {"MODE": "test"}
    assert services.main_volume_mounts == [ServiceVolumeMount(volume="shared", path="/data")]
    assert services.main_add_capabilities == ("SYS_PTRACE",)
    assert services.main_readiness == ["test", "-f", "/tmp/ready"]


def test_the_kwarg_is_the_specs_json(tmp_path: Path) -> None:
    services = to_sandbox_services(_parsed(tmp_path, FULL))
    assert SandboxServices.model_validate(json.loads(sandbox_services_kwarg(services))) == services


def test_a_built_service_runs_its_prepared_image_and_needs_one(tmp_path: Path) -> None:
    task = _parsed(
        tmp_path, "services:\n  api:\n    build: ./api\n", files={"api/Dockerfile": "FROM python:3.12-slim\n"}
    )
    reference = "reg.example.com/api@sha256:" + "a" * 64

    assert [service.image for service in to_sandbox_services(task, {"api": reference}).services] == [reference]
    assert _error(task).code == "compose_build_not_prepared"
    assert check_sandbox_services_task(task).services[0].image.startswith("registry.invalid/api@")


@pytest.mark.parametrize(
    ("compose", "path"),
    [
        ("services:\n  main:\n    command: [/run.sh]\n", "services.main.command"),
        ("services:\n  main:\n    entrypoint: [/run.sh]\n", "services.main.entrypoint"),
        ("services:\n  main:\n    working_dir: /srv\n", "services.main.working_dir"),
        ("services:\n  main:\n    user: '1000'\n", "services.main: user"),
        ("services:\n  db:\n    image: postgres:16\n    read_only: true\n", "services.db: user"),
    ],
)
def test_what_an_idle_main_or_a_backends_helper_cannot_carry_is_refused(
    tmp_path: Path, compose: str, path: str
) -> None:
    error = _error(_parsed(tmp_path, compose))
    assert error.code == "compose_unsupported"
    assert path in error.paths[0]


def test_mains_image_entrypoint_alone_is_not_refused(tmp_path: Path) -> None:
    """The backend starts main idle whatever its image's ENTRYPOINT, as for a single-container task."""
    services = to_sandbox_services(_parsed(tmp_path, "services:\n  db:\n    image: postgres:16\n"))
    assert [service.name for service in services.services] == ["db"]


def test_a_tmpfs_becomes_a_fresh_volume_and_its_size_a_notice(tmp_path: Path) -> None:
    task = _parsed(tmp_path, "services:\n  db:\n    image: postgres:16\n    tmpfs: ['/scratch:size=64m']\n")

    services = to_sandbox_services(task)

    assert services.volumes == ["db-tmpfs-0"]
    assert services.services[0].volume_mounts == [ServiceVolumeMount(volume="db-tmpfs-0", path="/scratch")]
    assert sandbox_services_notices(task) == [
        "db's tmpfs at /scratch becomes a volume of the sandbox backend, without its size limit"
    ]


def test_main_and_a_helper_on_one_port_are_refused(tmp_path: Path) -> None:
    compose = "services:\n  main:\n    expose: ['8080']\n  api:\n    image: nginx:1\n    expose: ['8080']\n"
    error = _error(_parsed(tmp_path, compose))
    assert error.code == "compose_unsupported" and "same port" in error.detail


def test_a_helper_name_the_spec_refuses_is_named_in_the_error(tmp_path: Path) -> None:
    error = _error(_parsed(tmp_path, "services:\n  my_db:\n    image: postgres:16\n"))
    assert error.code == "compose_unsupported" and "services.my_db.name" in error.detail


def test_a_helpers_cpu_and_memory_are_dropped_with_a_notice(tmp_path: Path) -> None:
    task = _parsed(tmp_path, "services:\n  db:\n    image: postgres:16\n    mem_limit: 1g\n")
    assert to_sandbox_services(task).services[0].name == "db"
    assert sandbox_services_notices(task) == [
        "compose service db's CPU and memory settings are not applied: the sandbox backend sizes its helper "
        "containers itself"
    ]


def test_a_helpers_healthcheck_timing_is_dropped_with_a_notice(tmp_path: Path) -> None:
    """The check itself is kept; only Compose's schedule for it is the backend's to choose."""
    compose = """\
        services:
          db:
            image: postgres:16
            healthcheck: {test: [CMD, pg_isready], start_period: 30s, retries: 10}
        """
    task = _parsed(tmp_path, compose)

    assert to_sandbox_services(task).services[0].readiness == ["pg_isready"]
    assert sandbox_services_notices(task) == [
        "compose service db's healthcheck runs on the sandbox backend's own schedule: its start_period, interval "
        "and retries are not applied"
    ]
