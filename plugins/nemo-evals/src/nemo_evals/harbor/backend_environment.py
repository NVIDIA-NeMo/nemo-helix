# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The sandbox backend environment task Jobs run trials in: nhx-sandbox's environment plus an agent channel.

It gives a run's sandboxes what the OpenSandbox environment (``nemo_evals.harbor.opensandbox_environment``) gives
them, on whichever registered sandbox backend the run's profile names:

- Each sandbox is sized as submit checked it: ``agent_resource_overrides`` in the agent sandbox only, then
  task.toml, then ``sandbox_resource_defaults``.
- Programs start one thread per CPU the sandbox may use, not per CPU of the machine it runs on.
- With ``gateway_ca_file``, every command trusts the gateway's CA alongside the roots it trusted already. The CA
  is written from a command rather than uploaded, since a backend may only take uploads under its workspace, and
  its directory is among the paths the sandbox must let commands write.
- On a backend that sets egress per sandbox, a no-network or allowlist task's sandbox may also reach
  ``agent_channel_hosts`` (the inference gateway), so an agent running in it can call its model.
- The platform's own network rules apply only when the operator chose them, with ``platform_egress``. Then a
  public task runs under them, whatever the backend could do, and other network modes are refused, since nothing
  would enforce them. Without it, a backend that applies its platform's rules to every sandbox refuses every task,
  rather than quietly giving it a network the profile doesn't describe.

It has no agent setup egress window: a backend fixes a sandbox's egress when it creates it, so an agent installs
itself under the sandbox's own rules.
"""

from __future__ import annotations

import asyncio
import shlex
from pathlib import Path
from typing import Any, override

from harbor.models.task.config import NetworkMode
from harbor.models.trial.config import ResourceMode
from nemo_evals.harbor.setup_cleanup import SHELL, SYSTEM_PATH
from nemo_evals.harbor.trial_sandbox import (
    NO_SYSTEM_CA_BUNDLE,
    TLS_DIR,
    TRUST_GATEWAY_CA_ENV,
    TRUST_GATEWAY_CA_SCRIPT,
    TRUSTED_CA_ENV,
    limit_cpu_threads,
    size_trial_sandbox,
)
from nhx_sandbox.core.backend import PlatformEgress, SandboxBackend
from nhx_sandbox.core.errors import UnsupportedOperation
from nhx_sandbox.egress import EgressAllowlist, EgressPolicy, build_egress_policy
from nhx_sandbox.harbor_backend_environment import SandboxBackendEnvironment

# Writes the CA from the environment, then builds the bundles every later command trusts.
WRITE_AND_TRUST_GATEWAY_CA_SCRIPT = (
    'mkdir -p "${GATEWAY_CA%/*}"\nprintf \'%s\\n\' "$GATEWAY_CA_PEM" > "$GATEWAY_CA"\n' + TRUST_GATEWAY_CA_SCRIPT
)


class AgentChannelBackendEnvironment(SandboxBackendEnvironment):
    """``SandboxBackendEnvironment`` sized, threaded and trusting as a run's sandboxes are, with an agent channel."""

    def __init__(
        self,
        *args: Any,
        agent_channel_hosts: list[str] | None = None,
        agent_resource_overrides: dict[str, int] | None = None,
        sandbox_resource_defaults: dict[str, int] | None = None,
        gateway_ca_file: str | None = None,
        platform_egress: bool = False,
        **kwargs: Any,
    ) -> None:
        if platform_egress and (kwargs.get("trusted_allowed_hosts") or agent_channel_hosts):
            raise ValueError(
                "platform_egress uses the platform's network rules, so it takes no trusted or channel hosts"
            )
        self._agent_channel_hosts = tuple(agent_channel_hosts or ())
        self._platform_egress = platform_egress
        self._gateway_ca_file = gateway_ca_file
        if gateway_ca_file is not None:
            # A backend that limits writes refuses any other path, and the CA bundles are written there.
            kwargs["extra_writable_paths"] = [*(kwargs.get("extra_writable_paths") or ()), TLS_DIR]
        # Harbor's factory passes these as keywords.
        size_trial_sandbox(kwargs, agent_resource_overrides, sandbox_resource_defaults)
        super().__init__(*args, **kwargs)
        limit_cpu_threads(self._persistent_env, self._resource_limit_value("cpu", auto_mode=ResourceMode.LIMIT))

    @override
    async def start(self, force_build: bool) -> None:
        await super().start(force_build)
        if self._gateway_ca_file is not None:
            await self._trust_gateway_ca(self._gateway_ca_file)

    async def _trust_gateway_ca(self, ca_file: str) -> None:
        """Make every later command trust ``ca_file`` alongside the roots it trusted already."""
        # The certificate is public: it's what lets a sandbox check the gateway is genuine.
        pem = (await asyncio.to_thread(Path(ca_file).read_text)).strip()
        result = await self.exec(
            f"{SHELL} -c {shlex.quote(WRITE_AND_TRUST_GATEWAY_CA_SCRIPT)}",
            cwd="/",
            env={"PATH": SYSTEM_PATH, "GATEWAY_CA_PEM": pem, **TRUST_GATEWAY_CA_ENV},
        )
        if result.return_code != 0:
            raise RuntimeError(
                f"Could not install the gateway CA in {self.session_id}'s sandbox (exit {result.return_code}): "
                f"{(result.stderr or result.stdout or '').strip()[-2000:]}"
            )
        if not (result.stdout or "").strip():
            self.logger.warning(NO_SYSTEM_CA_BUNDLE, self.session_id)
        self._persistent_env.update(TRUSTED_CA_ENV)

    @override
    async def _egress_for(self, backend: SandboxBackend) -> EgressPolicy | PlatformEgress:
        """The platform's rules when the operator chose them; otherwise per-sandbox rules, with the agent channel.

        Raises:
            UnsupportedOperation: The task's network mode can't be enforced under the platform's rules, or the
                backend can only apply its platform's rules and the operator didn't choose them.
        """
        mode = self._network_policy.network_mode
        if self._platform_egress:
            if mode != NetworkMode.PUBLIC:
                raise UnsupportedOperation(
                    f"This task can't run on this sandbox profile: its network mode is {mode.value}, and the profile "
                    "uses the platform's network rules (platform_egress), which can't enforce that"
                )
            return PlatformEgress(reason="the sandbox profile uses the platform's network rules (platform_egress)")
        if not backend.capabilities.egress_per_sandbox:
            raise UnsupportedOperation(
                f"This task can't run on the {self._backend_name} sandbox backend: it applies its platform's network "
                "rules to every sandbox, and the sandbox profile doesn't set platform_egress to accept them"
            )
        if mode == NetworkMode.PUBLIC or not self._agent_channel_hosts:
            return await super()._egress_for(backend)
        # In a thread, because every trial shares one event loop and a slow DNS lookup would stall them all.
        return await asyncio.to_thread(self._channel_policy, backend.capabilities.sandbox_resolvers)

    def _channel_policy(self, backend_resolvers: tuple[str, ...] | None) -> EgressPolicy:
        """The task's own hosts, narrowed as usual, plus the channel's, which the operator trusts."""
        task_hosts = (
            tuple(self._network_policy.allowed_hosts)
            if self._network_policy.network_mode == NetworkMode.ALLOWLIST
            else ()
        )
        allowlist = self._egress_allowlist(task_hosts, backend_resolvers)
        return build_egress_policy(
            EgressAllowlist(
                targets=(*allowlist.targets, *self._agent_channel_hosts),
                name_only_targets=allowlist.name_only_targets,
                resolver_addresses=allowlist.resolver_addresses,
            )
        )
