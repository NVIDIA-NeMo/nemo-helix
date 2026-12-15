# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Harbor environment a taskset run's trials use when its sandbox profile names a sandbox backend.

nhx-sandbox's ``SandboxBackendEnvironment`` runs a Harbor trial on any registered backend. This subclass adds what
NeMo Evals gives every trial on OpenSandbox (see ``nemo_evals.harbor.opensandbox_environment``), so a task behaves
the same wherever it runs:

- **Sizing:** each sandbox gets the resources submit checked: the run's overrides (agent sandbox only), then
  ``task.toml``, then the profile's defaults.
- **Threads:** programs start one thread per CPU the sandbox may use, not one per CPU of the machine under it.
- **Gateway CA:** when the run gives one, every command trusts the inference gateway's CA as well as the roots it
  trusted already.
- **Agent channel:** a ``no-network`` or ``allowlist`` task may still reach the inference gateway, so an agent in
  the sandbox can call its model.
- **Platform network rules:** some backends can only apply their own platform's network rules to every sandbox.
  Such a backend runs a task only when the profile accepts those rules (``platform_egress``), and then only a
  ``public`` task, since nothing would keep a closed task closed. Without that, it refuses every task rather than
  quietly giving it a network the profile doesn't describe.

Unlike on OpenSandbox, there's no setup window that opens extra hosts while an agent installs itself: a backend
fixes a sandbox's egress when it creates it, so the agent installs under the sandbox's own rules.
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

#: Writes the CA from an environment variable, then builds the bundles every later command trusts. The CA travels
#: in the command rather than as an upload, because a backend may only accept uploads under its workspace. It stops
#: at the first failure, so a CA it can't overwrite never lets it build the bundles from an old one and succeed.
WRITE_AND_TRUST_GATEWAY_CA_SCRIPT = (
    'set -e\nmkdir -p "${GATEWAY_CA%/*}"\nprintf \'%s\\n\' "$GATEWAY_CA_PEM" > "$GATEWAY_CA"\n'
    + TRUST_GATEWAY_CA_SCRIPT
)


class AgentChannelBackendEnvironment(SandboxBackendEnvironment):
    """A trial's sandbox on a registered backend, set up the way NeMo Evals sets up every trial's sandbox."""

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
        """Take the run's settings on top of ``SandboxBackendEnvironment``'s, as Harbor's factory passes them.

        Args:
            agent_channel_hosts: Hosts a ``no-network`` or ``allowlist`` task may still reach, for its agent's model.
            agent_resource_overrides: The run's resource overrides, for the agent sandbox only.
            sandbox_resource_defaults: Resources for any sandbox whose ``task.toml`` sets none.
            gateway_ca_file: The inference gateway's CA, for every command in the sandbox to trust.
            platform_egress: Whether the profile accepts its platform's own network rules.

        Raises:
            ValueError: ``platform_egress`` is set along with hosts it would never apply.
        """
        if platform_egress and (kwargs.get("trusted_allowed_hosts") or agent_channel_hosts):
            raise ValueError(
                "platform_egress uses the platform's network rules, so it takes no trusted or channel hosts"
            )

        self._agent_channel_hosts = tuple(agent_channel_hosts or ())
        self._platform_egress = platform_egress
        self._gateway_ca_file = gateway_ca_file

        # A backend that limits writes refuses any path it isn't told about, and the CA bundles are written here.
        if gateway_ca_file is not None:
            kwargs["extra_writable_paths"] = [*(kwargs.get("extra_writable_paths") or ()), TLS_DIR]

        size_trial_sandbox(kwargs, agent_resource_overrides, sandbox_resource_defaults)
        super().__init__(*args, **kwargs)

        limit_cpu_threads(self._persistent_env, self._resource_limit_value("cpu", auto_mode=ResourceMode.LIMIT))

    @override
    async def start(self, force_build: bool) -> None:
        """Start the sandbox, then make its commands trust the gateway's CA when the run gives one."""
        await super().start(force_build)

        if self._gateway_ca_file is not None:
            await self._trust_gateway_ca(self._gateway_ca_file)

    async def _trust_gateway_ca(self, ca_file: str) -> None:
        """Make every later command trust ``ca_file`` alongside the roots it trusted already.

        Raises:
            RuntimeError: The sandbox couldn't write the CA or build the bundles.
        """
        # The certificate is public: it's what lets the sandbox check that the gateway is genuine.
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

        # The script prints the system bundle it built on, or nothing when the image has none.
        if not (result.stdout or "").strip():
            self.logger.warning(NO_SYSTEM_CA_BUNDLE, self.session_id)

        self._persistent_env.update(TRUSTED_CA_ENV)

    @override
    async def _egress_for(self, backend: SandboxBackend) -> EgressPolicy | PlatformEgress:
        """The network rules this sandbox gets: the platform's when the profile accepts them, otherwise its own.

        Raises:
            UnsupportedOperation: The profile uses the platform's rules and the task isn't ``public``, or the
                backend can only apply its platform's rules and the profile doesn't accept them.
        """
        mode = self._network_policy.network_mode

        # The profile accepts the platform's rules: only a public task can run under them as it asks.
        if self._platform_egress:
            if mode != NetworkMode.PUBLIC:
                raise UnsupportedOperation(
                    f"This task can't run on this sandbox profile: its network mode is {mode.value}, and the profile "
                    "uses the platform's network rules (platform_egress), which can't enforce that"
                )
            return PlatformEgress(reason="the sandbox profile uses the platform's network rules (platform_egress)")

        # The profile expects its own rules, so a backend that can't apply them per sandbox can't run the task.
        if not backend.capabilities.egress_per_sandbox:
            raise UnsupportedOperation(
                f"This task can't run on the {self._backend_name} sandbox backend: it applies its platform's network "
                "rules to every sandbox, and the sandbox profile doesn't set platform_egress to accept them"
            )

        # A public task, or a closed one with no channel to add, gets the base environment's rules unchanged.
        if mode == NetworkMode.PUBLIC or not self._agent_channel_hosts:
            return await super()._egress_for(backend)

        # Building the rules resolves hostnames. Every trial shares one event loop, so a slow lookup goes to a thread.
        return await asyncio.to_thread(self._channel_policy, backend.capabilities.sandbox_resolvers)

    def _channel_policy(self, backend_resolvers: tuple[str, ...] | None) -> EgressPolicy:
        """Rules for a closed task: its own allowed hosts, narrowed as usual, plus the agent channel's hosts.

        The channel's hosts come from the operator, so they're added as trusted targets, not narrowed like the
        task's.
        """
        is_allowlist = self._network_policy.network_mode == NetworkMode.ALLOWLIST
        task_hosts = tuple(self._network_policy.allowed_hosts) if is_allowlist else ()
        allowlist = self._egress_allowlist(task_hosts, backend_resolvers)

        return build_egress_policy(
            EgressAllowlist(
                targets=(*allowlist.targets, *self._agent_channel_hosts),
                name_only_targets=allowlist.name_only_targets,
                resolver_addresses=allowlist.resolver_addresses,
            )
        )
