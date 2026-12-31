# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for SandboxBackendEnvironment, using an in-memory backend registered by name like an external package.

Only uses Harbor APIs shared by 0.20 and 0.24, so the same tests run against both.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime, timedelta
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("harbor.environments.base")

from harbor.environments.base import BaseEnvironment
from harbor.models.task.config import EnvironmentConfig, NetworkMode, NetworkPolicy
from harbor.models.trial.paths import TrialPaths
from nhx_sandbox import harbor_backend_environment as environment_module
from nhx_sandbox.backends import registry
from nhx_sandbox.backends.registry import ENTRY_POINT_GROUP
from nhx_sandbox.core.archive import archive_bytes, pack_dir, unpack_into
from nhx_sandbox.core.backend import (
    Capabilities,
    ExecRequest,
    ExecResult,
    Isolation,
    PlatformEgress,
    SandboxInfo,
    SandboxPhase,
    SandboxRef,
    SandboxSpec,
    WorkloadNeeds,
    WorkloadUser,
)
from nhx_sandbox.core.errors import SandboxLost, TransientBackendError, UnsupportedOperation
from nhx_sandbox.core.termination import TERMINATION_GLOB
from nhx_sandbox.egress import EgressAllowlist, EgressPolicy, build_egress_policy
from nhx_sandbox.harbor_backend_environment import RECORD_PREFIX, SandboxBackendEnvironment

RECORD_GLOB = f"{RECORD_PREFIX}-*.json"

# The runner's trusted allowlist: an IP address, a wildcard and an IPv6 range, none of which needs a DNS lookup.
TRUSTED = ["10.96.0.20", "*.nvidia.com", "2001:db8::/48"]
RESOLVERS = ["10.96.0.10"]
TRIAL = "hello-world__abc"
IMAGE = "registry.example/hello:1"

#: A managed-service-like backend: no root, no user switching, platform-wide egress rules.
MANAGED = Capabilities(
    isolation=Isolation.VM,
    exec_as_root=False,
    exec_as_other_users=False,
    workload_user=WorkloadUser.ASSIGNED,
    server_ttl=True,
    egress_live_update=False,
    egress_readback=False,
    egress_tld_wildcards=False,
    gpus=False,
    multi_container=False,
    egress_per_sandbox=False,
    concurrent_exec=False,
)
#: An OpenSandbox-like backend: per-sandbox egress and root.
PER_SANDBOX = MANAGED.model_copy(update={"egress_per_sandbox": True, "exec_as_root": True})


class FakeBackend:
    """A fake backend that stores files under ``root`` and records every call.

    Commands aren't run; ``answer`` returns each result, so tests control what the sandbox reports.
    """

    name = "fake"

    def __init__(self, root: Path, capabilities: Capabilities) -> None:
        """A backend with no sandboxes, keeping each one's files under ``root``."""
        self.root = root
        self.capabilities = capabilities
        self.refusals: list[str] = []
        self.checked: list[tuple[SandboxSpec, WorkloadNeeds]] = []
        self.specs: list[SandboxSpec] = []
        self.requests: list[ExecRequest] = []
        self.deleted: list[SandboxRef] = []
        self.phase = SandboxPhase.READY
        self.answer: Callable[[ExecRequest], ExecResult] = self._default_answer
        #: How long ``check`` takes, so a test can make the run's expiry come closer during it.
        self.check_delay_s = 0.0
        #: How many ``delete`` calls fail before one succeeds.
        self.delete_failures = 0
        #: How long ``get`` takes, and what it raises instead of answering.
        self.get_delay_s = 0.0
        self.get_error: Exception | None = None
        self.gets = 0
        #: The ID the next sandbox gets, instead of ``sb-<n>``.
        self.next_id: str | None = None

    @staticmethod
    def _default_answer(request: ExecRequest) -> ExecResult:
        """Exit 0 for everything; the user probe reports uid 1000, named ``sandbox``."""
        if request.command == "id -u; id -un":
            return ExecResult(exit_code=0, stdout="1000\nsandbox\n", stderr="")
        return ExecResult(exit_code=0, stdout="", stderr="")

    def _path(self, path: str) -> Path:
        """Where a sandbox path lives on this machine."""
        return self.root / path.lstrip("/")

    async def check(self, spec: SandboxSpec, needs: WorkloadNeeds = WorkloadNeeds()) -> list[str]:
        self.checked.append((spec, needs))
        await asyncio.sleep(self.check_delay_s)
        return list(self.refusals)

    async def create(self, spec: SandboxSpec) -> SandboxRef:
        self.specs.append(spec)
        sandbox_id, self.next_id = self.next_id or f"sb-{len(self.specs)}", None
        return SandboxRef(backend=self.name, id=sandbox_id, name=f"{spec.name_hint}-{len(self.specs)}")

    async def get(self, ref: SandboxRef) -> SandboxInfo:
        self.gets += 1
        await asyncio.sleep(self.get_delay_s)
        if self.get_error is not None:
            raise self.get_error
        return SandboxInfo(
            ref=ref, phase=self.phase, detail="out of memory" if self.phase is SandboxPhase.ERROR else None
        )

    async def list_sandboxes(self, labels: Mapping[str, str]) -> list[SandboxInfo]:
        return []

    async def delete(self, ref: SandboxRef) -> None:
        if self.delete_failures:
            self.delete_failures -= 1
            raise TransientBackendError("the provider is busy")
        self.deleted.append(ref)

    async def exec(self, ref: SandboxRef, request: ExecRequest) -> ExecResult:
        self.requests.append(request)
        return self.answer(request)

    async def write_file(self, ref: SandboxRef, path: str, data: bytes, *, mode: int = 0o644) -> None:
        target = self._path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode)

    async def read_file(self, ref: SandboxRef, path: str) -> bytes:
        return self._path(path).read_bytes()

    async def upload_archive(self, ref: SandboxRef, path: str, archive: bytes | AsyncIterator[bytes]) -> None:
        unpack_into(await archive_bytes(archive), self._path(path))

    async def download_archive(self, ref: SandboxRef, path: str) -> bytes:
        return pack_dir(self._path(path))

    async def aclose(self) -> None:
        pass


