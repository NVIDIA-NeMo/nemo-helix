# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``AgentChannelBackendEnvironment``, the Harbor environment a taskset run's trials use on a sandbox backend.

A trial's sandbox there should get what it gets on OpenSandbox: resources, one thread per CPU, trust in the gateway's
CA, and the agent channel. A task is refused when the backend can only apply its platform's own network rules and the
profile doesn't accept them.
"""

import json
import shlex
from importlib.metadata import EntryPoint
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import pytest
from harbor.environments.base import ExecResult
from harbor.models.task.config import EnvironmentConfig, NetworkMode, NetworkPolicy
from harbor.models.trial.paths import TrialPaths
from nemo_evals.harbor import trial_sandbox
from nemo_evals.harbor.backend_environment import AgentChannelBackendEnvironment
from nemo_evals.harbor.setup_cleanup import SHELL
from nhx_sandbox import harbor_backend_environment
from nhx_sandbox.backends import registry
from nhx_sandbox.backends.local import LocalProcessBackend
from nhx_sandbox.backends.registry import ENTRY_POINT_GROUP
from nhx_sandbox.core.backend import PlatformEgress, WorkloadNeeds, capability_refusals
from nhx_sandbox.core.errors import UnsupportedOperation

IMAGE = "registry.invalid/task@sha256:" + "a" * 64
CHANNEL = "10.20.0.7"


class _RecordingEnvironment(AgentChannelBackendEnvironment):
    """Records the files it's asked to upload and the commands it's asked to run, and answers each with ``result``."""

    result = ExecResult(stdout="/etc/ssl/certs/ca-certificates.crt", return_code=0)

    @override
    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        """Record the upload, without a real sandbox."""
        self.uploads = [*getattr(self, "uploads", []), (str(source_path), target_path)]

    @override
    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        """Record the command and answer it with ``result``, without a real sandbox."""
        self.commands = [*getattr(self, "commands", []), (command, cwd, env)]
        return self.result


@pytest.fixture
def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Build the environment on a registered ``test-backend``, as Harbor's factory does: everything by keyword."""
    found = [EntryPoint(name="test-backend", value="tests.unused:create", group=ENTRY_POINT_GROUP)]
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep for ep in found if ep.group == group])

    def build(
        session_id: str = "trial-x__env",
        task: EnvironmentConfig | None = None,
        network: NetworkPolicy | None = None,
        **kwargs: Any,
    ) -> _RecordingEnvironment:
        """The environment Harbor's factory would build, with ``kwargs`` on top of a plain task."""
        (tmp_path / "env").mkdir(exist_ok=True)
        (tmp_path / "trial-x").mkdir(exist_ok=True)
        return _RecordingEnvironment(
            environment_dir=tmp_path / "env",
            environment_name="t",
            session_id=session_id,
            trial_paths=TrialPaths(trial_dir=tmp_path / "trial-x"),
            task_env_config=task or EnvironmentConfig(docker_image=IMAGE),
            network_policy=network,
            backend="test-backend",
            resolver_addresses=["10.96.0.10"],
            **kwargs,
        )

    return build


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
def test_the_agent_sandbox_takes_the_runs_overrides_and_starts_a_thread_per_cpu(make):
    """The run's overrides beat task.toml in the agent sandbox, and its thread count follows the CPUs it gets."""
    task = EnvironmentConfig(docker_image=IMAGE, cpus=2)
    environment = make(
        task=task, agent_resource_overrides={"cpus": 4}, sandbox_resource_defaults={"cpus": 1, "memory_mb": 1024}
    )

    resources = environment._resources()

    assert (resources.cpu, resources.memory_mib) == (4.0, 1024)
    assert environment._persistent_env["OMP_NUM_THREADS"] == "4"
    assert task.cpus == 2  # the task's own config is untouched


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
def test_a_separate_verifier_keeps_task_toml_s_resources(make):
    """The run's overrides size the agent sandbox only; a separate verifier keeps what task.toml asks for."""
    environment = make(
        session_id="trial-x__verifier__main",
        task=EnvironmentConfig(docker_image=IMAGE, cpus=1),
        agent_resource_overrides={"cpus": 4},
        sandbox_resource_defaults={"cpus": 1, "memory_mb": 2048},
    )
    assert environment._resources().cpu == 1.0


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
def test_the_agents_check_of_a_separate_verifier_sizes_it_as_a_verifier(make, tmp_path):
    """The agent's environment builds the verifier's from the trial's config, so the run's overrides skip it here too."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "task.toml").write_text(
        f'[environment]\ndocker_image = "{IMAGE}"\n\n[verifier.environment]\ndocker_image = "{IMAGE}"\ncpus = 1\n'
    )
    sizing = {"agent_resource_overrides": {"cpus": 4}, "sandbox_resource_defaults": {"cpus": 1, "memory_mb": 2048}}
    kwargs = {"backend": "test-backend", "resolver_addresses": ["10.96.0.10"], **sizing}
    environment = {
        "import_path": "nemo_evals.harbor.backend_environment:AgentChannelBackendEnvironment",
        "kwargs": kwargs,
    }
    agent = make(task=EnvironmentConfig(docker_image=IMAGE, cpus=2), **sizing)
    agent.trial_paths.config_path.write_text(
        json.dumps({"task": {"path": str(tmp_path)}, "trial_name": "trial-x", "environment": environment})
    )

    ((name, verifier),) = agent._separate_verifier_environments()

    assert name == "verifier"
    assert isinstance(verifier, AgentChannelBackendEnvironment)
    assert (verifier._resources().cpu, verifier._resources().memory_mib) == (1.0, 2048)
    assert agent._resources().cpu == 4.0


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
async def test_the_gateway_ca_is_uploaded_then_trusted_by_every_later_command(make, tmp_path):
    """The CA goes as a file, never in a command's environment, which a full bundle could outgrow."""
    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
    environment = make()

    await environment._trust_gateway_ca(str(ca))

    assert environment.uploads == [(str(ca), trial_sandbox.GATEWAY_CA)]
    ((command, cwd, env),) = environment.commands
    assert command == f"{SHELL} -c {shlex.quote(trial_sandbox.TRUST_GATEWAY_CA_SCRIPT)}"
    assert cwd == "/"
    assert "-----BEGIN" not in "".join(env.values())
    assert trial_sandbox.TRUST_GATEWAY_CA_ENV.items() <= env.items()
    assert trial_sandbox.TRUSTED_CA_ENV.items() <= environment._persistent_env.items()


