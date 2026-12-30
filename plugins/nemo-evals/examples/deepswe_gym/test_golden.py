# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run under the pinned Gym environment with no inference or backend."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("nemo_gym")
from golden_agent import GoldenAgent  # noqa: E402
from golden_relay import GoldenRelay  # noqa: E402

ROW = {
    "task_id": "t",
    "image": "fixture",
    "responses_create_params": {"input": []},
    "verifier_metadata": {"task_id": "t"},
}


def server(cls, post):
    return cls.model_construct(
        config=SimpleNamespace(
            agent_server=SimpleNamespace(name="golden"),
            resources_server=SimpleNamespace(name="resources"),
            max_concurrent_episodes=1,
            queue_timeout_seconds=0.02,
            default_episode_timeout_seconds=1,
            cleanup_timeout_seconds=0.1,
        ),
        server_client=SimpleNamespace(post=post),
    )


def run_endpoint(relay):
    return next(route.endpoint for route in relay.setup_webserver().routes if route.path == "/run")


@pytest.mark.parametrize("cls,path", [(GoldenAgent, "/verify"), (GoldenRelay, "/run")])
async def test_disconnect_is_never_replayed(cls, path):
    post = AsyncMock(side_effect=ConnectionResetError)
    instance = server(cls, post)
    handler = instance.run if cls is GoldenAgent else run_endpoint(instance)
    with pytest.raises(ConnectionResetError):
        await handler(ROW)
    post.assert_awaited_once()
    assert post.await_args is not None
    call = post.await_args.kwargs
    assert call["url_path"] == path
    assert call["_max_num_tries"] == 1 and not call["_resend_after_disconnect"] and not call["allow_redirects"]
    if cls is GoldenAgent:
        assert call["json"]["response"].get("usage") is None


async def test_relay_admission_and_cleanup():
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    relay = server(GoldenRelay, blocked)
    relay.config.default_episode_timeout_seconds = 0.15
    run = run_endpoint(relay)
    first = asyncio.create_task(run(ROW))
    await asyncio.wait_for(entered.wait(), 1)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await run(ROW)
    assert exc.value.status_code == 503
    with pytest.raises(TimeoutError):
        await first
    assert cancelled.is_set()