#: The backend the ``fake`` factory returns in the current test.
CURRENT: list[FakeBackend] = []
#: The options of each call to the ``fake`` factory.
CREATIONS: list[Mapping[str, Any]] = []


async def create_fake_backend(options: Mapping[str, Any]) -> FakeBackend:
    """The test factory, registered as ``fake``."""
    CREATIONS.append(options)
    return CURRENT[0]


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    """Register a managed-service-like ``fake`` backend, and empty the environment's shared backends."""
    fake = FakeBackend(tmp_path / "sandbox", MANAGED)
    CURRENT[:] = [fake]
    CREATIONS.clear()
    found = [EntryPoint(name="fake", value=f"{__name__}:create_fake_backend", group=ENTRY_POINT_GROUP)]
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep for ep in found if ep.group == group])
    monkeypatch.setattr(environment_module, "_SHARED_BACKENDS", {})
    # A lock belongs to the event loop that first waits on it, and each test runs on a new loop.
    monkeypatch.setattr(environment_module, "_SHARED_BACKENDS_LOCK", asyncio.Lock())
    return fake


def _environment(
    tmp_path: Path,
    mode: NetworkMode = NetworkMode.PUBLIC,
    allowed_hosts: list[str] | None = None,
    *,
    task: dict[str, Any] | None = None,
    session_id: str = TRIAL,
    **kwargs: Any,
) -> SandboxBackendEnvironment:
    """A hello-world task's environment on the ``fake`` backend.

    ``task`` sets fields of the task's ``[environment]``; ``kwargs`` are passed to the environment.
    """
    environment_dir = tmp_path / "environment"
    environment_dir.mkdir(exist_ok=True)
    settings: dict[str, Any] = {
        "backend": "fake",
        "backend_options": {"zone": "test"},
        "trusted_allowed_hosts": TRUSTED,
        "resolver_addresses": RESOLVERS,
        **kwargs,
    }
    # Built from a dict so a test can override the image, even with None.
    task_config: dict[str, Any] = {"docker_image": IMAGE, **(task or {})}
    return SandboxBackendEnvironment(
        environment_dir=environment_dir,
        environment_name="hello-world",
        session_id=session_id,
        trial_paths=TrialPaths(trial_dir=tmp_path / TRIAL),
        task_env_config=EnvironmentConfig.model_validate(task_config),
        network_policy=NetworkPolicy(network_mode=mode, allowed_hosts=allowed_hosts or []),
        **settings,
    )


# -- what the task asks for becomes the spec ------------------------------------------------------------------------


async def test_the_spec_carries_the_task_and_harbors_writable_paths(tmp_path: Path, backend: FakeBackend) -> None:
    environment = _environment(
        tmp_path,
        task={"cpus": 2, "memory_mb": 4096, "storage_mb": 50_000, "workdir": "/app"},
        metadata={"run": "run-1"},
        max_disk_mb=20_000,
        sandbox_timeout_sec=3600,
        image_env={IMAGE: {"LANG": "C.UTF-8"}},
        extra_writable_paths=["/data"],
    )

    await environment.start(force_build=False)

    (spec,) = backend.specs
    assert spec.image == IMAGE
    assert spec.name_hint == "harbor-agent"
    assert (spec.resources.cpu, spec.resources.memory_mib, spec.resources.disk_mib) == (2.0, 4096, 20_000)
    assert spec.workdir == "/app"
    assert spec.env == {"LANG": "C.UTF-8"}
    assert spec.labels == {"run": "run-1"}
    assert spec.ttl_s == 3600
    assert spec.writable_paths == (
        "/logs/agent",
        "/logs/verifier",
        "/logs/artifacts",
        "/tests",
        "/solution",
        "/installed-agent",
        "/app",
        "/data",
    )