@pytest.mark.allow_shared_patch(
    "nhx_sandbox.backends.registry.entry_points",
    "nhx_sandbox.harbor_backend_environment.SandboxBackendEnvironment.start",
    "nemo_evals.harbor.backend_environment.AgentChannelBackendEnvironment._trust_gateway_ca",
)
async def test_start_trusts_the_gateway_ca_only_when_the_run_gives_one(make, tmp_path, monkeypatch):
    """Starting the sandbox installs the gateway CA only when the run passes a CA file."""
    trusted: list[str] = []

    async def started(self: Any, force_build: bool) -> None:
        """Stand in for the base start, so no backend is needed."""
        pass

    async def trust(self: Any, ca_file: str) -> None:
        """Record which CA file the environment asked to trust."""
        trusted.append(ca_file)

    monkeypatch.setattr(harbor_backend_environment.SandboxBackendEnvironment, "start", started)
    monkeypatch.setattr(AgentChannelBackendEnvironment, "_trust_gateway_ca", trust)

    await make().start(force_build=False)
    await make(gateway_ca_file=str(tmp_path / "ca.crt")).start(force_build=False)

    assert trusted == [str(tmp_path / "ca.crt")]


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
def test_the_ca_directory_is_writable_only_when_the_run_gives_a_ca(make, tmp_path):
    """A backend that limits writes would otherwise refuse the CA bundles' directory."""
    assert trial_sandbox.TLS_DIR not in make()._writable_paths()
    assert trial_sandbox.TLS_DIR in make(gateway_ca_file=str(tmp_path / "ca.crt"))._writable_paths()


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
async def test_a_ca_that_cannot_be_installed_fails_the_trial(make, tmp_path):
    """A sandbox that can't install the CA fails the trial, and its commands aren't pointed at bundles that don't exist."""
    ca = tmp_path / "ca.crt"
    ca.write_text("pem")
    environment = make()
    environment.result = ExecResult(stderr="read-only file system", return_code=1)

    with pytest.raises(RuntimeError, match="Could not install the gateway CA.*read-only file system"):
        await environment._trust_gateway_ca(str(ca))
    assert "SSL_CERT_FILE" not in environment._persistent_env


def _backend(*, egress_per_sandbox: bool) -> Any:
    """A backend that only reports its capabilities, which is all ``_egress_for`` and the preflight read."""
    capabilities = LocalProcessBackend.capabilities.model_copy(
        update={"egress_per_sandbox": egress_per_sandbox, "sandbox_resolvers": ()}
    )
    return SimpleNamespace(capabilities=capabilities)


