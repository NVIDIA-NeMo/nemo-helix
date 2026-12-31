# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The agent channel for no-network and allowlist tasks, and the agent setup egress window."""

import asyncio
import ipaddress
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, override

import pytest
from harbor.environments.base import ExecResult
from harbor.models.task.config import EnvironmentConfig, NetworkMode, NetworkPolicy
from harbor.models.trial.paths import TrialPaths
from nemo_evals.harbor import opensandbox_environment, trial_sandbox
from nemo_evals.harbor.opensandbox_environment import AgentChannelOpenSandboxEnvironment
from nemo_evals.harbor.setup_egress_readiness import RESOLVE_HOSTS_SCRIPT, RESOLVE_TIMEOUT_SEC
from nhx_sandbox import egress
from nhx_sandbox.harbor_opensandbox_environment import NemoOpenSandboxEnvironment
from nhx_sandbox.opensandbox_policy import EgressVerificationError

IGW = "nemo-helix-api.ns.svc.cluster.local"


def _environment(
    mode: NetworkMode, channel: tuple[str, ...], trusted: tuple[str, ...] = (), allowed: tuple[str, ...] = ()
) -> Any:
    """The environment's egress state only; ``egress_policy`` reads nothing else."""
    environment = object.__new__(AgentChannelOpenSandboxEnvironment)
    environment._network_policy = NetworkPolicy(network_mode=mode, allowed_hosts=list(allowed))
    environment._agent_channel_hosts = channel
    environment._trusted_allowed_hosts = trusted
    environment._agent_setup_hosts = ()
    environment._resolver_addresses = None
    return environment


def _allowed(policy: Any) -> set[str]:
    return {rule.target for rule in policy.rules if rule.action == "allow"}


def test_no_network_without_channel_stays_deny_all():
    policy = _environment(NetworkMode.NO_NETWORK, ()).egress_policy()
    assert policy.default_action == "deny" and policy.rules == ()


def test_no_network_with_channel_allows_only_the_channel():
    policy = _environment(NetworkMode.NO_NETWORK, (IGW,), trusted=(IGW, "pypi.org")).egress_policy()
    assert policy.default_action == "deny"
    assert IGW in _allowed(policy) and "pypi.org" not in _allowed(policy)


def test_allowlist_tasks_get_their_own_hosts_and_the_channel_only():
    environment = _environment(
        NetworkMode.ALLOWLIST, (IGW,), trusted=(IGW, "pypi.org", "github.com"), allowed=("pypi.org",)
    )
    allowed = _allowed(environment.egress_policy())
    assert allowed & {IGW, "pypi.org", "github.com"} == {IGW, "pypi.org"}


def test_allowlist_without_channel_keeps_the_task_hosts():
    environment = _environment(NetworkMode.ALLOWLIST, (), trusted=(IGW, "pypi.org"), allowed=("pypi.org",))
    allowed = _allowed(environment.egress_policy())
    assert allowed & {IGW, "pypi.org"} == {"pypi.org"}