async def test_harbors_log_mounts_are_writable(tmp_path: Path, backend: FakeBackend) -> None:
    """Harbor 0.24 names a simulated user's log directory in its mounts; a host mount elsewhere isn't Harbor's."""
    environment = _environment(
        tmp_path,
        mounts=[
            {"type": "bind", "source": "/host/user-agent", "target": "/logs/user-agent"},
            {"type": "bind", "source": "/host/data", "target": "/data"},
        ],
    )

    await environment.start(force_build=False)

    writable = backend.specs[0].writable_paths
    assert "/logs/user-agent" in writable
    assert "/data" not in writable
    assert "mkdir -p /logs/agent /logs/verifier /logs/artifacts /logs/user-agent" in [
        request.command for request in backend.requests
    ]


@pytest.mark.parametrize(
    ("task", "inject_skills", "expected"),
    [
        ({}, True, {"/harbor/skills"}),
        ({"skills_dir": "/skills"}, True, {"/skills"}),
        ({"skills_dir": "/skills"}, False, set()),
        ({}, False, set()),
    ],
)
async def test_the_skills_directory_is_writable_only_when_the_run_injects_skills(
    tmp_path: Path, backend: FakeBackend, task: dict[str, Any], inject_skills: bool, expected: set[str]
) -> None:
    """Harbor writes skills only when the run gives some; otherwise a task's skills directory is only read."""
    environment = _environment(tmp_path, task=task, inject_skills=inject_skills)

    await environment.start(force_build=False)

    writable = set(backend.specs[0].writable_paths)
    assert writable & {"/harbor/skills", "/skills"} == expected


async def test_a_separate_verifier_never_asks_for_the_skills_directory(tmp_path: Path, backend: FakeBackend) -> None:
    """Harbor passes the job's kwargs to a separate verifier too, but uploads skills only to the agent's sandbox."""
    verifier = _environment(tmp_path, session_id=f"{TRIAL}__verifier__grade", inject_skills=True)

    await verifier.start(force_build=False)

    assert "/harbor/skills" not in backend.specs[0].writable_paths


async def test_task_env_goes_with_each_command_never_into_the_spec(tmp_path: Path, backend: FakeBackend) -> None:
    """Specs can end up in records others read, and task env vars may hold keys."""
    backend.capabilities = MANAGED.model_copy(update={"confidential_exec_env": True})
    environment = _environment(tmp_path, persistent_env={"OPENAI_API_KEY": "sk-secret"})

    await environment.start(force_build=False)
    await environment.exec("true", env={"AGENT_TOKEN": "t"})

    assert "sk-secret" not in backend.specs[0].model_dump_json()
    assert backend.requests[-1].env == {"OPENAI_API_KEY": "sk-secret", "AGENT_TOKEN": "t"}


async def test_credentials_never_reach_a_backend_that_may_keep_command_env(
    tmp_path: Path, backend: FakeBackend
) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    await environment.exec("true", env={"LANG": "C.UTF-8"})
    sent = len(backend.requests)
    with pytest.raises(UnsupportedOperation, match="OPENAI_API_KEY"):
        await environment.exec("true", env={"OPENAI_API_KEY": "sk-secret"})

    assert len(backend.requests) == sent, "the command was sent anyway"


async def test_the_lifetime_is_cut_to_the_runs_expiry(tmp_path: Path, backend: FakeBackend) -> None:
    expires_at = datetime.now(UTC) + timedelta(seconds=600)
    environment = _environment(tmp_path, sandbox_timeout_sec=3600, sandbox_expires_at=expires_at.isoformat())

    await environment.start(force_build=False)

    ttl_s = backend.specs[0].ttl_s
    assert ttl_s is not None and 590 < ttl_s <= 600
    checked_spec, needs = backend.checked[0]
    assert needs == WorkloadNeeds(
        lifetime_s=checked_spec.ttl_s, longest_command_s=environment_module.SETUP_COMMAND_TIMEOUT_SEC
    )


async def test_the_lifetime_is_worked_out_again_after_a_slow_check(tmp_path: Path, backend: FakeBackend) -> None:
    backend.check_delay_s = 0.3
    expires_at = datetime.now(UTC) + timedelta(seconds=600)
    environment = _environment(tmp_path, sandbox_expires_at=expires_at.isoformat())

    await environment.start(force_build=False)

    checked, created = backend.checked[0][0].ttl_s, backend.specs[0].ttl_s
    assert checked is not None and created is not None and created <= checked - 0.25


async def test_no_sandbox_is_created_once_the_expiry_passes_during_the_check(
    tmp_path: Path, backend: FakeBackend
) -> None:
    backend.check_delay_s = 0.3
    expires_at = datetime.now(UTC) + timedelta(seconds=0.2)
    environment = _environment(tmp_path, sandbox_expires_at=expires_at.isoformat())

    with pytest.raises(RuntimeError, match="after the run's expiry"):
        await environment.start(force_build=False)

    assert backend.specs == []