def _allowed(policy: Any) -> set[str]:
    """The hosts the policy allows."""
    return {rule.target for rule in policy.rules if rule.action == "allow"}


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
@pytest.mark.parametrize(
    ("network", "task_hosts"),
    [
        (NetworkPolicy(network_mode=NetworkMode.NO_NETWORK), set()),
        (NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["10.30.0.1"]), {"10.30.0.1"}),
    ],
)
async def test_a_closed_task_still_reaches_the_agent_channel(make, network, task_hosts):
    """A no-network or allowlist task can still reach the agent channel, plus any hosts of its own."""
    environment = make(network=network, agent_channel_hosts=[CHANNEL], trusted_allowed_hosts=["10.30.0.0/16", CHANNEL])

    policy = await environment._egress_for(_backend(egress_per_sandbox=True))

    assert {CHANNEL, *task_hosts} <= _allowed(policy)


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
async def test_a_public_task_gets_the_trusted_allowlist_whatever_the_channel(make):
    """The channel opens closed tasks; a public one already reaches the operator's hosts."""
    environment = make(agent_channel_hosts=[CHANNEL], trusted_allowed_hosts=["10.30.0.0/16"])
    policy = await environment._egress_for(_backend(egress_per_sandbox=True))
    allowed = _allowed(policy)
    assert "10.30.0.0/16" in allowed and CHANNEL not in allowed


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
def test_with_platform_egress_an_allowlist_task_is_refused(make):
    """No trusted hosts cover the task's own, so it's refused as the environment is built."""
    with pytest.raises(ValueError, match="pypi.org"):
        make(
            network=NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["pypi.org"]), platform_egress=True
        )


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
async def test_without_a_channel_a_no_network_task_reaches_nothing(make):
    """With no agent channel configured, a no-network sandbox is allowed no host at all."""
    environment = make(network=NetworkPolicy(network_mode=NetworkMode.NO_NETWORK))
    policy = await environment._egress_for(_backend(egress_per_sandbox=True))
    assert not _allowed(policy)


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
@pytest.mark.parametrize("mode", [NetworkMode.PUBLIC, NetworkMode.NO_NETWORK])
async def test_a_backend_with_one_set_of_rules_refuses_every_task_unless_the_profile_accepts_them(make, mode):
    """Rather than quietly giving the task a network its profile doesn't describe."""
    environment = make(network=NetworkPolicy(network_mode=mode), agent_channel_hosts=[CHANNEL])
    with pytest.raises(UnsupportedOperation, match="doesn't set platform_egress"):
        await environment._egress_for(_backend(egress_per_sandbox=False))


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
@pytest.mark.parametrize(("egress_per_sandbox", "refused"), [(False, False), (True, True)])
async def test_with_platform_egress_a_public_task_runs_only_on_a_backend_with_one_set_of_rules(
    make, egress_per_sandbox, refused
):
    """A public task asks for the platform's rules, which the backend's preflight accepts only from a backend that
    has nothing else to give; one that sets egress per sandbox refuses it before creating anything."""
    environment = make(platform_egress=True)
    backend = _backend(egress_per_sandbox=egress_per_sandbox)

    spec = await environment._spec(backend, ttl_s=None)

    assert isinstance(spec.egress, PlatformEgress)
    assert bool(capability_refusals(backend.capabilities, spec, WorkloadNeeds())) is refused


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
async def test_with_platform_egress_a_no_network_task_is_refused(make):
    """The platform's rules can't keep it closed, so it doesn't run. An allowlist task is refused sooner: with no
    trusted hosts, none of its own hosts are covered."""
    environment = make(network=NetworkPolicy(network_mode=NetworkMode.NO_NETWORK), platform_egress=True)
    with pytest.raises(UnsupportedOperation, match="network mode is no-network"):
        await environment._egress_for(_backend(egress_per_sandbox=True))


@pytest.mark.allow_shared_patch("nhx_sandbox.backends.registry.entry_points")
@pytest.mark.parametrize("hosts", [{"trusted_allowed_hosts": [CHANNEL]}, {"agent_channel_hosts": [CHANNEL]}])
def test_platform_egress_takes_no_hosts(make, hosts):
    """Under platform_egress nothing would apply trusted or channel hosts, so passing any is a configuration error."""
    with pytest.raises(ValueError, match="takes no trusted or channel hosts"):
        make(platform_egress=True, **hosts)