def _is_denied(policy: Any, address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return any(
        ip in network
        for network in (ipaddress.ip_network(rule.target) for rule in policy.rules if rule.action == "deny")
        if network.version == ip.version
    )


@pytest.mark.parametrize("address", ["10.0.0.51", "169.254.169.254"])
def test_a_host_narrowed_from_a_wildcard_keeps_the_private_denies(monkeypatch, address):
    """The task's host is allowed by name only; the operator's channel host still gets its carve-out."""
    answers = {"internal.attacker.com": address, IGW: "10.0.0.60"}
    monkeypatch.setattr(
        egress, "_resolve_host", lambda target: (ipaddress.ip_network(answers[target]),) if target in answers else ()
    )
    environment = _environment(NetworkMode.ALLOWLIST, (IGW,), trusted=("*.com",), allowed=("internal.attacker.com",))
    environment._agent_setup_hosts = ("registry.npmjs.org",)

    policy = environment.egress_policy()
    opened = opensandbox_environment.build_egress_policy(
        environment._egress_allowlist(
            (*_allowed(policy), *environment._agent_setup_hosts),
            extra_operator_hosts=environment._agent_setup_hosts,
        )
    )

    for built in (policy, opened):
        assert {"internal.attacker.com"} <= _allowed(built)
        assert _is_denied(built, address)
        assert not _is_denied(built, "10.0.0.60")


def test_a_task_naming_a_setup_host_gets_no_carve_out_from_the_closed_policy(monkeypatch):
    """Setup hosts are trusted for the window only, so a task naming one under a wildcard is name-only."""
    monkeypatch.setattr(
        egress,
        "_resolve_host",
        lambda target: (ipaddress.ip_network("10.77.0.9"),) if target == "registry.corp.example" else (),
    )
    environment = _environment(
        NetworkMode.ALLOWLIST, (IGW,), trusted=("*.corp.example",), allowed=("registry.corp.example",)
    )
    environment._agent_setup_hosts = ("registry.corp.example",)

    policy = environment.egress_policy()
    assert {"registry.corp.example"} <= _allowed(policy)
    assert _is_denied(policy, "10.77.0.9")


def test_public_tasks_keep_the_profile_allowlist():
    policy = _environment(NetworkMode.PUBLIC, (IGW,), trusted=(IGW, "pypi.org")).egress_policy()
    assert {IGW, "pypi.org"} <= _allowed(policy)


SETUP = ("registry.npmjs.org", "*.pypi.org")


class _FakeSandbox:
    """The live sandbox's egress API: deny by default, rules keyed by target, as the sidecar keeps them."""

    def __init__(self, rules: tuple[Any, ...], calls: list[str]) -> None:
        self.rules = {rule.target: rule.action for rule in rules}
        self.calls = calls

    async def get_egress_policy(self) -> Any:
        rules = [SimpleNamespace(action=action, target=target) for target, action in self.rules.items()]
        return SimpleNamespace(default_action="deny", egress=rules)

    async def delete_egress_rules(self, targets: list[str]) -> None:
        self.calls.append("delete")
        for target in targets:
            self.rules.pop(target, None)

    async def patch_egress_rules(self, rules: list[Any]) -> None:
        self.calls.append("patch")
        self.rules.update({rule.target: rule.action for rule in rules})


class _SetupWindowEnvironment(AgentChannelOpenSandboxEnvironment):
    """The window's collaborators: a fake sidecar and an exec that records cleanup commands."""

    calls: list[str]
    execs: list[tuple[str, dict[str, Any]]]
    kill_exit: int
    unresolved: tuple[str, ...]
    #: What the host check does instead of answering: raise this, or hang.
    resolve_fails: Exception | Literal["hang"] | None

    @override
    async def _exec_cleanup(self, script: str, *, timeout_sec: int | None = None, **env: str) -> ExecResult:
        command = f"{opensandbox_environment.SHELL} -c {script}"
        self.execs.append(
            (command, {"env": {"PATH": opensandbox_environment.SYSTEM_PATH, **env}, "timeout": timeout_sec})
        )
        if script == RESOLVE_HOSTS_SCRIPT:
            self.calls.append("resolve")
            if self.resolve_fails == "hang":
                await asyncio.Event().wait()
            if isinstance(self.resolve_fails, Exception):
                raise self.resolve_fails
            unresolved = [host for host in env["HOSTS"].split() if host in self.unresolved]
            return ExecResult(stdout="".join(f"{host}\n" for host in unresolved), return_code=1 if unresolved else 0)
        if "kill -9" in command:
            self.calls.append("kill")
            return ExecResult(stdout="", stderr="could not kill: 9", return_code=self.kill_exit)
        self.calls.append("list")
        return ExecResult(stdout="1:100\n7:200\n", stderr="", return_code=0)


def _setup_environment(
    monkeypatch,
    *,
    mode: NetworkMode = NetworkMode.NO_NETWORK,
    setup: tuple[str, ...] = SETUP,
    kill_exit: int = 0,
    trusted: tuple[str, ...] = ("registry.npmjs.org",),
    allowed: tuple[str, ...] = (),
    answers: dict[str, str] | None = None,
) -> _SetupWindowEnvironment:
    monkeypatch.setattr(opensandbox_environment, "network_rules", lambda rules: list(rules))
    answers = answers or {}  # no DNS from unit tests
    monkeypatch.setattr(
        egress, "_resolve_host", lambda target: (ipaddress.ip_network(answers[target]),) if target in answers else ()
    )
    environment = object.__new__(_SetupWindowEnvironment)
    environment._network_policy = NetworkPolicy(network_mode=mode, allowed_hosts=list(allowed))
    environment._agent_channel_hosts = (IGW,)
    environment._agent_setup_hosts = setup
    environment._trusted_allowed_hosts = trusted
    environment._allow_task_egress_extension = False
    environment._resolver_addresses = ()
    environment._egress_verification = "strict"
    environment._services = None
    environment.session_id = "s"
    environment.logger = logging.getLogger("test")
    environment.calls = []
    environment.execs = []
    environment.kill_exit = kill_exit
    environment.unresolved = ()
    environment.resolve_fails = None
    environment._sandbox = _FakeSandbox(environment.egress_policy().rules, environment.calls)
    return environment


def _allowed_now(environment: Any) -> set[str]:
    return {target for target, action in environment._sandbox.rules.items() if action == "allow"}


async def test_setup_window_opens_the_setup_hosts_only_inside_the_block(monkeypatch):
    environment = _setup_environment(monkeypatch)
    assert _allowed_now(environment) == {IGW}
    async with environment.agent_setup_egress():
        assert _allowed_now(environment) == {IGW, *SETUP}
    assert _allowed_now(environment) == {IGW}
    # Processes are listed before opening; the setup hosts must resolve before the block runs; rules leave
    # before leftovers are killed, so nothing reconnects.
    assert environment.calls == ["list", "patch", "resolve", "delete", "kill"]


async def test_only_the_setup_hostnames_are_looked_up(monkeypatch):
    environment = _setup_environment(monkeypatch, setup=("registry.npmjs.org", "*.pypi.org", "10.77.0.9"))
    async with environment.agent_setup_egress():
        pass
    resolve_env = next(kwargs["env"] for command, kwargs in environment.execs if "getent" in command)
    assert resolve_env["HOSTS"] == "registry.npmjs.org"


async def test_a_setup_host_that_does_not_resolve_is_logged_and_setup_still_runs(monkeypatch, caplog):
    """The hosts serve every agent on the profile; one this agent doesn't need mustn't stop its setup."""
    environment = _setup_environment(monkeypatch, setup=("registry.npmjs.org", "astral.sh"))
    environment.unresolved = ("astral.sh",)
    ran = False
    with caplog.at_level(logging.WARNING):
        async with environment.agent_setup_egress():
            ran = True
    assert ran
    assert "astral.sh did not resolve" in caplog.text
    assert environment.calls == ["list", "patch", "resolve", "delete", "kill"]


async def test_the_host_check_is_bounded_in_the_sandbox(monkeypatch):
    environment = _setup_environment(monkeypatch)
    async with environment.agent_setup_egress():
        pass
    (timeout,) = [kwargs["timeout"] for command, kwargs in environment.execs if "getent" in command]
    assert timeout == RESOLVE_TIMEOUT_SEC


@pytest.mark.parametrize("failure", [ConnectionError("execd unreachable"), "hang"], ids=["raises", "hangs"])
async def test_a_host_check_that_fails_or_hangs_is_logged_and_setup_still_runs(monkeypatch, caplog, failure):
    """A failed or stuck check is only a warning: setup runs, inside the window, which then closes as usual."""
    monkeypatch.setattr(opensandbox_environment, "RESOLVE_TIMEOUT_SEC", 0)
    monkeypatch.setattr(opensandbox_environment, "_RESOLVE_TIMEOUT_SLACK_SEC", 0.05)
    environment = _setup_environment(monkeypatch)
    environment.resolve_fails = failure
    ran = False
    with caplog.at_level(logging.WARNING):
        async with asyncio.timeout(5):
            async with environment.agent_setup_egress():
                ran = _allowed_now(environment) == {IGW, *SETUP}
    assert ran and _allowed_now(environment) == {IGW}
    assert "running agent setup anyway" in caplog.text
    assert environment.calls == ["list", "patch", "resolve", "delete", "kill"]


async def test_setup_window_closes_when_setup_fails(monkeypatch):
    environment = _setup_environment(monkeypatch)
    with pytest.raises(RuntimeError, match="install failed"):
        async with environment.agent_setup_egress():
            raise RuntimeError("install failed")
    assert _allowed_now(environment) == {IGW}
    assert environment.calls[-2:] == ["delete", "kill"]


async def test_cleanup_keeps_the_processes_from_before_setup_and_ignores_the_task_path(monkeypatch):
    environment = _setup_environment(monkeypatch)
    async with environment.agent_setup_egress():
        pass
    command, kwargs = environment.execs[-1]
    assert command.startswith("/bin/sh -c ")
    assert kwargs["env"] == {"PATH": opensandbox_environment.SYSTEM_PATH, "KEEP": "1:100 7:200"}


async def test_a_process_that_survives_the_kill_fails_the_trial(monkeypatch):
    environment = _setup_environment(monkeypatch, kill_exit=1)
    with pytest.raises(RuntimeError, match="could not stop processes left by agent setup"):
        async with environment.agent_setup_egress():
            pass
    assert _allowed_now(environment) == {IGW}  # the hosts were removed before the kill was attempted


@pytest.mark.parametrize(
    ("verification", "error"),
    [
        # Strict verification of the closed policy already rejects the setup hosts the sidecar kept.
        ("strict", "allows 2 egress target"),
        # The dedicated check still catches them when only the default action is verified.
        ("default_action", "still allows"),
    ],
)
async def test_setup_window_fails_when_the_sidecar_keeps_a_setup_host(monkeypatch, verification, error):
    environment = _setup_environment(monkeypatch)
    environment._egress_verification = verification

    async def ignore_delete(targets: list[str]) -> None:
        return None

    monkeypatch.setattr(environment._sandbox, "delete_egress_rules", ignore_delete)
    with pytest.raises(EgressVerificationError, match=error):
        async with environment.agent_setup_egress():
            pass


async def test_a_setup_host_the_task_already_allows_is_left_in_place(monkeypatch):
    environment = _setup_environment(monkeypatch, mode=NetworkMode.PUBLIC)
    before = _allowed_now(environment)
    assert {"registry.npmjs.org"} <= before  # the trusted allowlist already has it
    async with environment.agent_setup_egress():
        assert "*.pypi.org" in _allowed_now(environment)
    assert _allowed_now(environment) == before


async def test_without_setup_hosts_the_window_does_nothing(monkeypatch):
    environment = _setup_environment(monkeypatch, setup=())
    async with environment.agent_setup_egress():
        pass
    assert environment.calls == []


async def test_with_verification_off_the_window_does_nothing(monkeypatch):
    """A sandbox with no egress sidecar has no policy to open the setup hosts in, or to close them again."""
    environment = _setup_environment(monkeypatch)
    environment._egress_verification = "off"
    async with environment.agent_setup_egress():
        pass
    assert environment.calls == []
    assert environment.execs == []


def test_a_task_cannot_claim_the_setup_hosts(monkeypatch):
    """The setup hosts are operator config for the window only; a task allowlist naming them is still checked."""
    environment = _setup_environment(monkeypatch)
    with pytest.raises(ValueError, match="trusted allowlist"):
        environment.validate_network_policy_support(
            NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["*.pypi.org"])
        )
    assert not environment.capabilities.dynamic_network_policy