async def test_no_sandbox_is_created_once_the_expiry_passes_while_the_egress_policy_is_built(
    tmp_path: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building the policy can wait on DNS, which matters for a verifier starting near the end of a run."""
    backend.capabilities = PER_SANDBOX
    expires_at = datetime.now(UTC) + timedelta(seconds=0.2)
    environment = _environment(tmp_path, sandbox_expires_at=expires_at.isoformat())
    built = environment.egress_policy

    def slow_policy(*args: Any) -> EgressPolicy:
        time.sleep(0.4)
        return built(*args)

    monkeypatch.setattr(environment, "egress_policy", slow_policy)

    with pytest.raises(RuntimeError, match="after the run's expiry"):
        await environment.start(force_build=False)

    assert backend.specs == []


async def test_a_hard_deadline_needs_a_backend_that_deletes_sandboxes_itself(
    tmp_path: Path, backend: FakeBackend
) -> None:
    backend.capabilities = MANAGED.model_copy(update={"server_ttl": False})
    expires_at = datetime.now(UTC) + timedelta(seconds=600)

    with pytest.raises(UnsupportedOperation, match="doesn't delete sandboxes"):
        await _environment(tmp_path, sandbox_expires_at=expires_at.isoformat()).start(force_build=False)
    await _environment(tmp_path, sandbox_timeout_sec=600).start(force_build=False)

    assert len(backend.specs) == 1, "only the run without a hard deadline gets a sandbox"


async def test_without_a_timeout_the_backends_default_lifetime_applies(tmp_path: Path, backend: FakeBackend) -> None:
    await _environment(tmp_path).start(force_build=False)

    assert backend.specs[0].ttl_s is None


async def test_the_log_directories_are_created_and_opened_before_the_trial_runs(
    tmp_path: Path, backend: FakeBackend
) -> None:
    await _environment(tmp_path).start(force_build=False)

    commands = [request.command for request in backend.requests]
    assert "mkdir -p /logs/agent /logs/verifier /logs/artifacts" in commands
    assert "chmod 777 /logs/agent /logs/verifier /logs/artifacts" in commands


async def test_a_log_directory_that_cant_be_created_fails_the_start_with_the_backends_words(
    tmp_path: Path, backend: FakeBackend
) -> None:
    backend.answer = lambda request: (
        ExecResult(exit_code=1, stdout="", stderr="mkdir: /logs: Read-only file system")
        if request.command.startswith("mkdir")
        else FakeBackend._default_answer(request)
    )
    environment = _environment(tmp_path)

    with pytest.raises(RuntimeError, match="Read-only file system"):
        await environment.start(force_build=False)
    await environment.stop(delete=True)

    assert backend.deleted, "the sandbox was left behind"


# -- refusals -------------------------------------------------------------------------------------------------------


async def test_a_task_the_backend_refuses_fails_before_any_sandbox_exists(tmp_path: Path, backend: FakeBackend) -> None:
    backend.refusals = ["the image isn't prepared for this platform"]
    environment = _environment(tmp_path)

    with pytest.raises(UnsupportedOperation, match="isn't prepared"):
        await environment.start(force_build=False)

    assert backend.specs == []


def test_a_task_naming_gpu_types_is_refused_at_construction(tmp_path: Path, backend: FakeBackend) -> None:
    """Backends take a GPU count only, so the task's GPU type would be ignored."""
    with pytest.raises(ValueError, match="GPU types"):
        _environment(tmp_path, task={"gpus": 1, "gpu_types": ["H100"]})


def test_a_task_without_a_prebuilt_image_is_refused_at_construction(tmp_path: Path, backend: FakeBackend) -> None:
    with pytest.raises(ValueError, match="prebuilt image"):
        _environment(tmp_path, task={"docker_image": None})


def test_a_compose_task_is_refused_at_construction(tmp_path: Path, backend: FakeBackend) -> None:
    (tmp_path / "environment").mkdir()
    (tmp_path / "environment" / "docker-compose.yaml").write_text("services: {}\n")

    with pytest.raises(ValueError, match="Compose"):
        _environment(tmp_path)


def test_an_unknown_backend_name_fails_at_construction(tmp_path: Path, backend: FakeBackend) -> None:
    """It fails before any trial is queued, and lists what is installed."""
    with pytest.raises(ValueError, match=r"'fkae'.*installed: fake"):
        _environment(tmp_path, backend="fkae")


def test_stream_mode_is_refused(tmp_path: Path, backend: FakeBackend) -> None:
    """Harbor 0.24 can ask for streamed output; backends don't support streaming."""
    if "stream" not in inspect.signature(BaseEnvironment.__init__).parameters:
        pytest.skip("this Harbor release has no stream mode")

    with pytest.raises(ValueError, match="stream"):
        _environment(tmp_path, stream=True)


# -- egress ---------------------------------------------------------------------------------------------------------


async def test_a_public_task_accepts_the_platforms_rules_on_a_backend_without_per_sandbox_egress(
    tmp_path: Path, backend: FakeBackend
) -> None:
    await _environment(tmp_path).start(force_build=False)

    assert isinstance(backend.specs[0].egress, PlatformEgress)


@pytest.mark.parametrize(("mode", "hosts"), [(NetworkMode.NO_NETWORK, []), (NetworkMode.ALLOWLIST, ["*.nvidia.com"])])
async def test_modes_a_platform_cant_enforce_are_refused_before_any_sandbox_exists(
    tmp_path: Path, backend: FakeBackend, mode: NetworkMode, hosts: list[str]
) -> None:
    environment = _environment(tmp_path, mode, hosts)

    with pytest.raises(UnsupportedOperation, match=f"network mode is {mode.value}"):
        await environment.start(force_build=False)

    assert backend.specs == []


@pytest.mark.parametrize(
    ("mode", "hosts", "expected"),
    [
        (NetworkMode.NO_NETWORK, [], EgressPolicy()),
        (
            NetworkMode.PUBLIC,
            [],
            build_egress_policy(EgressAllowlist(targets=tuple(TRUSTED), resolver_addresses=tuple(RESOLVERS))),
        ),
        # A host from the task that the operator's wildcard covers is allowed by name only.
        (
            NetworkMode.ALLOWLIST,
            ["api.nvidia.com"],
            build_egress_policy(
                EgressAllowlist(name_only_targets=("api.nvidia.com",), resolver_addresses=tuple(RESOLVERS))
            ),
        ),
    ],
    ids=["no-network", "public", "allowlist"],
)
async def test_per_sandbox_egress_comes_from_the_trusted_allowlist(
    tmp_path: Path, backend: FakeBackend, mode: NetworkMode, hosts: list[str], expected: EgressPolicy
) -> None:
    backend.capabilities = PER_SANDBOX

    await _environment(tmp_path, mode, hosts).start(force_build=False)

    assert backend.specs[0].egress == expected


async def test_the_backends_resolvers_are_used_unless_the_runner_names_its_own(
    tmp_path: Path, backend: FakeBackend
) -> None:
    """A sandbox on another network doesn't use this machine's nameservers, so the backend says which it does."""
    backend.capabilities = PER_SANDBOX.model_copy(update={"sandbox_resolvers": ("10.0.0.53",)})

    await _environment(tmp_path, resolver_addresses=None).start(force_build=False)
    await _environment(tmp_path).start(force_build=False)

    from_backend, from_runner = (spec.egress for spec in backend.specs)
    assert from_backend == build_egress_policy(
        EgressAllowlist(targets=tuple(TRUSTED), resolver_addresses=("10.0.0.53",))
    )
    assert from_runner == build_egress_policy(
        EgressAllowlist(targets=tuple(TRUSTED), resolver_addresses=tuple(RESOLVERS))
    )


async def test_a_public_task_with_nothing_trusted_gets_no_network_at_all(tmp_path: Path, backend: FakeBackend) -> None:
    """Not even the nameservers, which a policy built from the empty allowlist would still open."""
    backend.capabilities = PER_SANDBOX

    await _environment(tmp_path, trusted_allowed_hosts=[]).start(force_build=False)

    assert backend.specs[0].egress == EgressPolicy()


@pytest.mark.parametrize(
    ("capabilities", "trusted", "note"),
    [
        (PER_SANDBOX, [], "runner trusted no hosts"),
        (MANAGED, TRUSTED, "trusted hosts were not applied"),
        (PER_SANDBOX, TRUSTED, None),
    ],
    ids=["nothing-trusted", "platform-rules", "trusted-allowlist"],
)
async def test_a_public_task_without_the_trusted_allowlist_is_flagged_in_its_record(
    tmp_path: Path,
    backend: FakeBackend,
    caplog: pytest.LogCaptureFixture,
    capabilities: Capabilities,
    trusted: list[str],
    note: str | None,
) -> None:
    """So a trial that fails for want of network isn't mistaken for a model failure."""
    backend.capabilities = capabilities

    with caplog.at_level(logging.WARNING):
        await _environment(tmp_path, trusted_allowed_hosts=trusted).start(force_build=False)

    (record_path,) = (tmp_path / TRIAL).glob(RECORD_GLOB)
    recorded = json.loads(record_path.read_text())["egress_note"]
    if note is None:
        assert recorded is None
        assert "Sandbox egress" not in caplog.text
    else:
        assert note in recorded
        assert note in caplog.text


def test_an_allowlist_task_may_not_extend_the_trusted_allowlist(tmp_path: Path, backend: FakeBackend) -> None:
    with pytest.raises(ValueError, match="example.com"):
        _environment(tmp_path, NetworkMode.ALLOWLIST, ["example.com"])


def test_an_allowlist_task_may_extend_the_trusted_allowlist_when_the_operator_allows_it(
    tmp_path: Path, backend: FakeBackend
) -> None:
    environment = _environment(tmp_path, NetworkMode.ALLOWLIST, ["example.com"], allow_task_egress_extension=True)

    assert "example.com" in environment.egress_policy().model_dump_json()


# -- commands -------------------------------------------------------------------------------------------------------


async def test_commands_start_in_the_task_or_image_workdir_unless_told_otherwise(
    tmp_path: Path, backend: FakeBackend
) -> None:
    environment = _environment(tmp_path, image_workdirs={IMAGE: "/srv"})
    await environment.start(force_build=False)

    await environment.exec("ls")
    await environment.exec("ls", cwd="/tmp", timeout_sec=30)

    assert (backend.requests[-2].cwd, backend.requests[-2].timeout_s) == ("/srv", None)
    assert (backend.requests[-1].cwd, backend.requests[-1].timeout_s) == ("/tmp", 30.0)


async def test_root_runs_as_the_sandboxs_own_user_on_a_backend_without_root(
    tmp_path: Path, backend: FakeBackend, caplog: pytest.LogCaptureFixture
) -> None:
    """Harbor asks for root for its own steps, so refusing root would fail every trial."""
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    with caplog.at_level(logging.WARNING):
        await environment.exec("chmod +x /tests/test.sh", user="root")
        await environment.exec("true", user=0)

    assert [request.user for request in backend.requests[-2:]] == [None, None]
    assert sum("never runs commands as root" in record.message for record in caplog.records) == 1


@pytest.mark.parametrize("user", ["sandbox", "1000", 1000])
async def test_the_sandboxs_own_user_needs_no_switch(tmp_path: Path, backend: FakeBackend, user: str | int) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    await environment.exec("true", user=user)

    assert backend.requests[-1].user is None


async def test_another_user_the_backend_cant_switch_to_is_refused(tmp_path: Path, backend: FakeBackend) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    with pytest.raises(UnsupportedOperation, match="'grader'"):
        await environment.exec("true", user="grader")


async def test_root_is_passed_through_where_the_backend_runs_as_root(tmp_path: Path, backend: FakeBackend) -> None:
    backend.capabilities = PER_SANDBOX
    environment = _environment(tmp_path, NetworkMode.NO_NETWORK)
    await environment.start(force_build=False)

    await environment.exec("true", user="root")

    assert backend.requests[-1].user == "root"


async def test_the_default_user_harbor_sets_is_applied(tmp_path: Path, backend: FakeBackend) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    environment.default_user = "grader"

    with pytest.raises(UnsupportedOperation, match="'grader'"):
        await environment.exec("true")


# -- files ----------------------------------------------------------------------------------------------------------


async def test_files_and_directories_round_trip_with_their_modes(tmp_path: Path, backend: FakeBackend) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    source = tmp_path / "solution"
    (source / "lib").mkdir(parents=True)
    (source / "solve.sh").write_text("echo hi\n")
    (source / "solve.sh").chmod(0o755)
    (source / "lib" / "data.txt").write_text("data")

    await environment.upload_dir(source, "/solution")
    await environment.upload_file(source / "solve.sh", "/tests/test.sh")
    await environment.download_dir("/solution", tmp_path / "back")
    await environment.download_file("/tests/test.sh", tmp_path / "single" / "test.sh")

    assert (tmp_path / "back" / "lib" / "data.txt").read_text() == "data"
    assert (tmp_path / "back" / "solve.sh").stat().st_mode & 0o777 == 0o755
    assert (backend.root / "tests" / "test.sh").stat().st_mode & 0o777 == 0o755
    assert (tmp_path / "single" / "test.sh").read_text() == "echo hi\n"


async def test_operations_before_start_are_refused(tmp_path: Path, backend: FakeBackend) -> None:
    with pytest.raises(RuntimeError, match="start the environment first"):
        await _environment(tmp_path).exec("true")


# -- stop and sharing -----------------------------------------------------------------------------------------------


async def test_stop_deletes_the_sandbox_only_when_asked(tmp_path: Path, backend: FakeBackend) -> None:
    kept, deleted = _environment(tmp_path), _environment(tmp_path)
    await kept.start(force_build=False)
    await deleted.start(force_build=False)

    await kept.stop(delete=False)
    await deleted.stop(delete=True)

    assert [ref.id for ref in backend.deleted] == ["sb-2"]


async def test_trials_that_start_together_share_one_backend(tmp_path: Path, backend: FakeBackend) -> None:
    """The backend's setup runs once per process, however many trials start at the same moment."""
    agent = _environment(tmp_path)
    verifier = _environment(tmp_path, session_id=f"{TRIAL}__verifier__grade")

    await asyncio.gather(agent.start(force_build=False), verifier.start(force_build=False))

    assert CREATIONS == [{"zone": "test"}]
    assert [spec.name_hint for spec in backend.specs] == ["harbor-agent", "harbor-verifier"]


async def test_a_failed_backend_creation_is_retried_by_the_next_trial(tmp_path: Path, backend: FakeBackend) -> None:
    """A brief failure while setting the backend up must not fail every later trial in the process."""
    real = CURRENT[:]
    CURRENT.clear()  # the factory raises IndexError while this is empty
    with pytest.raises(IndexError):
        await _environment(tmp_path).start(force_build=False)

    CURRENT[:] = real
    await _environment(tmp_path).start(force_build=False)

    assert len(CREATIONS) == 2
    assert len(backend.specs) == 1


async def test_a_failed_delete_can_be_retried(tmp_path: Path, backend: FakeBackend) -> None:
    backend.delete_failures = 1
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    with pytest.raises(TransientBackendError):
        await environment.stop(delete=True)
    await environment.stop(delete=True)

    assert [ref.id for ref in backend.deleted] == ["sb-1"]


async def test_a_cancel_during_the_status_check_still_deletes_the_sandbox(tmp_path: Path, backend: FakeBackend) -> None:
    backend.get_delay_s = 10
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    stopping = asyncio.create_task(environment.stop(delete=True))
    await asyncio.sleep(0.05)
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping

    assert [ref.id for ref in backend.deleted] == ["sb-1"]
    (record_path,) = (tmp_path / TRIAL).glob(RECORD_GLOB)
    record = json.loads(record_path.read_text())
    assert record["stopped_at"] is not None, "the cancel came after the trial let the sandbox go"
    assert record["deleted_at"] is not None


async def test_a_record_that_cant_be_written_doesnt_stop_the_delete(tmp_path: Path, backend: FakeBackend) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    (record_path,) = (tmp_path / TRIAL).glob(RECORD_GLOB)
    # A directory where the temporary file goes, so both writing it and cleaning it up fail.
    (record_path.parent / f"{record_path.name}.tmp" / "blocker").mkdir(parents=True)

    await environment.stop(delete=True)

    assert [ref.id for ref in backend.deleted] == ["sb-1"]


async def test_a_retried_stop_deletes_without_checking_the_sandbox_again(tmp_path: Path, backend: FakeBackend) -> None:
    """If the first delete took effect but its answer was lost, the sandbox didn't die early."""
    backend.delete_failures = 1
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    with pytest.raises(TransientBackendError):
        await environment.stop(delete=True)
    backend.phase = SandboxPhase.STOPPED
    await environment.stop(delete=True)

    assert backend.gets == 1
    assert not list((tmp_path / TRIAL).glob(TERMINATION_GLOB))


async def test_a_stalled_status_check_gives_up_at_its_budget(
    tmp_path: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(environment_module, "TERMINATION_CHECK_BUDGET_SEC", 0.05)
    backend.get_delay_s = 10
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    started = time.monotonic()
    await environment.stop(delete=True)

    assert time.monotonic() - started < 2, "the read was cut off at the budget, not the shared check's backstop"
    assert [ref.id for ref in backend.deleted] == ["sb-1"]


# -- users and files, continued ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("user", ["root", 0])
async def test_a_task_that_runs_its_agent_or_verifier_as_root_is_refused_without_root(
    tmp_path: Path, backend: FakeBackend, user: str | int
) -> None:
    """Harbor sets the task's agent or verifier user as ``default_user``; running the tests as someone else could
    fail them for the environment's sake, unlike Harbor's own ``user="root"`` steps."""
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    environment.default_user = user

    with pytest.raises(UnsupportedOperation, match="agent or verifier"):
        await environment.exec("bash /tests/test.sh")
    await environment.exec("chmod +x /tests/test.sh", user="root")

    assert backend.requests[-1].user is None


async def test_relative_paths_are_taken_from_the_working_directory(tmp_path: Path, backend: FakeBackend) -> None:
    """Harbor's artifact paths can be relative to the task's workdir, as they would be under ``docker exec``."""
    environment = _environment(tmp_path, task={"workdir": "/app"})
    await environment.start(force_build=False)
    source = tmp_path / "output.txt"
    source.write_text("result")

    await environment.upload_file(source, "output.txt")
    await environment.download_file("output.txt", tmp_path / "back" / "output.txt")

    assert (backend.root / "app" / "output.txt").read_text() == "result"
    assert (tmp_path / "back" / "output.txt").read_text() == "result"


async def test_a_relative_path_without_a_working_directory_is_refused(tmp_path: Path, backend: FakeBackend) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    with pytest.raises(ValueError, match="relative sandbox path"):
        await environment.download_file("output.txt", tmp_path / "output.txt")


async def test_a_filtered_download_filters_a_full_copy_instead_of_a_listing(
    tmp_path: Path, backend: FakeBackend
) -> None:
    """A listing the backend cuts at a whole line still exits 0, so selecting from one could drop ``reward.txt``."""
    pytest.importorskip("harbor.utils.path_filter")
    (backend.root / "logs" / "verifier" / "sub").mkdir(parents=True)
    for name in ("reward.txt", "test-stdout.txt", "debug.log", "sub/trace.json"):
        (backend.root / "logs" / "verifier" / name).write_text(name)
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    sent = len(backend.requests)

    await environment.download_dir_filtered(
        source_dir="/logs/verifier",
        target_dir=tmp_path / "verifier",
        include=["*.json", "test-*"],
        protect=["reward.txt"],
    )

    target = tmp_path / "verifier"
    downloaded = sorted(path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file())
    assert downloaded == ["reward.txt", "sub/trace.json", "test-stdout.txt"]
    assert len(backend.requests) == sent, "no command, such as a find listing, was needed"


# -- records --------------------------------------------------------------------------------------------------------


async def test_the_record_says_how_the_sandbox_was_created(tmp_path: Path, backend: FakeBackend) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    await environment.stop(delete=True)

    (record_path,) = (tmp_path / TRIAL).glob(RECORD_GLOB)
    record = json.loads(record_path.read_text())
    assert record["backend"] == "fake"
    assert record["role"] == "agent"
    assert record["spec"]["image"] == IMAGE
    assert record["stopped_at"] is not None
    assert record["deleted_at"] is not None


async def test_a_kept_sandbox_is_recorded_as_stopped_but_not_deleted(tmp_path: Path, backend: FakeBackend) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    await environment.stop(delete=False)

    (record_path,) = (tmp_path / TRIAL).glob(RECORD_GLOB)
    record = json.loads(record_path.read_text())
    assert record["stopped_at"] is not None
    assert record["deleted_at"] is None


async def test_a_sandbox_id_with_a_slash_gets_one_record_that_keeps_the_id(
    tmp_path: Path, backend: FakeBackend
) -> None:
    backend.next_id = "tenant/sb-42"
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    await environment.stop(delete=True)

    (record_path,) = (tmp_path / TRIAL).glob(RECORD_GLOB)
    assert json.loads(record_path.read_text())["sandbox_id"] == "tenant/sb-42"
    assert not list((tmp_path / TRIAL).glob(f"{RECORD_PREFIX}*/**"))


@pytest.mark.parametrize("sandbox_id", ["a" * 253, "é" * 200], ids=["longest-kubernetes-name", "non-ascii"])
async def test_a_long_sandbox_id_still_gets_its_records(tmp_path: Path, backend: FakeBackend, sandbox_id: str) -> None:
    """A filename over 255 bytes, with ``.tmp`` added while it's written, would fail and leave no record."""
    backend.next_id = sandbox_id
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    backend.phase = SandboxPhase.ERROR

    await environment.stop(delete=True)

    (record_path,) = (tmp_path / TRIAL).glob(RECORD_GLOB)
    assert json.loads(record_path.read_text())["sandbox_id"] == sandbox_id
    (termination_path,) = (tmp_path / TRIAL).glob(TERMINATION_GLOB)
    assert json.loads(termination_path.read_text())["sandbox_id"] == sandbox_id


async def test_a_sandbox_the_status_check_reports_lost_keeps_the_backends_reason(
    tmp_path: Path, backend: FakeBackend
) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    backend.get_error = SandboxLost("the node running the sandbox was drained")

    await environment.stop(delete=True)

    (record_path,) = (tmp_path / TRIAL).glob(TERMINATION_GLOB)
    assert "the node running the sandbox was drained" in json.loads(record_path.read_text())["detail"]


async def test_a_lost_sandbox_is_recorded_with_the_backends_reason(tmp_path: Path, backend: FakeBackend) -> None:
    """The backend's message says why, such as a platform limit, so it belongs in the trial's results."""
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    def lose(request: ExecRequest) -> ExecResult:
        raise SandboxLost("the platform deleted the sandbox [gap:no-command-cancel]")

    backend.answer = lose
    with pytest.raises(SandboxLost):
        await environment.exec("sleep 100")
    await environment.stop(delete=True)

    (record_path,) = (tmp_path / TRIAL).glob(TERMINATION_GLOB)
    assert "[gap:no-command-cancel]" in json.loads(record_path.read_text())["detail"]


async def test_a_sandbox_the_backend_reports_failed_is_recorded_at_stop(tmp_path: Path, backend: FakeBackend) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)
    backend.phase = SandboxPhase.ERROR

    await environment.stop(delete=True)

    (record_path,) = (tmp_path / TRIAL).glob(TERMINATION_GLOB)
    assert "out of memory" in json.loads(record_path.read_text())["detail"]


async def test_a_healthy_sandbox_leaves_no_termination_record(tmp_path: Path, backend: FakeBackend) -> None:
    environment = _environment(tmp_path)
    await environment.start(force_build=False)

    await environment.stop(delete=True)

    assert not list((tmp_path / TRIAL).glob(TERMINATION_GLOB))
