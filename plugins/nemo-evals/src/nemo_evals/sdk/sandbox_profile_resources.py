# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""SDK resources for the deployment's Harbor sandbox profiles, mounted as ``Evaluator.taskset_runs.sandbox_profiles``.

A Kubernetes taskset run uses one sandbox profile, named as ``execution.sandbox.profile`` or the deployment's
default. These resources list the profiles a run may name, with their network rules and resource ceilings,
and preview the network a taskset's tasks would get under one.
The endpoint is typed by ``sandbox_profile_schemas``, so the contract has one source of truth.
"""

from __future__ import annotations

import builtins
from abc import abstractmethod

from nemo_evals.api.sandbox_profile_schemas import (
    HarborSandboxProfile,
    HarborSandboxProfileList,
    SandboxNetworkPreview,
)
from nemo_helix_plugin.client.endpoint import get
from nemo_helix_plugin.evals.client import AsyncEvaluatorClient, EvaluatorClient


@get("/apis/evals/v2/workspaces/{workspace}/agent-evaluate/sandbox-profiles")
@abstractmethod
def list_sandbox_profiles(*, workspace: str | None = None) -> HarborSandboxProfileList:
    """Every sandbox profile the deployment offers; empty when Kubernetes taskset runs are off."""


@get("/apis/evals/v2/workspaces/{workspace}/agent-evaluate/sandbox-profiles/{profile}/network")
@abstractmethod
def preview_sandbox_network(
    *, profile: str, query_params: dict[str, str], workspace: str | None = None
) -> SandboxNetworkPreview:
    """The network each task of a stored taskset would get under a sandbox profile."""


_NETWORK_DOC = """The network each task of ``taskset`` would get under sandbox profile ``profile``, before a run.

        ``taskset`` is a stored Harbor taskset, ``name`` or ``workspace/name``, optionally with ``#revision``.
        Each task lists the hosts each of its sandboxes may reach. ``refused`` is true, with the reasons
        in ``refusals``, when its trials would fail: a sandbox asks for hosts the profile doesn't cover,
        or a phase asks for a different network than its sandbox starts with. Host names only; when
        ``enforced`` is false the profile's rules are never read back from the sandbox.
        """


class EvaluatorSandboxProfilesResource:
    """Sync resource mounted as ``Evaluator.taskset_runs.sandbox_profiles``."""

    def __init__(self, client: EvaluatorClient) -> None:
        self._client = client

    def list(self, *, workspace: str | None = None) -> builtins.list[HarborSandboxProfile]:
        """The deployment's sandbox profiles in name order; exactly one has ``is_default``.

        The profiles are the same in every workspace; ``workspace`` is the one the caller is authorized in.
        Each profile's ``can_use`` is for that workspace: false for a ``restricted`` profile the caller
        wasn't granted there, which submit refuses with 403 ``restricted_sandbox_profile``.
        The list is empty when Kubernetes taskset runs aren't configured in the deployment.
        """
        request = list_sandbox_profiles(workspace=self._client.resolve_workspace(workspace))
        return self._client.send(request).data().data

    def network(self, profile: str, *, taskset: str, workspace: str | None = None) -> SandboxNetworkPreview:
        request = preview_sandbox_network(
            profile=profile, query_params={"taskset": taskset}, workspace=self._client.resolve_workspace(workspace)
        )
        return self._client.send(request).data()

    network.__doc__ = _NETWORK_DOC


class AsyncEvaluatorSandboxProfilesResource:
    """Async resource mounted as ``AsyncEvaluator.taskset_runs.sandbox_profiles``."""

    def __init__(self, client: AsyncEvaluatorClient) -> None:
        self._client = client

    async def list(self, *, workspace: str | None = None) -> builtins.list[HarborSandboxProfile]:
        """The deployment's sandbox profiles in name order; exactly one has ``is_default``.

        The profiles are the same in every workspace; ``workspace`` is the one the caller is authorized in.
        Each profile's ``can_use`` is for that workspace: false for a ``restricted`` profile the caller
        wasn't granted there, which submit refuses with 403 ``restricted_sandbox_profile``.
        The list is empty when Kubernetes taskset runs aren't configured in the deployment.
        """
        request = list_sandbox_profiles(workspace=self._client.resolve_workspace(workspace))
        return (await self._client.send(request)).data().data

    async def network(self, profile: str, *, taskset: str, workspace: str | None = None) -> SandboxNetworkPreview:
        request = preview_sandbox_network(
            profile=profile, query_params={"taskset": taskset}, workspace=self._client.resolve_workspace(workspace)
        )
        return (await self._client.send(request)).data()

    network.__doc__ = _NETWORK_DOC