def _denied_networks(environment: Any) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    return [
        ipaddress.ip_network(target)
        for target, action in environment._sandbox.rules.items()
        if action == "deny" and "/" in target
    ]


async def test_a_private_setup_host_is_carved_out_of_the_deny_ranges(monkeypatch):
    """An internal mirror on a private address must be reachable during setup, then denied again."""
    environment = _setup_environment(monkeypatch, setup=("10.77.0.9",))
    registry = ipaddress.ip_address("10.77.0.9")
    assert any(registry in network for network in _denied_networks(environment))
    async with environment.agent_setup_egress():
        assert "10.77.0.9" in _allowed_now(environment)
        assert not any(registry in network for network in _denied_networks(environment))
    assert "10.77.0.9" not in _allowed_now(environment)
    assert any(registry in network for network in _denied_networks(environment))


async def test_a_task_naming_a_private_setup_host_reaches_it_only_during_setup(monkeypatch):
    """A task may narrow a wildcard to the setup hostname, but that must not keep its address open."""
    environment = _setup_environment(
        monkeypatch,
        mode=NetworkMode.ALLOWLIST,
        setup=("registry.corp.example",),
        trusted=("*.corp.example",),
        allowed=("registry.corp.example",),
        answers={"registry.corp.example": "10.77.0.9"},
    )
    registry = ipaddress.ip_address("10.77.0.9")
    assert any(registry in network for network in _denied_networks(environment))  # before setup: denied
    async with environment.agent_setup_egress():
        assert not any(registry in network for network in _denied_networks(environment))  # during: allowed
    assert {"registry.corp.example"} <= _allowed_now(environment)  # the task still has it by name
    assert any(registry in network for network in _denied_networks(environment))  # after setup: denied


