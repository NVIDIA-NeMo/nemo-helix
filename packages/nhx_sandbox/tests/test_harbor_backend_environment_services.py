# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for Compose tasks on SandboxBackendEnvironment: helper services in the spec, main's readiness, and
Harbor 0.24's per-service hooks reaching helpers through ``ServiceAccess``.

Kept apart from the main tests, which stick to APIs Harbor 0.20 shares, because the per-service hooks and
``ArtifactConfig.service`` only exist on 0.24.
"""

from __future__ import annotations

import io
import json
import shlex
import tarfile
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("harbor.environments.base")

from harbor.environments.base import ServiceOperationsUnsupportedError
from harbor.models.task.config import ArtifactConfig
from nhx_sandbox import harbor_backend_environment as environment_module
from nhx_sandbox.core.backend import ExecRequest, ExecResult, SandboxRef
from nhx_sandbox.core.errors import UnsupportedOperation
from nhx_sandbox.harbor_backend_environment import (
    SandboxBackendEnvironment,
    artifact_folders,
    helper_artifact_folders,
    main_artifact_folders,
)
from test_harbor_backend_environment import (  # noqa: F401 - ``backend`` is a fixture
    CURRENT,
    MANAGED,
    TRIAL,
    FakeBackend,
    _environment,
    backend,
)

#: Two helpers: ``web`` mounts the shared volume at ``/data``, ``init`` runs once before main.
SERVICES: dict[str, Any] = {
    "volumes": ["data"],
    "services": [
        {
            "name": "init",
            "image": "busybox",
            "role": "run_once",
            "volume_mounts": [{"volume": "data", "path": "/data"}],
        },
        {"name": "web", "image": "python:3", "ports": [8080], "volume_mounts": [{"volume": "data", "path": "/data"}]},
    ],
    "main_volume_mounts": [{"volume": "data", "path": "/data"}],
    "main_env": {"DB_HOST": "web"},
}
#: A backend that runs helpers and can reach into them.
HELPERS = MANAGED.model_copy(update={"multi_container": True, "service_access": True})


class HelperFakeBackend(FakeBackend):
    """``FakeBackend`` with ``ServiceAccess``: each helper's files live under ``root/helpers/<name>``.

    ``tar cf`` is answered by packing the helper's folder here (or returning ``archive``, when a test sets it),
    and ``rm -f`` removes the packed file, so a test can tell whether the environment cleaned up.
    """

    def __init__(self, root: Path) -> None:
        super().__init__(root, HELPERS)
        self.service_requests: list[tuple[str, ExecRequest]] = []
        self.archive: bytes | None = None
        self.tar_exit = 0
        self.read_error: Exception | None = None

    def helper_path(self, service: str, path: str) -> Path:
        return self.root / "helpers" / service / path.lstrip("/")

    async def service_exec(self, ref: SandboxRef, service: str, request: ExecRequest) -> ExecResult:
        self.service_requests.append((service, request))
        argv = shlex.split(request.command)
        if argv[:2] == ["tar", "cf"]:
            if self.tar_exit:
                return ExecResult(exit_code=self.tar_exit, stdout="", stderr="tar: /out: No such file or directory")
            packed, source = argv[2], argv[argv.index("-C") + 1]
            target = self.helper_path(service, packed)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.archive if self.archive is not None else _pack(self.helper_path(service, source)))
            return ExecResult(exit_code=0, stdout="", stderr="")
        if argv[:2] == ["rm", "-f"]:
            self.helper_path(service, argv[2]).unlink(missing_ok=True)
            return ExecResult(exit_code=0, stdout="", stderr="")
        if argv[:2] == ["test", "-d"]:
            return ExecResult(exit_code=0 if self.helper_path(service, argv[2]).is_dir() else 1, stdout="", stderr="")
        return ExecResult(exit_code=3, stdout=f"ran in {service}\n", stderr="")

    async def service_read_file(self, ref: SandboxRef, service: str, path: str) -> bytes:
        if self.read_error is not None:
            raise self.read_error
        return self.helper_path(service, path).read_bytes()

    def leftovers(self, service: str) -> list[Path]:
        """Packed files the environment left in the helper's ``/tmp``."""
        return list(self.helper_path(service, "/tmp").glob(".nhx-collect-*"))


def _pack(source: Path) -> bytes:
    """``tar cf - -C source .``, as a helper's tar would pack it."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.add(source, arcname=".")
    return buffer.getvalue()


def _archive(*members: tuple[str, bytes, str]) -> bytes:
    """A tar of ``(name, data, link)`` members: a symlink to ``link`` when it's set, else a file holding ``data``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data, link in members:
            info = tarfile.TarInfo(name)
            if link:
                info.type, info.linkname = tarfile.SYMTYPE, link
                archive.addfile(info)
            else:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.fixture
