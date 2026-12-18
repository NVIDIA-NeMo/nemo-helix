# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``Evaluator.taskset_runs.sandbox_profiles``, run through the real typed clients against ``httpx.MockTransport``.

Every test runs against the sync and the async resource.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from nemo_evals.api.sandbox_profile_schemas import HarborSandboxProfile, SandboxNetworkPreview
from nemo_evals.sdk.resources import AsyncEvaluator, Evaluator
from nemo_evals.sdk.sandbox_profile_resources import (
    AsyncEvaluatorSandboxProfilesResource,
    EvaluatorSandboxProfilesResource,
)
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import PermissionDeniedError

BASE = "http://platform.test"
PROFILES = [
    {
        "name": "harbor-standard",
        "is_default": True,
        "restricted": False,
        "can_use": True,
        "backend": None,
        "platform_egress": False,
        "egress_allow": ["api.svc"],
        "agent_channel": ["api.svc"],
        "agent_setup_egress": ["pypi.org"],
        "egress_verification": "strict",
        "max_cpus": 8,
        "max_memory_mb": 32768,
        "max_storage_mb": 102400,
        "max_gpus": 2,
        "gpu_types": ["A100"],
        "max_sandbox_lifetime_s": 3600,
    },
    {
        "name": "harbor-web",
        "is_default": False,
        "restricted": True,
        "can_use": False,
        "backend": None,
        "platform_egress": False,
        "egress_allow": ["api.svc", "*.wikipedia.org"],
        "agent_channel": ["api.svc"],
        "agent_setup_egress": [],
        "egress_verification": "strict",
        "max_cpus": None,
        "max_memory_mb": None,
        "max_storage_mb": None,
        "max_gpus": 0,
        "gpu_types": [],
        "max_sandbox_lifetime_s": 30600,
    },
]

Handler = Callable[[httpx.Request], httpx.Response]
ListProfiles = Callable[..., list[HarborSandboxProfile]]


def _unexpected_request(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected request: {request.method} {request.url}")


def _sync(handler: Handler) -> ListProfiles:
    def call(**kwargs: Any) -> list[HarborSandboxProfile]:
        with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
            client = NemoClient(base_url=BASE, http_client=http_client)
            return Evaluator.from_client(client).taskset_runs.sandbox_profiles.list(**kwargs)

    return call


def _async(handler: Handler) -> ListProfiles:
    def call(**kwargs: Any) -> list[HarborSandboxProfile]:
        async def run() -> list[HarborSandboxProfile]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                async_client = AsyncNemoClient(base_url=BASE, http_client=http_client)
                return await AsyncEvaluator.from_client(async_client).taskset_runs.sandbox_profiles.list(**kwargs)

        return asyncio.run(run())

    return call


@pytest.fixture(params=[_sync, _async], ids=["sync", "async"])
def list_profiles(request: pytest.FixtureRequest) -> Callable[[Handler], ListProfiles]:
    return request.param


async def test_the_evaluators_mount_the_resources() -> None:
    transport = httpx.MockTransport(_unexpected_request)
    with httpx.Client(transport=transport) as http_client:
        client = NemoClient(base_url=BASE, http_client=http_client)
        assert isinstance(Evaluator.from_client(client).taskset_runs.sandbox_profiles, EvaluatorSandboxProfilesResource)
    async with httpx.AsyncClient(transport=transport) as async_http_client:
        async_client = AsyncNemoClient(base_url=BASE, http_client=async_http_client)
        resource = AsyncEvaluator.from_client(async_client).taskset_runs.sandbox_profiles
        assert isinstance(resource, AsyncEvaluatorSandboxProfilesResource)


def test_list_returns_the_servers_profiles(list_profiles: Callable[[Handler], ListProfiles]) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"data": PROFILES})

    profiles = list_profiles(handler)(workspace="team-a")

    (request,) = requests
    assert request.method == "GET"
    assert request.url.path == "/apis/evals/v2/workspaces/team-a/agent-evaluate/sandbox-profiles"
    assert not request.url.query
    assert all(isinstance(profile, HarborSandboxProfile) for profile in profiles)
    # The same data the API returned, unset ceilings still None.
    assert [profile.model_dump(mode="json") for profile in profiles] == PROFILES
    assert [profile.name for profile in profiles if profile.is_default] == ["harbor-standard"]


def test_an_older_servers_profiles_read_as_opensandbox_ones(list_profiles: Callable[[Handler], ListProfiles]) -> None:
    """A server from before sandbox backends sends no backend: every one of its profiles ran on OpenSandbox."""
    new_keys = {"backend", "platform_egress"}
    older = [{key: value for key, value in profile.items() if key not in new_keys} for profile in PROFILES]

    profiles = list_profiles(lambda request: httpx.Response(200, json={"data": older}))(workspace="team-a")

    assert [(profile.backend, profile.platform_egress) for profile in profiles] == [(None, False), (None, False)]


def test_list_uses_the_clients_workspace_when_none_is_given(list_profiles: Callable[[Handler], ListProfiles]) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"data": []})

    assert list_profiles(handler)() == []
    assert paths == ["/apis/evals/v2/workspaces/default/agent-evaluate/sandbox-profiles"]


def test_list_raises_the_typed_error_for_a_denied_caller(list_profiles: Callable[[Handler], ListProfiles]) -> None:
    with pytest.raises(PermissionDeniedError):
        list_profiles(lambda _: httpx.Response(403, json={"detail": "Forbidden"}))()


PREVIEW = {
    "profile": "harbor-web",
    "taskset": "team-a/suite#" + "0" * 64,
    "egress_verification": "strict",
    "enforced": True,
    "agent_setup_hosts": ["pypi.org"],
    "tasks": [
        {
            "task": "team-a/task-1",
            "task_index": 0,
            "refused": True,
            "refusals": [
                {
                    "reason": "uncovered_hosts",
                    "step": None,
                    "role": "agent",
                    "detail": "the agent sandbox asks for hosts the profile doesn't cover: pypi.org",
                }
            ],
            "sandboxes": [
                {
                    "sandbox": "agent",
                    "steps": [],
                    "network_mode": "allowlist",
                    "allowed_hosts": ["pypi.org", "api.svc"],
                    "uncovered_hosts": ["pypi.org"],
                }
            ],
        }
    ],
}


def test_network_sends_the_profile_and_taskset_and_returns_the_preview() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=PREVIEW)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NemoClient(base_url=BASE, http_client=http_client)
        preview = Evaluator.from_client(client).taskset_runs.sandbox_profiles.network(
            "harbor-web", taskset="team-a/suite", workspace="team-a"
        )

    (request,) = requests
    assert request.method == "GET"
    assert request.url.path == "/apis/evals/v2/workspaces/team-a/agent-evaluate/sandbox-profiles/harbor-web/network"
    assert request.url.params["taskset"] == "team-a/suite"
    assert isinstance(preview, SandboxNetworkPreview)
    assert preview.model_dump(mode="json") == PREVIEW


async def test_async_network_returns_the_preview() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=PREVIEW))) as http:
        async_client = AsyncNemoClient(base_url=BASE, http_client=http)
        resource = AsyncEvaluator.from_client(async_client).taskset_runs.sandbox_profiles
        preview = await resource.network("harbor-web", taskset="team-a/suite", workspace="team-a")
    assert preview.tasks[0].refused is True