@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError], ids=["cancelled", "failed"])
async def test_a_close_that_does_not_finish_refuses_every_later_command(monkeypatch, failure):
    """Harbor collects task artifacts after a failed setup; they must not run while the hosts may be open."""
    environment = _setup_environment(monkeypatch)

    async def interrupted_delete(targets: list[str]) -> None:
        raise failure("interrupted")

    monkeypatch.setattr(environment._sandbox, "delete_egress_rules", interrupted_delete)
    with pytest.raises(failure):
        async with environment.agent_setup_egress():
            pass
    with pytest.raises(RuntimeError, match="did not close cleanly"):
        await environment.exec("cat /app/answer")


async def test_commands_run_normally_while_the_window_is_open_and_after_it_closes(monkeypatch):
    environment = _setup_environment(monkeypatch)
    ran: list[str] = []

    async def parent_exec(self, command: str, **kwargs: Any) -> ExecResult:
        ran.append(command)
        return ExecResult(stdout="", stderr="", return_code=0)

    monkeypatch.setattr(NemoOpenSandboxEnvironment, "exec", parent_exec)
    async with environment.agent_setup_egress():
        await environment.exec("apt-get install -y curl")
    await environment.exec("run the agent")
    assert ran == ["apt-get install -y curl", "run the agent"]