def helpers(tmp_path: Path, backend: FakeBackend) -> HelperFakeBackend:  # noqa: F811 - the imported fixture
    """Swap the registered ``fake`` backend for one that runs helpers."""
    fake = HelperFakeBackend(tmp_path / "sandbox")
    CURRENT[:] = [fake]
    return fake


def _compose_environment(tmp_path: Path, **kwargs: Any) -> SandboxBackendEnvironment:
    """A Compose task's environment: the task has a Compose file, and the runner passes its services."""
    (tmp_path / "environment").mkdir(exist_ok=True)
    (tmp_path / "environment" / "docker-compose.yaml").write_text("services: {}\n")
    kwargs.setdefault("services", SERVICES)
    return _environment(tmp_path, **kwargs)


# -- construction ---------------------------------------------------------------------------------------------------


def test_a_compose_task_runs_when_the_runner_passes_its_services(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    """Harbor allows artifacts and collect steps naming helpers only on a Compose-capable environment."""
    assert _compose_environment(tmp_path).capabilities.docker_compose
    assert _compose_environment(tmp_path, services=json.dumps(SERVICES)).capabilities.docker_compose
    (tmp_path / "single").mkdir()
    assert not _environment(tmp_path / "single").capabilities.docker_compose


def test_a_compose_task_without_services_is_refused(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    with pytest.raises(ValueError, match="services kwarg"):
        _compose_environment(tmp_path, services=None)


def test_services_for_a_task_without_a_compose_file_are_refused(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    with pytest.raises(ValueError, match="without a Compose file"):
        _environment(tmp_path, services=SERVICES)


def test_malformed_services_are_refused_at_construction(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    clashing = {"services": [{"name": "web", "image": "a"}, {"name": "web", "image": "b"}]}
    with pytest.raises(ValueError, match="unique"):
        _compose_environment(tmp_path, services=clashing)
    with pytest.raises(ValueError):
        _compose_environment(tmp_path, services="{not json")


def test_compose_overlays_are_refused(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("services: {}\n")
    with pytest.raises(ValueError, match="overlays"):
        _compose_environment(tmp_path, extra_docker_compose=[overlay])


def test_writable_folders_for_a_helper_the_task_doesnt_have_are_refused(
    tmp_path: Path, helpers: HelperFakeBackend
) -> None:
    with pytest.raises(ValueError, match="db"):
        _compose_environment(tmp_path, helper_writable_paths={"db": ["/out"]})
    with pytest.raises(ValueError, match="absolute"):
        _compose_environment(tmp_path, helper_writable_paths={"web": ["out"]})


async def test_a_separate_verifier_gets_no_helpers(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    """Harbor passes the agent's kwargs to a separate verifier, whose definition has no Compose file."""
    environment = _environment(tmp_path, services=SERVICES, session_id=f"{TRIAL}__verifier__grade")

    await environment.start(force_build=False)

    assert not environment.capabilities.docker_compose
    assert helpers.specs[0].services is None
    assert not helpers.checked[0][1].multi_container


# -- the spec -------------------------------------------------------------------------------------------------------


async def test_the_spec_carries_the_helpers_and_the_folders_harbor_collects_from_them(
    tmp_path: Path, helpers: HelperFakeBackend
) -> None:
    """A folder the helper's shared volume already holds isn't asked for again, nor is a repeated one. ``/tmp``, where
    a folder is packed for collection, is asked for with them."""
    environment = _compose_environment(tmp_path, helper_writable_paths={"web": ["/out", "/data/reports", "/out"]})

    await environment.start(force_build=False)

    (spec,) = helpers.specs
    assert spec.services is not None
    assert [helper.name for helper in spec.services.services] == ["init", "web"]
    assert spec.services.services[1].writable_paths == ("/out", "/tmp")
    assert spec.services.services[0].writable_paths == ()
    assert spec.services.main_env == {"DB_HOST": "web"}
    assert "DB_HOST" not in spec.env
    assert helpers.checked[0][1].multi_container


@pytest.mark.parametrize(
    ("mount", "folder", "writable"),
    [
        # The folder is on the shared volume, but packing it still writes /tmp.
        ({"volume": "data", "path": "/data"}, "/data/reports", ("/tmp",)),
        # A writable volume at /tmp holds both the folder and the packed file.
        ({"volume": "data", "path": "/tmp"}, "/tmp/reports", ()),
        # A read-only one holds neither.
        ({"volume": "data", "path": "/tmp", "read_only": True}, "/tmp/reports", ("/tmp/reports", "/tmp")),
    ],
)
async def test_tmp_is_asked_for_unless_a_writable_volume_holds_it(
    tmp_path: Path, helpers: HelperFakeBackend, mount: dict[str, Any], folder: str, writable: tuple[str, ...]
) -> None:
    web = {**SERVICES["services"][1], "volume_mounts": [mount]}
    services = {**SERVICES, "services": [SERVICES["services"][0], web]}
    environment = _compose_environment(tmp_path, services=services, helper_writable_paths={"web": [folder]})

    await environment.start(force_build=False)

    assert helpers.specs[0].services is not None
    assert helpers.specs[0].services.services[1].writable_paths == writable


async def test_a_helper_without_folders_to_collect_isnt_asked_for_tmp(
    tmp_path: Path, helpers: HelperFakeBackend
) -> None:
    environment = _compose_environment(tmp_path, helper_writable_paths={"web": ["/out"]})

    await environment.start(force_build=False)

    assert helpers.specs[0].services is not None
    assert helpers.specs[0].services.services[0].writable_paths == ()


async def test_env_templates_are_filled_in_from_this_process(
    tmp_path: Path, helpers: HelperFakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor stores kwargs with the job's results, so the runner passes templates and keeps the values here."""
    monkeypatch.setenv("NEMO_COMPOSE_ENV_0", "pg-pass")
    monkeypatch.setenv("NEMO_COMPOSE_ENV_1", "main-pass")
    web = {**SERVICES["services"][1], "env": {"POSTGRES_PASSWORD": "${NEMO_COMPOSE_ENV_0}"}}
    services = {
        **SERVICES,
        "services": [SERVICES["services"][0], web],
        "main_env": {"DB_PASSWORD": "${NEMO_COMPOSE_ENV_1}", "DB_HOST": "web"},
    }
    environment = _compose_environment(tmp_path, services=json.dumps(services))

    await environment.start(force_build=False)

    assert helpers.specs[0].services is not None
    assert helpers.specs[0].services.services[1].env == {"POSTGRES_PASSWORD": "pg-pass"}
    assert helpers.specs[0].services.main_env == {"DB_PASSWORD": "main-pass", "DB_HOST": "web"}


def test_a_template_this_process_cant_fill_in_is_refused_without_a_value(
    tmp_path: Path, helpers: HelperFakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NEMO_COMPOSE_ENV_0", raising=False)
    services = {**SERVICES, "main_env": {"DB_PASSWORD": "${NEMO_COMPOSE_ENV_0}", "DB_HOST": "visible"}}

    with pytest.raises(ValueError, match="DB_PASSWORD.*NEMO_COMPOSE_ENV_0") as error:
        _compose_environment(tmp_path, services=services)

    assert "visible" not in str(error.value)


async def test_only_a_separate_verifier_asks_for_the_verifier_writable_paths(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    """Harbor writes a helper's artifacts back into the verifier only; the agent's sandbox never writes them."""
    kwargs: dict[str, Any] = {"extra_writable_paths": ["/app"], "verifier_writable_paths": ["/app", "/var/log/api"]}
    agent = _environment(tmp_path, **kwargs)
    verifier = _environment(tmp_path, session_id=f"{TRIAL}__verifier__grade", **kwargs)

    await agent.start(force_build=False)
    await verifier.start(force_build=False)

    agent_spec, verifier_spec = backend.specs
    assert "/app" in agent_spec.writable_paths and "/var/log/api" not in agent_spec.writable_paths
    assert {"/app", "/var/log/api"} <= set(verifier_spec.writable_paths)
    assert verifier_spec.writable_paths.count("/app") == 1


def test_helper_folders_come_from_artifacts_naming_a_helper() -> None:
    artifacts = [
        ArtifactConfig(source="/out/result.json", service="web"),
        ArtifactConfig(source="/out/summary.txt", service="web"),
        ArtifactConfig(source="/var/log/app", service="web"),
        {"source": "/srv/db.dump", "service": "db"},
        ArtifactConfig(source="/logs/agent/trace", service="main"),
        ArtifactConfig(source="/logs/artifacts"),
        "/logs/artifacts/extra",
        # Harbor's own model refuses this, but a dict from elsewhere may still carry it.
        {"source": "relative/out", "service": "db"},
    ]

    assert helper_artifact_folders(artifacts) == {"web": ["/out", "/var/log/app"], "db": ["/srv"]}


def test_artifact_folders_are_every_absolute_sources_folder_whichever_container_makes_it():
    """A separate verifier gets helpers' artifacts back at their paths too, so they're listed with main's."""
    artifacts = [
        "/app/out.json",
        ArtifactConfig(source="/app/report.txt"),
        ArtifactConfig(source="/results", service="main"),
        {"source": "/var/log/api/out.log", "service": "api"},
        "relative/out.json",
        "/top.json",
    ]

    assert artifact_folders(artifacts) == ["/app", "/results", "/var/log/api"]
    # The agent's sandbox writes main's only: plain strings and entries for main.
    assert main_artifact_folders(artifacts) == ["/app", "/results"]


# -- main's readiness -----------------------------------------------------------------------------------------------


async def test_start_waits_until_mains_readiness_check_passes(
    tmp_path: Path, helpers: HelperFakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(environment_module, "READINESS_INTERVAL_SEC", 0)
    attempts: list[ExecRequest] = []

    def answer(request: ExecRequest) -> ExecResult:
        if request.command.startswith("pg_isready"):
            attempts.append(request)
            return ExecResult(exit_code=0 if len(attempts) == 3 else 1, stdout="", stderr="no response")
        return FakeBackend._default_answer(request)

    helpers.answer = answer
    environment = _compose_environment(tmp_path, services={**SERVICES, "main_readiness": ["pg_isready", "-h", "web"]})

    await environment.start(force_build=False)

    commands = [request.command for request in helpers.requests]
    assert len(attempts) == 3
    assert commands.index("pg_isready -h web") > commands.index("mkdir -p /logs/agent /logs/verifier /logs/artifacts")


async def test_a_main_container_that_never_gets_ready_fails_the_start(
    tmp_path: Path, helpers: HelperFakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(environment_module, "READINESS_INTERVAL_SEC", 0.01)
    helpers.answer = lambda request: (
        ExecResult(exit_code=2, stdout="", stderr="no response")
        if request.command.startswith("pg_isready")
        else FakeBackend._default_answer(request)
    )
    environment = _compose_environment(
        tmp_path, services={**SERVICES, "main_readiness": ["pg_isready"]}, ready_timeout_sec=0.05
    )

    with pytest.raises(RuntimeError, match="wasn't ready.*exited 2: no response"):
        await environment.start(force_build=False)
    await environment.stop(delete=True)

    assert helpers.deleted, "the sandbox was left behind"


# -- per-service hooks ----------------------------------------------------------------------------------------------


async def _started(tmp_path: Path, **kwargs: Any) -> SandboxBackendEnvironment:
    environment = _compose_environment(tmp_path, **kwargs)
    await environment.start(force_build=False)
    return environment


async def test_a_command_in_a_helper_returns_its_exit_code_and_output(
    tmp_path: Path, helpers: HelperFakeBackend
) -> None:
    """Harbor's root becomes the helper's own user where the backend never runs as root; main's env isn't sent."""
    environment = await _started(tmp_path, task={"env": {"TASK_VAR": "1"}})

    result = await environment.service_exec("collect", service="web", env={"MODE": "x"}, user="root", timeout_sec=30)

    assert (result.return_code, result.stdout) == (3, "ran in web\n")
    ((service, request),) = helpers.service_requests
    assert service == "web"
    assert (request.env, request.user, request.timeout_s, request.cwd) == ({"MODE": "x"}, None, 30.0, None)


async def test_main_is_the_sandbox_itself(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    environment = await _started(tmp_path)

    await environment.service_exec("echo main", service="main")
    await environment.service_exec("echo default")

    assert {"echo main", "echo default"} <= {request.command for request in helpers.requests}
    assert helpers.service_requests == []


async def test_credentials_never_reach_a_helper_on_a_backend_that_may_keep_command_env(
    tmp_path: Path, helpers: HelperFakeBackend
) -> None:
    environment = await _started(tmp_path)

    with pytest.raises(UnsupportedOperation, match="API_KEY"):
        await environment.service_exec("collect", service="web", env={"API_KEY": "secret"})

    assert helpers.service_requests == []


async def test_a_file_is_read_from_a_helper(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    environment = await _started(tmp_path)
    helpers.helper_path("web", "/out/result.json").parent.mkdir(parents=True)
    helpers.helper_path("web", "/out/result.json").write_text('{"ok": true}')

    await environment.service_download_file("/out/result.json", tmp_path / "got" / "result.json", service="web")

    assert (tmp_path / "got" / "result.json").read_text() == '{"ok": true}'


async def test_a_folder_is_packed_in_the_helper_and_unpacked_here(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    """Links carry no content, so they're skipped rather than failing the whole folder; the packed file goes."""
    environment = await _started(tmp_path)
    helpers.archive = _archive(("./reports/a.txt", b"a", ""), ("./b.txt", b"b", ""), ("./latest", b"", "reports/a.txt"))

    assert await environment.service_is_dir("/out", service="web") is False
    await environment.service_download_dir("/out", tmp_path / "got", service="web")

    assert (tmp_path / "got" / "reports" / "a.txt").read_text() == "a"
    assert (tmp_path / "got" / "b.txt").read_text() == "b"
    assert not (tmp_path / "got" / "latest").exists()
    pack = next(request.command for _, request in helpers.service_requests if request.command.startswith("tar"))
    assert pack.startswith("tar cf /tmp/.nhx-collect-") and pack.endswith(" -C /out .")
    assert helpers.leftovers("web") == []


async def test_a_folder_from_a_real_tar_round_trips(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    environment = await _started(tmp_path)
    source = helpers.helper_path("web", "/out")
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "log.txt").write_text("log")

    assert await environment.service_is_dir("/out", service="web") is True
    await environment.service_download_dir("/out", tmp_path / "got", service="web")

    assert (tmp_path / "got" / "nested" / "log.txt").read_text() == "log"


async def test_a_member_escaping_the_target_is_refused_and_the_packed_file_still_goes(
    tmp_path: Path, helpers: HelperFakeBackend
) -> None:
    environment = await _started(tmp_path)
    helpers.archive = _archive(("../escaped.txt", b"x", ""))

    with pytest.raises(tarfile.TarError):
        await environment.service_download_dir("/out", tmp_path / "got", service="web")

    assert not (tmp_path / "escaped.txt").exists()
    assert helpers.leftovers("web") == []


async def test_the_packed_file_goes_even_when_reading_it_fails(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    environment = await _started(tmp_path)
    helpers.archive = _archive(("./a.txt", b"a", ""))
    helpers.read_error = UnsupportedOperation("the file is over the backend's limit")

    with pytest.raises(UnsupportedOperation, match="limit"):
        await environment.service_download_dir("/out", tmp_path / "got", service="web")

    assert helpers.leftovers("web") == []


async def test_a_failed_pack_names_the_folder_and_tars_words(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    environment = await _started(tmp_path)
    helpers.tar_exit = 2

    with pytest.raises(RuntimeError, match="Could not pack /out in service 'web'.*No such file"):
        await environment.service_download_dir("/out", tmp_path / "got", service="web")

    assert any(request.command.startswith("rm -f /tmp/.nhx-collect-") for _, request in helpers.service_requests)


async def test_exclusions_go_to_the_helpers_tar(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    environment = await _started(tmp_path)
    helpers.archive = _archive(("./kept.txt", b"k", ""))

    await environment.service_download_dir_with_exclusions(
        source_dir="/out", target_dir=tmp_path / "got", exclude=["*.tmp", "cache dir"], service="web"
    )

    pack = next(request.command for _, request in helpers.service_requests if request.command.startswith("tar"))
    assert "--exclude='*.tmp' --exclude='cache dir' -C /out ." in pack
    assert (tmp_path / "got" / "kept.txt").read_text() == "k"


async def test_an_unknown_helper_is_refused(tmp_path: Path, helpers: HelperFakeBackend) -> None:
    environment = await _started(tmp_path)

    with pytest.raises(ServiceOperationsUnsupportedError, match="'db' isn't one of this sandbox's helpers"):
        await environment.service_exec("true", service="db")


async def test_a_backend_that_cant_reach_helpers_refuses_with_its_reason(
    tmp_path: Path,
    backend: FakeBackend,  # noqa: F811 - the imported fixture
) -> None:
    """A backend may run helpers without being able to reach into them; Harbor then logs and skips collection."""
    backend.capabilities = MANAGED.model_copy(update={"multi_container": True})
    environment = await _started(tmp_path)

    with pytest.raises(ServiceOperationsUnsupportedError, match="can't reach helper containers"):
        await environment.service_exec("true", service="web")
    with pytest.raises(ServiceOperationsUnsupportedError):
        await environment.service_download_file("/out/a.txt", tmp_path / "a.txt", service="web")
    with pytest.raises(ServiceOperationsUnsupportedError):
        await environment.service_download_dir("/out", tmp_path / "got", service="web")