class _GatewayCAEnvironment(AgentChannelOpenSandboxEnvironment):
    """A sandbox that records its uploads and root shell commands. The shell answers with ``result``."""

    uploads: list[tuple[str, str]]
    scripts: list[tuple[str, dict[str, str]]]
    script_env: list[dict[str, str]]
    result: ExecResult

    @override
    async def upload_file(self, source_path: Any, target_path: str) -> None:
        self.uploads.append((str(source_path), target_path))

    @override
    async def _exec_cleanup(self, script: str, *, timeout_sec: int | None = None, **env: str) -> ExecResult:
        self.scripts.append((script, env))
        self.script_env.append({**self._persistent_env, **env})
        return self.result


def _gateway_ca_environment(result: ExecResult) -> _GatewayCAEnvironment:
    environment = object.__new__(_GatewayCAEnvironment)
    environment._persistent_env = {"PATH": "/agent/bin:/usr/bin"}
    environment.session_id = "s"
    environment.logger = logging.getLogger("test")
    environment.uploads = []
    environment.scripts = []
    environment.script_env = []
    environment.result = result
    return environment


async def test_every_later_command_trusts_the_gateway_ca_alongside_the_roots_it_trusted():
    """Each variable names its own bundle: the roots it named before, else the image's, plus the gateway CA.

    The files live under /tmp, which a non-root image's commands can write; they can't write /etc.
    """
    environment = _gateway_ca_environment(ExecResult(stdout="/etc/ssl/certs/ca-certificates.crt", return_code=0))

    await environment._trust_gateway_ca("/etc/nhx/ca.crt")

    assert environment.uploads == [("/etc/nhx/ca.crt", "/tmp/nemo-helix-tls/gateway-ca.pem")]
    assert environment.scripts == [
        (
            opensandbox_environment.TRUST_GATEWAY_CA_SCRIPT,
            {
                "GATEWAY_CA": "/tmp/nemo-helix-tls/gateway-ca.pem",
                "CA_BUNDLE": "/tmp/nemo-helix-tls/ca-bundle.pem",
                "REQUESTS_CA_BUNDLE_OUT": "/tmp/nemo-helix-tls/requests-ca-bundle.pem",
                "CURL_CA_BUNDLE_OUT": "/tmp/nemo-helix-tls/curl-ca-bundle.pem",
                "NODE_EXTRA_CA_CERTS_OUT": "/tmp/nemo-helix-tls/node-extra-ca-certs.pem",
            },
        )
    ]
    assert environment._persistent_env == {
        "PATH": "/agent/bin:/usr/bin",
        "SSL_CERT_FILE": "/tmp/nemo-helix-tls/ca-bundle.pem",
        "REQUESTS_CA_BUNDLE": "/tmp/nemo-helix-tls/requests-ca-bundle.pem",
        "CURL_CA_BUNDLE": "/tmp/nemo-helix-tls/curl-ca-bundle.pem",
        "NODE_EXTRA_CA_CERTS": "/tmp/nemo-helix-tls/node-extra-ca-certs.pem",
    }


async def test_the_ca_script_sees_the_trust_settings_the_task_set():
    """The script reads SSL_CERT_FILE, REQUESTS_CA_BUNDLE, CURL_CA_BUNDLE and NODE_EXTRA_CA_CERTS to keep what they name.

    Pointing them at the new bundles before it runs would make each bundle start from itself.
    """
    environment = _gateway_ca_environment(ExecResult(stdout="/task/roots.pem", return_code=0))
    task = {
        "SSL_CERT_FILE": "/task/roots.pem",
        "REQUESTS_CA_BUNDLE": "/task/requests.pem",
        "CURL_CA_BUNDLE": "/task/curl.pem",
        "NODE_EXTRA_CA_CERTS": "/task/node.pem",
    }
    environment._persistent_env.update(task)

    await environment._trust_gateway_ca("/etc/nhx/ca.crt")

    assert task.items() <= environment.script_env[0].items()


async def test_an_image_without_a_ca_bundle_is_warned_about(caplog):
    """Its commands can reach the gateway but no other HTTPS host, so the operator has to fix the image."""
    environment = _gateway_ca_environment(ExecResult(stdout="", return_code=0))

    with caplog.at_level(logging.WARNING):
        await environment._trust_gateway_ca("/etc/nhx/ca.crt")

    assert "has no CA bundle" in caplog.text
    assert environment._persistent_env["SSL_CERT_FILE"] == trial_sandbox.CA_BUNDLE


async def test_a_ca_that_cannot_be_installed_fails_the_trial():
    """Running on without it would fail every gateway call with a TLS error instead of naming the cause."""
    environment = _gateway_ca_environment(ExecResult(stdout="", stderr="cat: permission denied", return_code=1))

    with pytest.raises(RuntimeError, match="permission denied"):
        await environment._trust_gateway_ca("/etc/nhx/ca.crt")

    assert "SSL_CERT_FILE" not in environment._persistent_env


@pytest.mark.parametrize(("ca_file", "installs"), [("/etc/nhx/ca.crt", 1), (None, 0)], ids=["ca", "no-ca"])
async def test_the_gateway_ca_is_installed_after_the_sandbox_starts(monkeypatch, ca_file, installs):
    environment = _gateway_ca_environment(ExecResult(stdout="/etc/ssl/cert.pem", return_code=0))
    environment._gateway_ca_file = ca_file
    started: list[bool] = []

    async def parent_start(self: Any, force_build: bool) -> None:
        started.append(force_build)

    monkeypatch.setattr(NemoOpenSandboxEnvironment, "start", parent_start)

    await environment.start(force_build=False)

    assert started == [False]
    assert len(environment.scripts) == installs


def _sized_environment(tmp_path: Path, **task: Any) -> AgentChannelOpenSandboxEnvironment:
    """An agent sandbox for a task with ``task`` in its ``[environment]``; nothing is created."""
    environment_dir = tmp_path / "environment"
    environment_dir.mkdir(exist_ok=True)
    return AgentChannelOpenSandboxEnvironment(
        environment_dir=environment_dir,
        environment_name="tb",
        session_id="tb__abc",
        trial_paths=TrialPaths(trial_dir=tmp_path / "tb__abc"),
        task_env_config=EnvironmentConfig(docker_image="registry.example/tb:1", **task),
        domain="opensandbox.example",
        api_key="",
        sandbox_resource_defaults={"cpus": 1},
    )


@pytest.mark.parametrize(("task", "threads"), [({"cpus": 4}, "4"), ({}, "1")], ids=["task", "default"])
def test_openmp_threads_match_the_cpu_limit(tmp_path, task, threads):
    """The sandbox sees every node CPU, so PyTorch and BLAS would otherwise start a thread per one of them."""
    assert _sized_environment(tmp_path, **task)._persistent_env["OMP_NUM_THREADS"] == threads


def test_the_task_can_set_its_own_openmp_threads(tmp_path):
    environment = _sized_environment(tmp_path, cpus=4, env={"OMP_NUM_THREADS": "1"})
    assert environment._persistent_env["OMP_NUM_THREADS"] == "1"
